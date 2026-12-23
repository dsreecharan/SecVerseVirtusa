from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sqlite3
import urllib.error
import urllib.request
from contextlib import closing, contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.clinical.events import extract_events
from app.reporting import (
    fhir_document,
    report_status,
    summary_pdf,
    supplement_pdf,
    validate_fhir_document,
)
from app.storage import Store, dpapi, json_bytes, utc_now


@dataclass(frozen=True)
class ReceivingHospital:
    hospital_id: str
    name: str
    system_name: str
    readiness: str  # "fhir_ready" or "pdf_only"
    supports_fhir: bool
    supports_pdf: bool = True

    @property
    def badge(self) -> str:
        return "FHIR R4 Ready" if self.supports_fhir else "PDF-Only"


RECEIVING_HOSPITALS: tuple[ReceivingHospital, ...] = (
    ReceivingHospital(
        "HOSP-EHOSP",
        "Metro General Hospital",
        "NIC eHospital · ABDM FHIR R4",
        "fhir_ready",
        supports_fhir=True,
    ),
    ReceivingHospital(
        "HOSP-ESUSH",
        "Apollo Trauma & Cardiac",
        "C-DAC eSushrut · ABDM FHIR R4",
        "fhir_ready",
        supports_fhir=True,
    ),
    ReceivingHospital(
        "HOSP-PDF",
        "District Government Hospital",
        "Legacy HMIS · PDF Attachment Only",
        "pdf_only",
        supports_fhir=False,
    ),
)


def get_hospital(hospital_id: str) -> ReceivingHospital:
    for item in RECEIVING_HOSPITALS:
        if item.hospital_id == hospital_id:
            return item
    raise KeyError(f"Unknown receiving hospital: {hospital_id}")


def build_relay_package(store: Store, encounter_id: str, hospital: ReceivingHospital, version: int) -> dict:
    """Build a privacy-bounded relay package (FHIR document + PDFs + metadata only)."""
    record = store.get(encounter_id)
    package_id = str(uuid4())
    created_at = utc_now()
    status = report_status(record)
    bundle = fhir_document(record, package_id, created_at)
    validate_fhir_document(bundle)
    fhir_bytes = (json.dumps(bundle, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    with TemporaryDirectory(prefix="relay-pkg-") as tmp:
        root = Path(tmp)
        handover_path = root / "handover.pdf"
        supplement_path = root / "supplement.pdf"
        has_supp = summary_pdf(handover_path, record, status, package_id, created_at)
        if has_supp:
            supplement_pdf(supplement_path, record)
        handover_bytes = handover_path.read_bytes()
        supplement_bytes = supplement_path.read_bytes() if supplement_path.is_file() else b""

    hashes = {
        "fhir-document.json": hashlib.sha256(fhir_bytes).hexdigest(),
        "handover.pdf": hashlib.sha256(handover_bytes).hexdigest(),
    }
    if supplement_bytes:
        hashes["supplement.pdf"] = hashlib.sha256(supplement_bytes).hexdigest()

    # Deliberately excludes raw audio, raw transcripts, full encounter.json, and local audit chain.
    return {
        "schema": "secverse-relay/1.0",
        "package_id": package_id,
        "encounter_id": record["id"],
        "patient_id": record["patient"]["id"],
        "version": version,
        "hospital_id": hospital.hospital_id,
        "hospital_name": hospital.name,
        "hospital_readiness": hospital.readiness,
        "report_status": status,
        "created_at": created_at,
        "fhir_document": bundle,
        "handover_pdf_b64": base64.b64encode(handover_bytes).decode("ascii"),
        "supplement_pdf_b64": base64.b64encode(supplement_bytes).decode("ascii") if supplement_bytes else None,
        "sha256": hashes,
    }


class HandoverRelay:
    """Simulated ABDM-inspired relay storing approved handover packages without ambulance audit/transcripts."""

    def __init__(self):
        self.packages: dict[str, dict] = {}
        self.states: dict[str, dict] = {}

    def upload(self, package: dict) -> dict:
        package_id = package["package_id"]
        # Store only the approved relay package, never raw audio/transcripts/audit.
        self.packages[package_id] = dict(package)
        receipt = f"RLY-{package_id[:8].upper()}-V{package['version']}"
        state = {
            "package_id": package_id,
            "hospital_id": package["hospital_id"],
            "version": package["version"],
            "delivery_state": "uploaded_to_relay",
            "consent_status": "pending_request",
            "relay_receipt_id": receipt,
            "uploaded_at": utc_now(),
            "retrieved_at": None,
            "acknowledged_at": None,
            "hospital_chart_ref": None,
            "ack_mode": None,
            "ack_note": None,
        }
        self.states[package_id] = state
        return dict(state)

    def request_access(self, package_id: str, hospital_id: str) -> dict:
        state = self._require(package_id, hospital_id)
        if state["consent_status"] == "pending_request":
            state["consent_status"] = "requested"
        return dict(state)

    def approve_consent(self, package_id: str) -> dict:
        state = self.states.get(package_id)
        if not state:
            raise KeyError(f"Package not found on relay: {package_id}")
        state["consent_status"] = "approved"
        return dict(state)

    def retrieve(self, package_id: str, hospital_id: str) -> dict:
        state = self._require(package_id, hospital_id)
        if state["consent_status"] != "approved":
            raise PermissionError("Simulated patient/responder consent has not been approved yet")
        state["delivery_state"] = "retrieved_by_hospital"
        state["retrieved_at"] = state["retrieved_at"] or utc_now()
        pkg = self.packages[package_id]
        return {"state": dict(state), "package": dict(pkg)}

    def acknowledge(
        self, package_id: str, hospital_id: str, chart_ref: str, mode: str, note: str = ""
    ) -> dict:
        state = self._require(package_id, hospital_id)
        if state["delivery_state"] not in {"retrieved_by_hospital", "acknowledged"}:
            raise ValueError("Hospital must retrieve the package before acknowledging import or filing")
        chart_ref = chart_ref.strip()
        if not chart_ref:
            raise ValueError("Receiving hospital chart reference is required")
        state["delivery_state"] = "acknowledged"
        state["acknowledged_at"] = utc_now()
        state["hospital_chart_ref"] = chart_ref
        state["ack_mode"] = mode
        state["ack_note"] = note.strip()
        return dict(state)

    def status(self, package_id: str) -> dict:
        if package_id not in self.states:
            raise KeyError(package_id)
        return dict(self.states[package_id])

    def _require(self, package_id: str, hospital_id: str) -> dict:
        state = self.states.get(package_id)
        if not state:
            raise KeyError(f"Package not found on relay: {package_id}")
        if state["hospital_id"] != hospital_id:
            raise PermissionError("Package is scoped to a different receiving hospital")
        return state


class RelayHTTPClient:
    """HTTP client targeting a standalone SecVerse Relay server (suitable behind HTTPS)."""

    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", "ignore")
            if err.code == 403:
                raise PermissionError(detail) from err
            if err.code == 404:
                raise KeyError(detail) from err
            raise RuntimeError(detail or str(err)) from err

    def upload(self, package: dict) -> dict:
        return self._call("POST", "/v1/packages", package)

    def request_access(self, package_id: str, hospital_id: str) -> dict:
        return self._call("POST", f"/v1/packages/{package_id}/request", {"hospital_id": hospital_id})

    def approve_consent(self, package_id: str) -> dict:
        return self._call("POST", f"/v1/packages/{package_id}/consent", {})

    def retrieve(self, package_id: str, hospital_id: str) -> dict:
        return self._call("POST", f"/v1/packages/{package_id}/retrieve", {"hospital_id": hospital_id})

    def acknowledge(self, package_id: str, hospital_id: str, chart_ref: str, mode: str, note: str = "") -> dict:
        return self._call(
            "POST",
            f"/v1/packages/{package_id}/acknowledge",
            {"hospital_id": hospital_id, "chart_ref": chart_ref, "mode": mode, "note": note},
        )

    def status(self, package_id: str) -> dict:
        return self._call("GET", f"/v1/packages/{package_id}/status")


def make_relay_handler(relay: HandoverRelay):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0"))
            return json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

        def do_GET(self):
            parts = self.path.strip("/").split("/")
            if len(parts) == 4 and parts[0] == "v1" and parts[1] == "packages" and parts[3] == "status":
                try:
                    self._send(200, relay.status(parts[2]))
                except KeyError as err:
                    self._send(404, {"error": str(err)})
                return
            self._send(404, {"error": "Not found"})

        def do_POST(self):
            parts = self.path.strip("/").split("/")
            try:
                body = self._read_json()
                if parts == ["v1", "packages"]:
                    self._send(200, relay.upload(body))
                elif len(parts) == 4 and parts[:2] == ["v1", "packages"]:
                    pkg_id, action = parts[2], parts[3]
                    if action == "request":
                        self._send(200, relay.request_access(pkg_id, body["hospital_id"]))
                    elif action == "consent":
                        self._send(200, relay.approve_consent(pkg_id))
                    elif action == "retrieve":
                        self._send(200, relay.retrieve(pkg_id, body["hospital_id"]))
                    elif action == "acknowledge":
                        self._send(
                            200,
                            relay.acknowledge(
                                pkg_id, body["hospital_id"], body["chart_ref"], body["mode"], body.get("note", "")
                            ),
                        )
                    else:
                        self._send(404, {"error": "Unknown action"})
                else:
                    self._send(404, {"error": "Not found"})
            except PermissionError as err:
                self._send(403, {"error": str(err)})
            except KeyError as err:
                self._send(404, {"error": str(err)})
            except (ValueError, KeyError, json.JSONDecodeError) as err:
                self._send(400, {"error": str(err)})

    return Handler


class EncryptedOutbox:
    """DPAPI + AES-256-GCM encrypted local outbox with retry and correction versioning."""

    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / "outbox.sqlite3"
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
        with self._write() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY, value BLOB NOT NULL)")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS outbox ("
                "package_id TEXT PRIMARY KEY, encounter_id TEXT NOT NULL, hospital_id TEXT NOT NULL, "
                "version INTEGER NOT NULL, revision INTEGER NOT NULL, updated_at TEXT NOT NULL, payload BLOB NOT NULL)"
            )
            row = conn.execute("SELECT value FROM metadata WHERE name='outbox-key'").fetchone()
            if row:
                key = dpapi(row[0], decrypt=True)
            else:
                key = os.urandom(32)
                conn.execute("INSERT INTO metadata VALUES ('outbox-key', ?)", (dpapi(key),))
        self.cipher = AESGCM(key)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    @contextmanager
    def _write(self):
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    @staticmethod
    def _aad(package_id: str, revision: int) -> bytes:
        return f"secverse/outbox/v1/{package_id}/{revision}".encode()

    def _seal(self, item: dict, package_id: str, revision: int) -> bytes:
        nonce = os.urandom(12)
        return nonce + self.cipher.encrypt(nonce, json_bytes(item), self._aad(package_id, revision))

    def _open(self, blob: bytes, package_id: str, revision: int) -> dict:
        try:
            return json.loads(self.cipher.decrypt(blob[:12], blob[12:], self._aad(package_id, revision)))
        except InvalidTag as error:
            raise ValueError("Encrypted outbox record failed authentication") from error

    def next_version(self, encounter_id: str, hospital_id: str) -> int:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT MAX(version) FROM outbox WHERE encounter_id=? AND hospital_id=?",
                (encounter_id, hospital_id),
            ).fetchone()
        return int(row[0] or 0) + 1

    def save_entry(self, entry: dict) -> dict:
        package_id = entry["package_id"]
        revision = entry.get("revision", 0) + 1
        updated = {**entry, "revision": revision, "updated_at": utc_now()}
        sealed = self._seal(updated, package_id, revision)
        with self._write() as conn:
            exists = conn.execute("SELECT 1 FROM outbox WHERE package_id=?", (package_id,)).fetchone()
            if exists:
                conn.execute(
                    "UPDATE outbox SET revision=?, updated_at=?, payload=? WHERE package_id=?",
                    (revision, updated["updated_at"], sealed, package_id),
                )
            else:
                conn.execute(
                    "INSERT INTO outbox VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        package_id,
                        updated["encounter_id"],
                        updated["hospital_id"],
                        updated["version"],
                        revision,
                        updated["updated_at"],
                        sealed,
                    ),
                )
        return updated

    def list_entries(self) -> list[dict]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT package_id, revision, payload FROM outbox ORDER BY updated_at DESC").fetchall()
        return [self._open(blob, pkg_id, rev) for pkg_id, rev, blob in rows]

    def get_entry(self, package_id: str) -> dict:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT revision, payload FROM outbox WHERE package_id=?", (package_id,)).fetchone()
        if not row:
            raise KeyError(package_id)
        return self._open(row[1], package_id, row[0])


class ExchangeService:
    """Coordinates encrypted ambulance outbox, relay delivery, simulated consent, and hospital receipts."""

    def __init__(self, store: Store, outbox_dir: Path, relay: HandoverRelay | RelayHTTPClient | None = None):
        self.store = store
        self.outbox = EncryptedOutbox(outbox_dir)
        self.relay = relay or HandoverRelay()
        self.relay_online = True

    def queue_handover(self, encounter_id: str, hospital_id: str) -> dict:
        hospital = get_hospital(hospital_id)
        version = self.outbox.next_version(encounter_id, hospital.hospital_id)
        package = build_relay_package(self.store, encounter_id, hospital, version)
        entry = {
            "package_id": package["package_id"],
            "encounter_id": encounter_id,
            "patient_id": package["patient_id"],
            "hospital_id": hospital.hospital_id,
            "hospital_name": hospital.name,
            "hospital_readiness": hospital.readiness,
            "version": version,
            "delivery_state": "queued",
            "consent_status": "pending_request",
            "attempts": 0,
            "last_error": None,
            "relay_receipt_id": None,
            "hospital_chart_ref": None,
            "ack_mode": None,
            "ack_note": None,
            "package": package,
        }
        entry = self.outbox.save_entry(entry)
        self.store.save(
            self.store.get(encounter_id),
            "handover_queued",
            {"package_id": entry["package_id"], "hospital_id": hospital_id, "version": version},
        )
        return self.deliver_package(entry["package_id"])

    def deliver_package(self, package_id: str) -> dict:
        entry = self.outbox.get_entry(package_id)
        if entry["delivery_state"] in {"uploaded_to_relay", "retrieved_by_hospital", "acknowledged"}:
            return entry
        entry["attempts"] += 1
        if not self.relay_online:
            entry["delivery_state"] = "retry_scheduled"
            entry["last_error"] = "Relay unreachable (offline simulation) — queued encrypted in local outbox."
            return self.outbox.save_entry(entry)
        try:
            relay_state = self.relay.upload(entry["package"])
            entry.update(
                delivery_state=relay_state["delivery_state"],
                consent_status=relay_state["consent_status"],
                relay_receipt_id=relay_state["relay_receipt_id"],
                last_error=None,
            )
            saved = self.outbox.save_entry(entry)
            self.store.save(
                self.store.get(entry["encounter_id"]),
                "handover_uploaded_to_relay",
                {"package_id": package_id, "relay_receipt_id": entry["relay_receipt_id"], "version": entry["version"]},
            )
            return saved
        except (OSError, RuntimeError) as error:
            entry["delivery_state"] = "retry_scheduled"
            entry["last_error"] = str(error)
            return self.outbox.save_entry(entry)

    def retry_pending(self) -> list[dict]:
        updated = []
        for entry in self.outbox.list_entries():
            if entry["delivery_state"] in {"queued", "retry_scheduled"}:
                updated.append(self.deliver_package(entry["package_id"]))
        return updated

    def request_hospital_pull(self, package_id: str) -> dict:
        entry = self.outbox.get_entry(package_id)
        relay_state = self.relay.request_access(package_id, entry["hospital_id"])
        entry["consent_status"] = relay_state["consent_status"]
        return self.outbox.save_entry(entry)

    def approve_simulated_consent(self, package_id: str) -> dict:
        entry = self.outbox.get_entry(package_id)
        relay_state = self.relay.approve_consent(package_id)
        entry["consent_status"] = relay_state["consent_status"]
        saved = self.outbox.save_entry(entry)
        self.store.save(
            self.store.get(entry["encounter_id"]),
            "handover_consent_approved",
            {"package_id": package_id, "hospital_id": entry["hospital_id"]},
        )
        return saved

    def hospital_retrieve_and_ack(self, package_id: str, manual_chart_ref: str | None = None) -> tuple[dict, dict]:
        entry = self.outbox.get_entry(package_id)
        retrieved = self.relay.retrieve(package_id, entry["hospital_id"])
        pkg = retrieved["package"]
        hospital = get_hospital(entry["hospital_id"])
        if hospital.supports_fhir:
            imported = import_fhir_to_demo_chart(pkg["fhir_document"], hospital)
            chart_ref = manual_chart_ref or imported["chart_ref"]
            mode = "fhir_import"
            note = f"Imported {imported['imported_resources']} FHIR resources into {hospital.system_name}"
        else:
            imported = {
                "chart_ref": manual_chart_ref or f"HMIS-PDF-{pkg['package_id'][:6].upper()}",
                "hospital": hospital.name,
                "system": hospital.system_name,
                "pdf_bytes": len(base64.b64decode(pkg["handover_pdf_b64"])),
                "mode": "pdf_manual",
            }
            chart_ref = imported["chart_ref"]
            mode = "pdf_manual"
            note = f"Downloaded handover.pdf ({imported['pdf_bytes']} bytes) and filed manually"
        ack_state = self.relay.acknowledge(package_id, entry["hospital_id"], chart_ref, mode, note)
        entry.update(
            delivery_state=ack_state["delivery_state"],
            consent_status=ack_state["consent_status"],
            hospital_chart_ref=ack_state["hospital_chart_ref"],
            ack_mode=ack_state["ack_mode"],
            ack_note=ack_state["ack_note"],
        )
        saved = self.outbox.save_entry(entry)
        self.store.save(
            self.store.get(entry["encounter_id"]),
            "handover_acknowledged",
            {"package_id": package_id, "hospital_chart_ref": chart_ref, "mode": mode},
        )
        return saved, imported


def import_fhir_to_demo_chart(bundle: dict, hospital: ReceivingHospital) -> dict:
    """Simulated hospital HIS FHIR R4 Document importer mapping Composition sections into a local chart."""
    validate_fhir_document(bundle)
    entries = [item["resource"] for item in bundle["entry"]]
    comp = entries[0]
    patient = next(r for r in entries if r["resourceType"] == "Patient")
    meds = [r for r in entries if r["resourceType"] == "MedicationAdministration"]
    procs = [r for r in entries if r["resourceType"] == "Procedure"]
    obs = [r for r in entries if r["resourceType"] == "Observation"]
    chart_ref = f"{hospital.hospital_id.split('-')[1]}-{bundle['id'][:6].upper()}"
    return {
        "chart_ref": chart_ref,
        "hospital": hospital.name,
        "system": hospital.system_name,
        "patient_identifier": patient["identifier"][0]["value"],
        "composition_title": comp["title"],
        "imported_resources": len(entries),
        "medications": [m["medicationCodeableConcept"]["text"] for m in meds],
        "procedures": [p["code"]["text"] for p in procs],
        "observations": [o["valueString"] for o in obs],
        "mode": "fhir_import",
    }


def create_jury_demo_encounters(store: Store) -> tuple[str, str]:
    """Create two closed synthetic encounters for demonstrating FHIR-ready vs PDF-only hospital exchange."""
    specs = (
        (
            "SIM-FHIR01",
            (
                "Incident. The patient fell from a bicycle.",
                "The patient reports severe right shoulder pain.",
                "Aspirin 300 mg was given orally.",
                "Oxygen saturation is 97 percent.",
            ),
        ),
        (
            "SIM-PDF002",
            (
                "Incident. Two-vehicle collision at Outer Ring.",
                "At 14:10, a splint was applied.",
                "There is no chest pain.",
                "Blood pressure was 118 over 76.",
            ),
        ),
    )
    ids: list[str] = []
    for patient_tag, statements in specs:
        enc_id = str(uuid4())
        events = []
        utterances = []
        for stmt in statements:
            utt_id = str(uuid4())
            utterances.append({"id": utt_id, "transcript": stmt, "source": "synthetic_demo", "captured_at": utc_now()})
            for ev in extract_events(stmt, []):
                ev.update(
                    id=str(uuid4()),
                    utterance_id=utt_id,
                    created_at=utc_now(),
                    verification="confirmed",
                    version=1,
                    confirmed_at=utc_now(),
                )
                events.append(ev)
        snapshot = {
            "id": enc_id,
            "patient": {"id": patient_tag, "synthetic": True},
            "started_at": utc_now(),
            "closed_at": utc_now(),
            "status": "closed",
            "events": events,
            "utterances": utterances,
            "focus": None,
            "correction_target": None,
            "close_requested": False,
            "simulator_connected": False,
        }
        snapshot = store.save(snapshot, "encounter_started", {"synthetic_demo": True})
        store.save(snapshot, "encounter_closed", {"synthetic_demo": True})
        ids.append(enc_id)
    return ids[0], ids[1]


def main() -> int:
    parser = argparse.ArgumentParser(description="Standalone SecVerse Handover Relay server (place behind HTTPS)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8443)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), make_relay_handler(HandoverRelay()))
    print(f"SecVerse Handover Relay listening on http://{args.host}:{args.port} (host behind HTTPS in production)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
