from __future__ import annotations

import argparse
import json
import os
import secrets
import sqlite3
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Thread

from app.dispatch import UNIT_IDS
from app.encounters import Encounters
from app.handover_transfer import FACILITIES, LOCAL_RELAY_CREDENTIALS, document_bundle, reviewed_snapshot
from app.settings import Settings
from app.storage import Store, dpapi, json_bytes
from app.transfer_relay import RelayServer, RelayStore

CREDENTIALS_FILE = "relay-credentials.bin"


def credentials(root: Path) -> dict:
    path = root / CREDENTIALS_FILE
    if not path.exists():
        config = {
            "sender": secrets.token_urlsafe(32),
            "key": secrets.token_hex(32),
            "hospitals": {facility: secrets.token_urlsafe(32) for facility in FACILITIES},
            "ambulances": {unit: secrets.token_urlsafe(32) for unit in UNIT_IDS},
        }
        with NamedTemporaryFile(dir=root, prefix="credentials-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(dpapi(json_bytes(config)))
        try:
            os.link(temporary, path)
        except FileExistsError:
            pass
        finally:
            temporary.unlink()
    loaded = json.loads(dpapi(path.read_bytes(), decrypt=True))
    ambulances = loaded.get("ambulances") or {}
    missing = [unit for unit in UNIT_IDS if unit not in ambulances]
    if missing:
        for unit in missing:
            ambulances[unit] = secrets.token_urlsafe(32)
        loaded["ambulances"] = ambulances
        with NamedTemporaryFile(dir=root, prefix="credentials-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(dpapi(json_bytes(loaded)))
        os.replace(temporary, path)
    return loaded


def seed_encounter(store: Store) -> None:
    if store.records():
        return
    encounter = Encounters(store, lambda _: [])
    for text in (
        "Start a new encounter",
        "The patient reports left leg pain.",
        "Confirm",
        "At 14:05 ondansetron 4 mg was administered intravenously.",
        "Confirm",
        "A tourniquet was applied.",
        "Confirm",
        "Finish the encounter",
        "Confirm close",
    ):
        encounter.handle(text)
    record, clinical = reviewed_snapshot(store, encounter.last_id)
    kinds = {item["resource"]["resourceType"] for item in document_bundle(record, record["id"], clinical["at"])["entry"]}
    if not {"MedicationAdministration", "Procedure"} <= kinds:
        raise RuntimeError("The demo encounter is missing its medication or procedure.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run SecVerse with a loopback hospital handover relay.")
    profile = parser.add_mutually_exclusive_group()
    profile.add_argument("--handover-demo", action="store_true", help="Use an isolated, seeded jury demo workspace.")
    profile.add_argument("--handover-local", action="store_true", help="Use the regular SecVerse encounter store.")
    parser.add_argument("--bind", default="127.0.0.1", help="Bind IP (use 0.0.0.0 for LAN/common cloud access).")
    parser.add_argument("--public-host", default=None, help="Comma-separated allowed Host headers for LAN/cloud URLs.")
    parser.add_argument("--port", type=int, help="Relay port. Defaults to 8765 for cloud and 8766 for regular workspace.")
    parser.add_argument("--data", type=Path, help="Override the relay workspace directory.")
    parser.add_argument("--seed", action="store_true", help="Create a reviewed sample encounter if workspace is empty.")
    parser.add_argument("--listen", action="store_true", help="Enable the desktop microphone.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--relay-only", action="store_true")
    mode.add_argument("--desktop-only", action="store_true")
    mode.add_argument("--hospital-token", choices=FACILITIES, help="Display a receiving hospital access token.")
    mode.add_argument("--ambulance-token", choices=UNIT_IDS, help="Display an ambulance MDT unit access token.")
    parser.add_argument("--demo-cad", action="store_true",
                        help="Seed pre-assigned simulated CAD traffic instead of clean standby units.")
    args = parser.parse_args()
    port = args.port if args.port is not None else (8766 if args.handover_local else 8765)
    if not 1 <= port <= 65535:
        parser.error("--port must be between 1 and 65535.")
    if args.handover_local:
        desktop = Settings.local().data
        root = (args.data or desktop / "handover-relay").resolve()
    else:
        default_root = Path(os.environ.get("LOCALAPPDATA", "data")) / "SecVerse Handover Demo"
        root = (args.data or default_root).resolve()
        desktop = root / "desktop"
    command = [sys.executable, "-m", "app.main"]
    if not args.handover_local:
        command.append("--synthetic-audio")
        if not args.listen:
            command.append("--no-mic")

    try:
        root.mkdir(parents=True, exist_ok=True)
        auth = credentials(root)
        if args.hospital_token:
            print(auth["hospitals"][args.hospital_token])
            return 0
        if args.ambulance_token:
            print(auth["ambulances"][args.ambulance_token])
            return 0
        if args.seed or (args.handover_demo and not args.relay_only):
            seed_encounter(Store(desktop))
        host_hint = "127.0.0.1" if args.bind in {"127.0.0.1", "0.0.0.0", "::"} else args.bind
        url = f"http://{host_hint}:{port}"
        env = {**os.environ, "SECVERSE_DATA": str(desktop), "SECVERSE_RELAY_URL": url,
               "SECVERSE_RELAY_TOKEN": auth["sender"], LOCAL_RELAY_CREDENTIALS: str(root / CREDENTIALS_FILE)}
        if args.desktop_only:
            describe_launch(url)
            return subprocess.run(command, env=env, check=False).returncode

        store = RelayStore(root / "relay.sqlite3", bytes.fromhex(auth["key"]))
        with RelayServer(port, store, auth["sender"], auth["hospitals"],
                         args.public_host, desktop_data=desktop, live_network=True,
                         bind_host=args.bind, ambulance_tokens=auth["ambulances"],
                         production=not args.demo_cad) as server:
            describe_launch(url)
            if args.relay_only:
                server.serve_forever()
                return 0
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                return subprocess.run(command, env=env, check=False).returncode
            finally:
                server.shutdown()
                thread.join()
    except KeyboardInterrupt:
        return 0
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as problem:
        print(f"SecVerse handover could not start. {problem}", file=sys.stderr, flush=True)
        if args.handover_local and not (args.relay_only or args.desktop_only or args.hospital_token):
            print("Opening the regular SecVerse workspace.", file=sys.stderr, flush=True)
            return subprocess.run(command, check=False).returncode
        return 1


def describe_launch(url: str) -> None:
    print(f"SecVerse Role Web Launcher:  {url}/", flush=True)
    print(f"  1) 112 Operator Web App:   {url}/operator", flush=True)
    print(f"  2) Hospital ED Web App:    {url}/hospital", flush=True)
    print("Copy role tokens from SecVerse Desktop -> Hospital exchange / 112 Dispatch.", flush=True)


if __name__ == "__main__":
    sys.exit(main())
