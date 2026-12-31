from __future__ import annotations

import argparse
import base64
import hmac
import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid5

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.handover_protocol import FACILITIES, IDENTIFIER_SYSTEM, MAX_PACKET_BYTES
from app.storage import json_bytes, utc_now


class RelayError(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        super().__init__(message)


def assignment_version(value) -> int:
    if type(value) is not int or not 1 <= value < 2**31:
        raise RelayError(400, "Invalid assignment version.")
    return value


def validated_packet(encounter: str, data: dict) -> dict:
    if data.keys() != {"version", "facility", "synthetic", "clinical_revision", "bundle", "files"}:
        raise RelayError(400, "Invalid handover fields.")
    if data["synthetic"] is not True or not isinstance(data["facility"], str) or data["facility"] not in FACILITIES:
        raise RelayError(400, "Specify a synthetic handover and demo hospital.")
    assignment_version(data["version"])
    revision = assignment_version(data["clinical_revision"])
    document_id = str(uuid5(UUID(encounter), f"handover:{revision}"))
    try:
        bundle = data["bundle"]
        entries = bundle["entry"]
        if (bundle["resourceType"] != "Bundle" or bundle["type"] != "document" or bundle["id"] != document_id
                or bundle["identifier"] != {"system": IDENTIFIER_SYSTEM, "value": document_id}
                or {"code": "synthetic", "system": IDENTIFIER_SYSTEM} not in bundle["meta"]["tag"]
                or entries[0]["resource"]["resourceType"] != "Composition"
                or entries[0]["resource"]["status"] != "final"):
            raise ValueError
        urls = {entry["fullUrl"] for entry in entries}
        if len(urls) != len(entries) or any(not url.startswith("urn:uuid:") for url in urls):
            raise ValueError
        files = data["files"]
        if not {"handover.pdf"} <= files.keys() <= {"handover.pdf", "supplement.pdf"}:
            raise ValueError
        if any(not base64.b64decode(value, validate=True).startswith(b"%PDF-") for value in files.values()):
            raise ValueError
        for entry in entries:
            resource = entry["resource"]
            references = [resource[key] for key in ("subject", "encounter", "context") if key in resource]
            references.extend(resource.get("author", []))
            for section in resource.get("section", []):
                references.extend(section.get("entry", []))
            if any(reference["reference"] not in urls for reference in references):
                raise ValueError
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise RelayError(400, "Invalid synthetic FHIR document or PDF.") from None
    return {key: data[key] for key in ("synthetic", "clinical_revision", "bundle", "files")}


class RelayStore:
    def __init__(self, path: Path, key: bytes):
        self.path = path
        self.cipher = AESGCM(key)
        with self.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS transfers (
                encounter TEXT PRIMARY KEY, version INTEGER NOT NULL, revision INTEGER NOT NULL,
                facility TEXT NOT NULL, state TEXT NOT NULL, updated TEXT NOT NULL, packet BLOB NOT NULL,
                receipt TEXT, has_supplement INTEGER NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS relay_audit (
                id INTEGER PRIMARY KEY, encounter TEXT NOT NULL, version INTEGER NOT NULL,
                facility TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, at TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS demo_hospital_charts (
                facility TEXT NOT NULL, encounter TEXT NOT NULL, reference TEXT NOT NULL,
                version INTEGER NOT NULL, document_id TEXT NOT NULL, imported TEXT NOT NULL, bundle BLOB NOT NULL,
                PRIMARY KEY (facility,encounter)
            )""")

    @contextmanager
    def transaction(self, write: bool = True):
        with closing(sqlite3.connect(self.path, timeout=4)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def metadata(row: sqlite3.Row) -> dict:
        return {**{key: row[key] for key in ("encounter", "version", "facility", "state", "updated", "receipt")},
                "has_supplement": bool(row["has_supplement"])}

    @staticmethod
    def event(db, encounter, version, facility, actor, action, at):
        db.execute("INSERT INTO relay_audit (encounter,version,facility,actor,action,at) VALUES (?,?,?,?,?,?)",
                   (encounter, version, facility, actor, action, at))

    @staticmethod
    def row(db, encounter: str, hospital: str | None = None):
        row = db.execute("SELECT * FROM transfers WHERE encounter=?", (encounter,)).fetchone()
        if row is None or (hospital is not None and row["facility"] != hospital):
            raise RelayError(404, "Transfer unavailable.")
        return row

    @staticmethod
    def aad(encounter: str, version: int, facility: str) -> bytes:
        return f"secverse/relay/v1/{encounter}/{version}/{facility}".encode()

    def unpack(self, row) -> bytes:
        blob = row["packet"]
        return self.cipher.decrypt(blob[:12], blob[12:], self.aad(row["encounter"], row["version"], row["facility"]))

    def assign(self, encounter: str, data: dict) -> dict:
        packet = validated_packet(encounter, data)
        facility, version, revision = data["facility"], data["version"], packet["clinical_revision"]
        contents = json_bytes(packet)
        with self.transaction() as db:
            old = db.execute("SELECT * FROM transfers WHERE encounter=?", (encounter,)).fetchone()
            if old:
                if facility != old["facility"]:
                    raise RelayError(409, "This encounter already has a receiving hospital.")
                if version == old["version"] and contents == self.unpack(old):
                    return self.metadata(old)
                if version <= old["version"] or revision <= old["revision"]:
                    raise RelayError(409, "The submitted version conflicts with the active handover.")
            state = "awaiting_request" if FACILITIES[facility][1] == "fhir" else "available"
            now, nonce = utc_now(), os.urandom(12)
            ciphertext = nonce + self.cipher.encrypt(nonce, contents, self.aad(encounter, version, facility))
            db.execute("""INSERT INTO transfers VALUES (?,?,?,?,?,?,?,NULL,?)
                          ON CONFLICT(encounter) DO UPDATE SET version=excluded.version, revision=excluded.revision,
                          state=excluded.state, updated=excluded.updated,
                          packet=excluded.packet, receipt=NULL, has_supplement=excluded.has_supplement""",
                       (encounter, version, revision, facility, state, now, ciphertext, "supplement.pdf" in packet["files"]))
            self.event(db, encounter, version, facility, "sender", "assigned" if not old else "amended", now)
            return self.metadata(self.row(db, encounter))

    def status(self, encounter: str) -> dict:
        with self.transaction(write=False) as db:
            row = self.row(db, encounter)
            return {**self.metadata(row), "clinical_revision": row["revision"]}

    def inbox(self, hospital: str) -> dict:
        with self.transaction(write=False) as db:
            rows = db.execute("SELECT * FROM transfers WHERE facility=? ORDER BY updated DESC LIMIT 100", (hospital,)).fetchall()
            charts = db.execute("""SELECT reference,encounter,document_id,imported FROM demo_hospital_charts
                                  WHERE facility=? ORDER BY imported DESC LIMIT 100""", (hospital,))
            return {"hospital": FACILITIES[hospital][0], "mode": FACILITIES[hospital][1],
                    "transfers": [self.metadata(row) for row in rows], "charts": [dict(chart) for chart in charts]}

    def import_chart(self, db, row) -> str:
        encounter, facility, version = row["encounter"], row["facility"], row["version"]
        reference = f"SIM-CHART-{encounter}"
        bundle = json.loads(self.unpack(row))["bundle"]
        nonce = os.urandom(12)
        aad = f"secverse/demo-chart/v1/{facility}/{encounter}/{version}".encode()
        encrypted = nonce + self.cipher.encrypt(nonce, json_bytes(bundle), aad)
        db.execute("""INSERT INTO demo_hospital_charts VALUES (?,?,?,?,?,?,?)
                      ON CONFLICT(facility,encounter) DO UPDATE SET
                      version=excluded.version,document_id=excluded.document_id,
                      imported=excluded.imported,bundle=excluded.bundle""",
                   (facility, encounter, reference, version, bundle["id"], utc_now(), encrypted))
        return reference

    def chart(self, facility: str, encounter: str) -> bytes:
        with self.transaction(write=False) as db:
            row = db.execute("SELECT version,bundle FROM demo_hospital_charts WHERE facility=? AND encounter=?",
                             (facility, encounter)).fetchone()
        if not row:
            raise RelayError(404, "Receiving chart unavailable.")
        blob = row["bundle"]
        aad = f"secverse/demo-chart/v1/{facility}/{encounter}/{row['version']}".encode()
        return self.cipher.decrypt(blob[:12], blob[12:], aad)

    def operate(self, encounter: str, hospital: str | None, action: str, data: dict):
        allowed = {"version", "receipt"} if action == "accept" else {"version"}
        if data.keys() != allowed:
            raise RelayError(400, "Invalid transfer action fields.")
        version = assignment_version(data["version"])
        with self.transaction() as db:
            row = self.row(db, encounter, hospital)
            if version != row["version"]:
                raise RelayError(409, "Refresh the active handover version.")
            state, facility, receipt = row["state"], row["facility"], row["receipt"]
            mode = FACILITIES[facility][1]
            next_state = state
            if action == "request" and mode == "fhir" and state == "awaiting_request":
                next_state = "consent_requested"
            elif action == "approve" and mode == "fhir" and state == "consent_requested":
                next_state = "available"
            elif action == "import" and mode == "fhir" and state in {"retrieved", "accepted"}:
                if state == "accepted":
                    return self.metadata(row)
                next_state, receipt = "accepted", self.import_chart(db, row)
            elif action == "accept" and mode == "pdf" and state in {"retrieved", "accepted"}:
                reference = data["receipt"]
                if not isinstance(reference, str) or not re.fullmatch(r"[A-Za-z0-9._/-]{1,64}", reference):
                    raise RelayError(400, "Enter a valid synthetic receiving encounter reference.")
                if receipt and receipt != reference:
                    raise RelayError(409, "This transfer already has a different receipt.")
                next_state, receipt = "accepted", reference
            elif action in {"pdf", "fhir", "supplement"} and state in {"available", "retrieved", "accepted"}:
                if action == "fhir" and mode != "fhir":
                    raise RelayError(404, "This facility receives PDF handovers.")
                packet = json.loads(self.unpack(row))
                filename = "handover.pdf" if action == "pdf" else "supplement.pdf"
                if action != "fhir" and filename not in packet["files"]:
                    raise RelayError(404, "This handover has no supplement.")
                result = (("application/fhir+json", json_bytes(packet["bundle"]), "handover.fhir.json")
                          if action == "fhir" else ("application/pdf", base64.b64decode(packet["files"][filename]), filename))
                if state == "available" and (action == "fhir" or (action == "pdf" and mode == "pdf")):
                    next_state = "retrieved"
            elif (action == "request" and state in {"consent_requested", "available", "retrieved", "accepted"}
                  or action == "approve" and state in {"available", "retrieved", "accepted"}) and mode == "fhir":
                return self.metadata(row)
            else:
                raise RelayError(409, "The handover is unavailable for this action.")
            if next_state != state or action in {"pdf", "fhir", "supplement"}:
                now = utc_now()
                db.execute("UPDATE transfers SET state=?,updated=?,receipt=? WHERE encounter=?",
                           (next_state, now, receipt, encounter))
                self.event(db, encounter, version, facility, hospital or "sender", action, now)
            if action in {"pdf", "fhir", "supplement"}:
                return result
            return self.metadata(self.row(db, encounter))


class RelayServer(ThreadingHTTPServer):
    def __init__(self, port: int, store: RelayStore, sender_token: str, hospital_tokens: dict[str, str],
                 allowed_host: str | None = None):
        tokens = [sender_token, *hospital_tokens.values()]
        if hospital_tokens.keys() != FACILITIES.keys() or len(set(tokens)) != len(tokens) or any(
                not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token) for token in tokens):
            raise ValueError("Configure one distinct demo access token for each role.")
        self.store = store
        self.tokens = {"sender": sender_token, **hospital_tokens}
        super().__init__(("127.0.0.1", port), RelayHandler)
        self.hosts = {f"{host}:{self.server_port}" for host in ("127.0.0.1", "localhost")}
        if allowed_host:
            self.hosts.add(allowed_host.lower())


class RelayHandler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, format, *args):
        pass

    def payload(self):
        if self.headers.get_content_type() != "application/json":
            raise RelayError(415, "Use a JSON request body.")
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_PACKET_BYTES:
                raise RelayError(413, "Invalid request size.")
            data = json.loads(self.rfile.read(length))
            json_bytes(data)
        except (ValueError, RecursionError):
            raise RelayError(400, "Invalid JSON request.") from None
        if not isinstance(data, dict):
            raise RelayError(400, "Expected a JSON object.")
        return data

    def respond(self, status, kind, body, filename=None):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; "
                         "connect-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def dispatch(self):
        if self.headers.get("Host", "").lower() not in self.server.hosts:
            raise RelayError(400, "Unknown relay host.")
        if not self.path.startswith("/"):
            raise RelayError(400, "Invalid request target.")
        path = urlsplit(self.path, allow_fragments=False).path
        if self.command == "GET" and path in {"/", "/inbox.js", "/inbox.css"}:
            name, kind = {
                "/": ("hospital_inbox.html", "text/html; charset=utf-8"),
                "/inbox.js": ("hospital_inbox.js", "text/javascript; charset=utf-8"),
                "/inbox.css": ("hospital_inbox.css", "text/css; charset=utf-8"),
            }[path]
            return kind, Path(__file__).with_name(name).read_bytes(), None
        supplied = self.headers.get("Authorization", "").encode()
        role = next((key for key, token in self.server.tokens.items()
                     if hmac.compare_digest(supplied, f"Bearer {token}".encode())), None)
        if role is None:
            raise RelayError(401, "Enter an authorized demo access token.")
        store = self.server.store
        parts = path.strip("/").split("/")
        if self.command == "GET" and parts == ["api", "inbox"] and role != "sender":
            return "application/json", json_bytes(store.inbox(role)), None
        if len(parts) not in {3, 4} or parts[0] != "api" or not re.fullmatch(r"[a-f0-9-]{36}", parts[2]):
            raise RelayError(404, "Route unavailable.")
        try:
            encounter = str(UUID(parts[2]))
        except ValueError:
            raise RelayError(404, "Route unavailable.") from None
        namespace, action = parts[1], parts[3] if len(parts) == 4 else None
        if namespace == "charts" and role != "sender" and action is None and self.command == "GET":
            return "application/fhir+json", store.chart(role, encounter), "imported-handover.fhir.json"
        if namespace == "transfers" and role == "sender":
            if self.command == "PUT" and action is None:
                return "application/json", json_bytes(store.assign(encounter, self.payload())), None
            if self.command == "GET" and action is None:
                return "application/json", json_bytes(store.status(encounter)), None
            if self.command == "POST" and action == "approve":
                return "application/json", json_bytes(store.operate(encounter, None, action, self.payload())), None
        if namespace == "inbox" and role != "sender" and self.command == "POST":
            if action in {"request", "accept", "import", "pdf", "fhir", "supplement"}:
                result = store.operate(encounter, role, action, self.payload())
                return result if isinstance(result, tuple) else ("application/json", json_bytes(result), None)
        raise RelayError(404, "Route unavailable.")

    def handle_request(self):
        try:
            kind, body, filename = self.dispatch()
            status = 200
        except RelayError as error:
            status, kind, body, filename = error.status, "application/json", json_bytes({"error": str(error)}), None
        except (sqlite3.Error, InvalidTag, OSError):
            status, kind, body, filename = 503, "application/json", json_bytes({"error": "Relay unavailable."}), None
        try:
            self.respond(status, kind, body, filename)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return

    do_GET = do_POST = do_PUT = handle_request


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve the synthetic relay behind a trusted HTTPS proxy.")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--database", type=Path, default=Path("data/handover-relay/relay.sqlite3"))
    args = parser.parse_args()
    try:
        key = bytes.fromhex(os.environ["SECVERSE_RELAY_DATA_KEY"])
        sender = os.environ["SECVERSE_RELAY_TOKEN"]
        hospitals = {"demo-fhir": os.environ["SECVERSE_FHIR_HOSPITAL_TOKEN"],
                     "demo-pdf": os.environ["SECVERSE_PDF_HOSPITAL_TOKEN"]}
        if len(key) != 32:
            raise ValueError
    except (KeyError, ValueError):
        parser.error("Configure the relay's 32-byte hexadecimal data key and three distinct role tokens.")
    args.database.parent.mkdir(parents=True, exist_ok=True)
    try:
        with RelayServer(args.port, RelayStore(args.database, key), sender, hospitals,
                         os.environ.get("SECVERSE_RELAY_HOST")) as server:
            print(f"Synthetic handover relay listening on 127.0.0.1:{server.server_port}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
