from __future__ import annotations

import argparse
import base64
import csv
import hmac
import io
import json
import logging
import os
import re
import sqlite3
import ssl
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid5

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.dispatch import DispatchCenter
from app.handover_protocol import DOCUMENT_STATES, FACILITIES, IDENTIFIER_SYSTEM, MAX_PACKET_BYTES
from app.map_services import (
    TILE_STYLES,
    TileCache,
    nominatim_search,
    osrm_driving_route,
    overpass_nearby_hospitals,
)
from app.storage import Store, json_bytes, utc_now
from app.triage_protocols import list_protocols_summary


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
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA busy_timeout=5000")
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
            db.execute("""CREATE TABLE IF NOT EXISTS live_clinical (
                unit_id TEXT PRIMARY KEY,
                encounter_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                call_id TEXT,
                updated TEXT NOT NULL,
                payload BLOB NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS login_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role TEXT NOT NULL,
                actor TEXT NOT NULL,
                portal TEXT NOT NULL,
                status TEXT NOT NULL,
                client_ip TEXT NOT NULL,
                detail TEXT NOT NULL,
                at TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS dispatch_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                updated TEXT NOT NULL,
                payload BLOB NOT NULL
            )""")

    def save_dispatch_state(self, data: dict) -> None:
        contents = json_bytes(data)
        nonce = os.urandom(12)
        blob = nonce + self.cipher.encrypt(nonce, contents, b"secverse/relay/dispatch/v1")
        with self.transaction() as db:
            db.execute(
                """INSERT INTO dispatch_state (id, updated, payload) VALUES (1, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET updated=excluded.updated, payload=excluded.payload""",
                (utc_now(), blob),
            )

    def load_dispatch_state(self) -> dict | None:
        with self.transaction(write=False) as db:
            row = db.execute("SELECT payload FROM dispatch_state WHERE id=1").fetchone()
        if not row:
            return None
        blob = row["payload"]
        return json.loads(self.cipher.decrypt(blob[:12], blob[12:], b"secverse/relay/dispatch/v1"))

    def record_login(self, role: str, actor: str, portal: str, status: str, client_ip: str, detail: str = "") -> None:
        with self.transaction() as db:
            db.execute(
                "INSERT INTO login_log (role, actor, portal, status, client_ip, detail, at) VALUES (?,?,?,?,?,?,?)",
                (role, actor, portal, status, client_ip, detail[:160], utc_now()),
            )
            db.execute("DELETE FROM login_log WHERE id <= (SELECT COALESCE(MAX(id), 0) - 500 FROM login_log)")

    def recent_logins(self, limit: int = 80, *, actor: str | None = None) -> list[dict]:
        with self.transaction(write=False) as db:
            if actor:
                rows = db.execute(
                    "SELECT id, role, actor, portal, status, client_ip, detail, at FROM login_log "
                    "WHERE actor=? ORDER BY id DESC LIMIT ?",
                    (actor, limit),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT id, role, actor, portal, status, client_ip, detail, at FROM login_log "
                    "ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(row) for row in rows]

    def upsert_live_clinical(self, unit_id: str, data: dict) -> dict:
        encounter_id = str(UUID(str(data.get("encounter_id") or "")))
        revision = assignment_version(data.get("revision"))
        if str(data.get("unit_id") or unit_id) != unit_id:
            raise RelayError(403, "Unit mismatch for live clinical update.")
        clean = {**data, "unit_id": unit_id, "encounter_id": encounter_id, "revision": revision}
        contents = json_bytes(clean)
        nonce = os.urandom(12)
        aad = f"secverse/relay/live/v1/{unit_id}".encode()
        blob = nonce + self.cipher.encrypt(nonce, contents, aad)
        now = utc_now()
        call_id = str(data.get("call_id") or "") or None
        with self.transaction() as db:
            db.execute(
                """INSERT INTO live_clinical (unit_id, encounter_id, revision, call_id, updated, payload)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(unit_id) DO UPDATE SET
                   encounter_id=excluded.encounter_id, revision=excluded.revision,
                   call_id=excluded.call_id, updated=excluded.updated, payload=excluded.payload""",
                (unit_id, encounter_id, revision, call_id, now, blob),
            )
        return {"ok": True, "unit_id": unit_id, "encounter_id": encounter_id, "revision": revision, "updated": now}

    def list_live_clinical(self) -> list[dict]:
        with self.transaction(write=False) as db:
            rows = db.execute("SELECT unit_id, updated, payload FROM live_clinical ORDER BY updated DESC LIMIT 50").fetchall()
        out = []
        for row in rows:
            blob = row["payload"]
            aad = f"secverse/relay/live/v1/{row['unit_id']}".encode()
            item = json.loads(self.cipher.decrypt(blob[:12], blob[12:], aad))
            item["relay_updated_at"] = row["updated"]
            out.append(item)
        return out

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

    def list_transfers(self, limit: int = 100) -> list[dict]:
        with self.transaction(write=False) as db:
            rows = db.execute("SELECT * FROM transfers ORDER BY updated DESC LIMIT ?", (limit,)).fetchall()
            return [{**self.metadata(row), "clinical_revision": row["revision"],
                     "facility_name": FACILITIES[row["facility"]][0],
                     "facility_mode": FACILITIES[row["facility"]][1]} for row in rows]

    def recent_audit(self, limit: int = 40) -> list[dict]:
        with self.transaction(write=False) as db:
            rows = db.execute(
                "SELECT id, encounter, version, facility, actor, action, at FROM relay_audit ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]

    def inbox(self, hospital: str) -> dict:
        with self.transaction(write=False) as db:
            rows = db.execute("SELECT * FROM transfers WHERE facility=? ORDER BY updated DESC LIMIT 100", (hospital,)).fetchall()
            charts = db.execute("""SELECT reference,encounter,document_id,imported FROM demo_hospital_charts
                                  WHERE facility=? ORDER BY imported DESC LIMIT 100""", (hospital,))
            return {"hospital": FACILITIES[hospital][0], "mode": FACILITIES[hospital][1],
                    "transfers": [self.metadata(row) for row in rows], "charts": [dict(chart) for chart in charts]}

    def chart_detail(self, facility: str, encounter: str) -> dict:
        bundle = json.loads(self.chart(facility, encounter))
        entries = bundle.get("entry") or []
        composition = entries[0]["resource"] if entries else {}
        meds, procs, obs = [], [], []
        patient_id = encounter[:8].upper()
        for item in entries:
            res = item.get("resource", {})
            rtype = res.get("resourceType")
            if rtype == "Patient" and res.get("identifier"):
                patient_id = res["identifier"][0].get("value", patient_id)
            elif rtype == "MedicationAdministration":
                dosage = res.get("dosage", {})
                dose_obj = dosage.get("dose")
                dose_txt = f"{dose_obj['value']} {dose_obj['unit']}" if dose_obj else dosage.get("text", "")
                route_txt = dosage.get("route", {}).get("text", "")
                meds.append({"name": res.get("medicationCodeableConcept", {}).get("text", ""),
                             "dose": dose_txt, "route": route_txt})
            elif rtype == "Procedure":
                procs.append({"name": res.get("code", {}).get("text", "")})
            elif rtype == "Observation":
                obs.append({"name": res.get("code", {}).get("text", ""),
                            "value": res.get("valueString", "")})
        return {
            "encounter": encounter,
            "document_id": bundle.get("id"),
            "timestamp": bundle.get("timestamp"),
            "title": composition.get("title", "Prehospital handover"),
            "patient_id": patient_id,
            "medications": meds,
            "procedures": procs,
            "observations": obs,
        }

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
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, port: int, store: RelayStore, sender_token: str, hospital_tokens: dict[str, str],
                 allowed_host: str | None = None, *, desktop_data: Path | None = None,
                 live_network: bool = False, tls_cert: Path | None = None, tls_key: Path | None = None,
                 bind_host: str = "127.0.0.1", ambulance_tokens: dict[str, str] | None = None,
                 production: bool = False, fleet_config: dict | None = None,
                 carrier_token: str | None = None, allowed_origins: str | None = None):
        amb_tokens = dict(ambulance_tokens or {})
        tokens = [sender_token, *hospital_tokens.values(), *amb_tokens.values()]
        if carrier_token:
            tokens.append(carrier_token)
        if hospital_tokens.keys() != FACILITIES.keys() or len(set(tokens)) != len(tokens) or any(
                not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token) for token in tokens):
            raise ValueError("Configure one distinct access token for each role.")
        if bool(tls_cert) != bool(tls_key):
            raise ValueError("Configure both tls_cert and tls_key together.")
        self.store = store
        self.tokens = {"sender": sender_token, **hospital_tokens, **{f"ambulance:{k}": v for k, v in amb_tokens.items()}}
        if carrier_token:
            self.tokens["carrier"] = carrier_token
        self.desktop_data = desktop_data
        self.live_network = live_network
        self.bind_host = bind_host
        self.dispatch_lock = Lock()
        self._auth_lock = Lock()
        self._auth_failures: dict[str, list[float]] = {}
        self.tls_enabled = False
        self.map_style = "street"
        self.allowed_origins = {
            item.strip().rstrip("/")
            for item in (allowed_origins or os.environ.get("SECVERSE_ALLOWED_ORIGINS", "")).split(",")
            if item.strip() and item.strip() != "*"
        }
        self.audit_log = logging.getLogger(f"secverse.relay.{id(self)}")
        self.audit_log.setLevel(logging.INFO)
        if not self.audit_log.handlers:
            log_file = store.path.parent / "relay-access.log"
            handler = RotatingFileHandler(log_file, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            self.audit_log.addHandler(handler)
            self.audit_log.propagate = False
        saved_dispatch = store.load_dispatch_state()
        if saved_dispatch and (not production or saved_dispatch.get("production_mode")):
            saved_style = saved_dispatch.get("map_style")
            if isinstance(saved_style, str) and saved_style in TILE_STYLES:
                self.map_style = saved_style
            self.dispatch = DispatchCenter.from_dict(saved_dispatch)
        elif fleet_config:
            self.dispatch = DispatchCenter.from_config(fleet_config, production=production)
        else:
            self.dispatch = DispatchCenter.production() if production else DispatchCenter.demo()
        self._last_step = monotonic()
        tile_dir = (desktop_data / "map_tiles") if desktop_data else (store.path.parent / "map_tiles")
        self.tile_cache = TileCache(tile_dir)
        super().__init__((bind_host, port), RelayHandler)
        if tls_cert and tls_key:
            cert_path = Path(tls_cert).resolve()
            key_path = Path(tls_key).resolve()
            if not cert_path.is_file() or not key_path.is_file():
                self.server_close()
                raise FileNotFoundError("Configured TLS certificate or key file does not exist.")
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
            self.socket = ctx.wrap_socket(self.socket, server_side=True)
            self.tls_enabled = True
        self.hosts = {f"{host}:{self.server_port}" for host in ("127.0.0.1", "localhost")}
        if bind_host not in {"127.0.0.1", "localhost", "0.0.0.0", "::"}:
            self.hosts.add(f"{bind_host.lower()}:{self.server_port}")
            self.hosts.add(bind_host.lower())
        if allowed_host:
            for item in allowed_host.split(","):
                cleaned = item.strip().lower()
                if cleaned and cleaned != "*":
                    self.hosts.add(cleaned)
                    if ":" not in cleaned:
                        self.hosts.add(f"{cleaned}:{self.server_port}")

    def check_auth_rate_limit(self, client_ip: str, *, window_s: float = 60.0, max_failures: int = 10) -> None:
        cutoff = monotonic() - window_s
        with self._auth_lock:
            recent = [ts for ts in self._auth_failures.get(client_ip, []) if ts >= cutoff]
            if recent:
                self._auth_failures[client_ip] = recent
            else:
                self._auth_failures.pop(client_ip, None)
            if len(recent) >= max_failures:
                raise RelayError(429, "Too many unauthorized attempts. Wait 60 seconds.")

    def record_auth_failure(self, client_ip: str, *, window_s: float = 60.0) -> None:
        now = monotonic()
        cutoff = now - window_s
        with self._auth_lock:
            recent = [ts for ts in self._auth_failures.get(client_ip, []) if ts >= cutoff]
            recent.append(now)
            self._auth_failures[client_ip] = recent

    def clear_auth_failures(self, client_ip: str) -> None:
        with self._auth_lock:
            self._auth_failures.pop(client_ip, None)

    def _save_dispatch_locked(self) -> None:
        state = self.dispatch.to_dict()
        state["map_style"] = self.map_style
        self.store.save_dispatch_state(state)

    def _serialize_dispatch(self) -> dict:
        return {
            "running": self.dispatch.running,
            "auto_simulate": self.dispatch.auto_simulate,
            "production_mode": self.dispatch.production_mode,
            "map_style": self.map_style,
            "center": [self.dispatch.center_lat, self.dispatch.center_lon],
            "tile_styles": {k: v[0] for k, v in TILE_STYLES.items()},
            "calls": [
                {
                    "call_id": c.call_id, "priority": c.priority, "complaint": c.complaint,
                    "location": c.location, "lat": c.lat, "lon": c.lon,
                    "received_at": c.received_at, "status": c.status,
                    "assigned_unit_id": c.assigned_unit_id, "hospital_id": c.hospital_id,
                    "caller_phone": c.caller_phone, "location_source": c.location_source,
                    "triage_notes": c.triage_notes, "acknowledged": c.acknowledged,
                    "triage_protocol": c.triage_protocol, "determinant_code": c.determinant_code,
                    "pai_instructions": c.pai_instructions, "backup_unit_ids": c.backup_unit_ids,
                    "escalation_level": c.escalation_level, "ed_activation": c.ed_activation,
                    "ed_bay": c.ed_bay, "uncertainty_m": c.uncertainty_m,
                    "patient_contact_at": c.patient_contact_at,
                    "milestones": c.milestones, "notes": c.notes,
                }
                for c in self.dispatch.calls
            ],
            "ambulances": [
                {
                    "unit_id": u.unit_id, "tier": u.tier, "crew": u.crew,
                    "lat": u.lat, "lon": u.lon, "status": u.status,
                    "speed_kmh": round(u.speed_kmh), "heading_deg": round(u.heading_deg, 1),
                    "assigned_call_id": u.assigned_call_id, "target_hospital_id": u.target_hospital_id,
                    "eta_min": self.dispatch.unit_eta_minutes(u),
                    "route_points": u.route_points, "hospital_route_points": u.hospital_route_points,
                }
                for u in self.dispatch.ambulances
            ],
            "hospitals": [
                {
                    "hospital_id": h.hospital_id, "name": h.name, "capability": h.capability,
                    "lat": h.lat, "lon": h.lon, "ed_beds_free": h.ed_beds_free,
                    "icu_beds_free": h.icu_beds_free, "status": h.status, "source": h.source,
                    "exchange_facility": h.exchange_facility,
                    "exchange_label": FACILITIES[h.exchange_facility][0],
                    "exchange_mode": FACILITIES[h.exchange_facility][1],
                }
                for h in self.dispatch.hospitals
            ],
        }

    def _desktop_encounters(self) -> list[dict]:
        if not self.desktop_data or not (self.desktop_data / "secverse.sqlite3").exists():
            return []
        from app.handover_transfer import Outbox
        from app.reporting import report_status

        work_store = Store(self.desktop_data)
        outbox_rows = {row["encounter"]: row for row in Outbox(self.desktop_data).rows()}
        result = []
        for summary in work_store.records():
            if summary.get("status") != "closed" or not summary.get("patient", {}).get("synthetic"):
                continue
            try:
                full = work_store.get(summary["id"])
                reviewed = report_status(full) == "REVIEWED"
            except (KeyError, ValueError, sqlite3.Error):
                reviewed = False
            row = outbox_rows.get(summary["id"])
            result.append({
                "id": summary["id"],
                "patient_id": summary["patient"]["id"],
                "started_at": summary["started_at"],
                "closed_at": summary["closed_at"],
                "reviewed": reviewed,
                "outbox_state": row["state"] if row else None,
                "outbox_facility": row["facility"] if row else None,
                "receipt": row["message"] if row else "",
            })
        return result

    def _step_dispatch_locked(self) -> dict:
        now = monotonic()
        elapsed = now - self._last_step
        if self.dispatch.running and elapsed >= 1.0:
            self.dispatch.step(min(3.0, elapsed))
            self._last_step = now
        return self._serialize_dispatch()

    def operator_state(self) -> dict:
        with self.dispatch_lock:
            dispatch_data = self._step_dispatch_locked()
            sla = self.dispatch.response_sla_metrics()
        return {
            "dispatch": dispatch_data,
            "sla": sla,
            "protocols": list_protocols_summary(),
            "facilities": {k: {"name": v[0], "mode": v[1]} for k, v in FACILITIES.items()},
            "transfers": self.store.list_transfers(),
            "encounters": self._desktop_encounters(),
            "live_clinical": self.store.list_live_clinical(),
            "logins": self.store.recent_logins(80),
            "audit": self.store.recent_audit(),
            "desktop_linked": bool(self.desktop_data),
        }

    def ambulance_state(self, unit_id: str) -> dict:
        with self.dispatch_lock:
            dispatch_data = self._step_dispatch_locked()
            unit_obj = self.dispatch.find_unit(unit_id)
            if not unit_obj:
                raise RelayError(404, f"Unknown ambulance unit: {unit_id}")
            nav = self.dispatch.navigation_summary(unit_id)
        unit_data = next(u for u in dispatch_data["ambulances"] if u["unit_id"] == unit_id)
        call_data = next((c for c in dispatch_data["calls"] if c["call_id"] == unit_data["assigned_call_id"]), None)
        hosp_id = unit_data["target_hospital_id"] or (call_data["hospital_id"] if call_data else None)
        hospital_data = next((h for h in dispatch_data["hospitals"] if h["hospital_id"] == hosp_id), None)
        return {
            "unit": unit_data,
            "active_call": call_data,
            "target_hospital": hospital_data,
            "navigation": nav,
            "all_calls": [c for c in dispatch_data["calls"] if c["status"] != "Cleared"],
            "all_ambulances": dispatch_data["ambulances"],
            "hospitals": dispatch_data["hospitals"],
            "tile_styles": dispatch_data["tile_styles"],
            "map_style": dispatch_data["map_style"],
            "center": dispatch_data["center"],
            "facilities": {k: {"name": v[0], "mode": v[1]} for k, v in FACILITIES.items()},
            "transfers": self.store.list_transfers(),
            "encounters": self._desktop_encounters(),
            "desktop_linked": bool(self.desktop_data),
        }

    def hospital_map_state(self, facility: str) -> dict:
        with self.dispatch_lock:
            dispatch_data = self._step_dispatch_locked()
        hosp_pins = [h for h in dispatch_data["hospitals"] if h["exchange_facility"] == facility]
        if not hosp_pins:
            hosp_pins = dispatch_data["hospitals"][:1]
        hosp_ids = {h["hospital_id"] for h in dispatch_data["hospitals"] if h["exchange_facility"] == facility}
        incoming_units = [
            u for u in dispatch_data["ambulances"]
            if u["status"] in {"En Route", "On Scene", "Transporting"} and u["target_hospital_id"] in hosp_ids
        ]
        call_ids = {u["assigned_call_id"] for u in incoming_units if u.get("assigned_call_id")}
        calls = [c for c in dispatch_data["calls"] if c["call_id"] in call_ids]
        center = (
            [hosp_pins[0]["lat"], hosp_pins[0]["lon"]] if hosp_pins else dispatch_data["center"]
        )
        return {
            "center": center,
            "map_style": dispatch_data["map_style"],
            "tile_styles": dispatch_data["tile_styles"],
            "hospitals": hosp_pins,
            "ambulances": incoming_units,
            "calls": calls,
        }

    def hospital_incoming_units(self, facility: str) -> list[dict]:
        with self.dispatch_lock:
            dispatch_data = self._step_dispatch_locked()
        live_by_unit = {item["unit_id"]: item for item in self.store.list_live_clinical()}
        hosp_map = {h["hospital_id"]: h for h in dispatch_data["hospitals"] if h["exchange_facility"] == facility}
        calls_map = {c["call_id"]: c for c in dispatch_data["calls"]}
        incoming = []
        for unit in dispatch_data["ambulances"]:
            if unit["status"] in {"En Route", "On Scene", "Transporting"} and unit["target_hospital_id"] in hosp_map:
                hosp = hosp_map[unit["target_hospital_id"]]
                call = calls_map.get(unit["assigned_call_id"], {})
                live = live_by_unit.get(unit["unit_id"])
                incoming.append({
                    "unit_id": unit["unit_id"],
                    "tier": unit["tier"],
                    "crew": unit["crew"],
                    "status": unit["status"],
                    "eta_min": unit["eta_min"],
                    "hospital_name": hosp["name"],
                    "call_id": unit["assigned_call_id"],
                    "priority": call.get("priority", ""),
                    "complaint": call.get("complaint", ""),
                    "ed_activation": call.get("ed_activation", ""),
                    "ed_bay": call.get("ed_bay", ""),
                    "escalation_level": call.get("escalation_level", "Standard"),
                    "live_clinical": (
                        {
                            "patient_id": live.get("patient_id"),
                            "incident": live.get("incident"),
                            "vitals": live.get("vitals", [])[:4],
                            "confirmed_count": live.get("confirmed_count", 0),
                            "pending_count": live.get("pending_count", 0),
                        }
                        if live else None
                    ),
                })
        return incoming

    def hospital_inbox_payload(self, facility: str) -> dict:
        payload = self.store.inbox(facility)
        payload["incoming_units"] = self.hospital_incoming_units(facility)
        payload["map_data"] = self.hospital_map_state(facility)
        payload["logins"] = self.store.recent_logins(30, actor=facility)
        return payload

    def handle_hospital_capacity(self, facility: str, data: dict) -> dict:
        hospital_id = str(data.get("hospital_id") or "").strip()
        status = str(data.get("status") or "").strip()
        if status and status not in {"Open", "Busy", "Divert"}:
            raise RelayError(400, "Hospital status must be Open, Busy, or Divert.")
        try:
            ed_beds = int(data["ed_beds_free"]) if data.get("ed_beds_free") is not None else None
            icu_beds = int(data["icu_beds_free"]) if data.get("icu_beds_free") is not None else None
        except (ValueError, TypeError):
            raise RelayError(400, "Bed counts must be integers.") from None
        with self.dispatch_lock:
            hospital = self.dispatch.find_hospital(hospital_id) if hospital_id else next(
                (h for h in self.dispatch.hospitals if h.exchange_facility == facility), None
            )
            if not hospital:
                raise RelayError(404, "Hospital not found.")
            if hospital.exchange_facility != facility:
                raise RelayError(403, "Forbidden: hospital capacity belongs to another facility.")
            self.dispatch.update_hospital_capacity(
                hospital.hospital_id, status=status or None, ed_beds_free=ed_beds, icu_beds_free=icu_beds,
            )
            self._save_dispatch_locked()
        return self.hospital_inbox_payload(facility)

    def handle_hospital_note(self, facility: str, data: dict) -> dict:
        call_id = str(data.get("call_id") or "").strip()
        note = str(data.get("text") or "").strip()
        if not call_id or not note:
            raise RelayError(400, "Select an incoming call and enter ED note text.")
        with self.dispatch_lock:
            call = self.dispatch.find_call(call_id)
            hosp = self.dispatch.find_hospital(call.hospital_id) if call else None
            if not call or not hosp:
                raise RelayError(404, "Incoming incident not found.")
            if hosp.exchange_facility != facility:
                raise RelayError(403, "Forbidden: incident is routed to another facility.")
            self.dispatch.add_call_note(call_id, f"ED:{hosp.name.split()[0]}", note)
            self._save_dispatch_locked()
        return self.hospital_inbox_payload(facility)

    def handle_hospital_activation(self, facility: str, data: dict) -> dict:
        call_id = str(data.get("call_id") or "").strip()
        if not call_id:
            raise RelayError(400, "Select an incoming call to assign specialty activation or bay.")
        with self.dispatch_lock:
            call = self.dispatch.find_call(call_id)
            hosp = self.dispatch.find_hospital(call.hospital_id) if call else None
            if not call or not hosp:
                raise RelayError(404, "Incoming incident not found.")
            if hosp.exchange_facility != facility:
                raise RelayError(403, "Forbidden: incident is routed to another facility.")
            self.dispatch.set_hospital_activation(
                call_id,
                ed_activation=data.get("ed_activation"),
                ed_bay=data.get("ed_bay"),
            )
            self._save_dispatch_locked()
        return self.hospital_inbox_payload(facility)

    def handle_telemetry_ingest(self, data: dict, source_actor: str = "carrier-aml") -> dict:
        """Ingest external Telecom ANI/ALI/AML or Vehicle eCall emergency webhook payloads."""
        complaint = str(data.get("complaint") or "Automated Emergency Beacon / eCall").strip()
        location = str(data.get("location") or "GPS / AML Sector Coordinates").strip()
        try:
            lat = float(data["lat"])
            lon = float(data["lon"])
            unc = float(data["uncertainty_m"]) if data.get("uncertainty_m") is not None else None
        except (KeyError, ValueError, TypeError):
            raise RelayError(400, "Valid WGS-84 lat and lon are required for telemetry ingestion.") from None
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            raise RelayError(400, "Coordinates out of valid WGS-84 range.")
        with self.dispatch_lock:
            call = self.dispatch.create_call(
                priority=str(data.get("priority") or "P1 Critical"),
                complaint=complaint,
                location=location,
                lat=lat,
                lon=lon,
                caller_phone=str(data.get("caller_phone") or ""),
                triage_notes=str(data.get("triage_notes") or ""),
                location_source=str(data.get("location_source") or "AML / eCall Webhook"),
                triage_protocol=str(data.get("triage_protocol") or ""),
                conscious=bool(data.get("conscious", True)),
                breathing=bool(data.get("breathing", True)),
                severe_bleeding=bool(data.get("severe_bleeding", False)),
                uncertainty_m=unc,
            )
            if data.get("auto_dispatch", True):
                self.dispatch.dispatch_nearest(call.call_id)
                self._populate_routes_locked()
            self._save_dispatch_locked()
        return {"ok": True, "call_id": call.call_id, "priority": call.priority, "status": call.status,
                "assigned_unit_id": call.assigned_unit_id, "source": source_actor}

    def export_incidents_csv(self) -> bytes:
        with self.dispatch_lock:
            rows = self.dispatch.export_incidents()
        buf = io.StringIO()
        fields = [
            "call_id", "priority", "determinant_code", "status", "complaint", "location",
            "lat", "lon", "location_source", "caller_phone", "assigned_unit_id",
            "backup_unit_ids", "hospital_id", "ed_activation", "ed_bay", "escalation_level",
            "received_at", "dispatched_at", "acknowledged_at", "on_scene_at",
            "patient_contact_at", "cleared_at",
        ]
        writer = csv.DictWriter(buf, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            safe_row = {}
            for k in fields:
                val = str(row.get(k, ""))
                if val.startswith(("=", "+", "-", "@", "\t", "\r")):
                    val = "'" + val
                safe_row[k] = val
            writer.writerow(safe_row)
        return buf.getvalue().encode("utf-8")

    def _populate_routes_locked(self) -> None:
        if not self.live_network:
            return
        for unit in self.dispatch.ambulances:
            call = self.dispatch.find_call(unit.assigned_call_id)
            hospital = self.dispatch.find_hospital(unit.target_hospital_id)
            if call and unit.status == "En Route" and not unit.route_points:
                if route := osrm_driving_route(unit.lat, unit.lon, call.lat, call.lon):
                    self.dispatch.set_unit_route(unit.unit_id, "to_call", *route)
            if call and hospital and not unit.hospital_route_points:
                if route := osrm_driving_route(call.lat, call.lon, hospital.lat, hospital.lon):
                    self.dispatch.set_unit_route(unit.unit_id, "to_hospital", *route)

    def handle_operator_action(self, data: dict) -> dict:
        action = data.get("action")
        if action == "set_map_style":
            style = str(data.get("style") or "")
            if style not in TILE_STYLES:
                raise RelayError(400, "Unsupported map layer style.")
            with self.dispatch_lock:
                self.map_style = style
                self._save_dispatch_locked()
            return self.operator_state()
        if action in {"toggle_cad", "toggle_simulation", "new_call", "create_call", "dispatch_nearest",
                      "dispatch_backup", "recall_unit", "merge_calls", "toggle_unit_oos",
                      "assign_hospital", "clear_call", "add_note", "search",
                      "refresh_hospitals", "prefetch_tiles"}:
            with self.dispatch_lock:
                if action == "toggle_cad":
                    self.dispatch.running = not self.dispatch.running
                elif action == "toggle_simulation":
                    self.dispatch.auto_simulate = not self.dispatch.auto_simulate
                elif action == "new_call":
                    self.dispatch.add_incoming_call()
                elif action == "create_call":
                    complaint = str(data.get("complaint") or "").strip()
                    location = str(data.get("location") or "").strip()
                    if not complaint or not location:
                        raise RelayError(400, "Enter both chief complaint and incident location.")
                    raw_lat, raw_lon = data.get("lat"), data.get("lon")
                    try:
                        lat = float(raw_lat) if raw_lat not in {None, ""} else None
                        lon = float(raw_lon) if raw_lon not in {None, ""} else None
                    except (ValueError, TypeError):
                        raise RelayError(400, "Latitude and longitude must be valid numbers.") from None
                    if (lat is not None and not -90.0 <= lat <= 90.0) or (lon is not None and not -180.0 <= lon <= 180.0):
                        raise RelayError(400, "Coordinates out of valid WGS-84 range.")
                    loc_src = "AML / Pin Drop" if (lat is not None and lon is not None) else "112 Intake"
                    if (lat is None or lon is None) and self.live_network:
                        if found := nominatim_search(location):
                            lat, lon, _ = found
                            loc_src = "Geocoded Address"
                    call = self.dispatch.create_call(
                        priority=str(data.get("priority") or "P2 Urgent"),
                        complaint=complaint,
                        location=location,
                        lat=lat,
                        lon=lon,
                        caller_phone=str(data.get("caller_phone") or ""),
                        triage_notes=str(data.get("triage_notes") or ""),
                        location_source=loc_src,
                        triage_protocol=str(data.get("triage_protocol") or ""),
                        conscious=bool(data.get("conscious", True)),
                        breathing=bool(data.get("breathing", True)),
                        severe_bleeding=bool(data.get("severe_bleeding", False)),
                    )
                    if data.get("auto_dispatch"):
                        self.dispatch.dispatch_nearest(call.call_id)
                        self._populate_routes_locked()
                elif action == "dispatch_nearest":
                    call_id = str(data.get("call_id") or "")
                    unit_id = str(data.get("unit_id") or "").strip() or None
                    if not self.dispatch.dispatch_nearest(call_id, unit_id=unit_id):
                        raise RelayError(409, "No suitable available unit or open call to dispatch.")
                    self._populate_routes_locked()
                elif action == "dispatch_backup":
                    call_id = str(data.get("call_id") or "")
                    unit_id = str(data.get("unit_id") or "").strip() or None
                    if not self.dispatch.dispatch_nearest(call_id, unit_id=unit_id, backup=True):
                        raise RelayError(409, "No available backup unit to assign to this call.")
                    self._populate_routes_locked()
                elif action == "recall_unit":
                    call_id = str(data.get("call_id") or "")
                    unit_id = str(data.get("unit_id") or "").strip() or None
                    if not self.dispatch.recall_unit(call_id, unit_id=unit_id):
                        raise RelayError(409, "No active unit assigned to recall.")
                elif action == "merge_calls":
                    primary_id = str(data.get("primary_call_id") or "")
                    dup_id = str(data.get("duplicate_call_id") or "")
                    if not self.dispatch.merge_calls(primary_id, dup_id):
                        raise RelayError(409, "Select two distinct active calls to merge.")
                elif action == "toggle_unit_oos":
                    unit_id = str(data.get("unit_id") or "")
                    oos = data.get("out_of_service")
                    unit_obj = self.dispatch.find_unit(unit_id)
                    if not unit_obj:
                        raise RelayError(404, "Unit not found.")
                    desired = (unit_obj.status == "Available") if oos is None else bool(oos)
                    if not self.dispatch.set_unit_out_of_service(unit_id, desired):
                        raise RelayError(409, "Cannot change Out-of-Service state while unit is on an active call.")
                elif action == "prefetch_tiles":
                    if not self.live_network:
                        raise RelayError(503, "Offline mode: tile prefetcher requires live network access.")
                    self.tile_cache.prefetch_sector(
                        self.dispatch.center_lat,
                        self.dispatch.center_lon,
                        styles=(self.map_style,),
                        zooms=(12, 13, 14),
                        radius_tiles=1,
                    )
                elif action == "assign_hospital":
                    call_id = str(data.get("call_id") or "")
                    hospital_id = str(data.get("hospital_id") or "")
                    if not self.dispatch.assign_hospital(call_id, hospital_id):
                        raise RelayError(409, "Hospital is on divert or call was cleared.")
                    self._populate_routes_locked()
                elif action == "clear_call":
                    call_id = str(data.get("call_id") or "")
                    if not self.dispatch.clear_call(call_id):
                        raise RelayError(404, "Call not found.")
                elif action == "add_note":
                    call_id = str(data.get("call_id") or "")
                    note = str(data.get("text") or "").strip()
                    if not note or not self.dispatch.add_call_note(call_id, "Operator", note):
                        raise RelayError(400, "Select a call and enter a CAD note.")
                elif action == "search":
                    query = str(data.get("query") or "").strip()
                    if not query:
                        raise RelayError(400, "Enter a city, area, or hospital name.")
                    found = nominatim_search(query) if self.live_network else None
                    if not found:
                        raise RelayError(404, "Location lookup unavailable or not found.")
                    lat, lon, _ = found
                    self.dispatch.recenter_sector(lat, lon)
                    if hospitals := overpass_nearby_hospitals(lat, lon):
                        self.dispatch.set_hospitals_from_osm(hospitals)
                    self._populate_routes_locked()
                elif action == "refresh_hospitals":
                    if not self.live_network:
                        raise RelayError(503, "Live hospital lookup disabled in offline mode.")
                    if hospitals := overpass_nearby_hospitals(self.dispatch.center_lat, self.dispatch.center_lon):
                        self.dispatch.set_hospitals_from_osm(hospitals)
                        self._populate_routes_locked()
                self._save_dispatch_locked()
            return self.operator_state()

        if action == "seed_encounter":
            if not self.desktop_data:
                raise RelayError(400, "Desktop encounter store is not linked to this relay.")
            from app.encounters import Encounters

            work_store = Store(self.desktop_data)
            workflow = Encounters(work_store, lambda _: [])
            for phrase in (
                "Start a new encounter",
                "At 14:15 aspirin 300 mg was given orally.",
                "Confirm",
                "Oxygen was administered.",
                "Confirm",
                "Finish the encounter",
                "Confirm close",
            ):
                reply = workflow.handle(phrase)
                if reply.text == "An encounter is already open.":
                    raise RelayError(409, "Finish the active desktop encounter before seeding a demo record.")
            return self.operator_state()

        if action in {"queue_transfer", "auto_deliver"}:
            if not self.desktop_data:
                raise RelayError(400, "Desktop encounter store is not linked to this relay.")
            encounter = str(UUID(str(data.get("encounter_id") or "")))
            facility = str(data.get("facility") or "")
            if facility not in FACILITIES:
                raise RelayError(400, "Choose a valid receiving hospital profile.")
            from app.handover_transfer import Outbox, RelayClient, auto_deliver_handover

            sender_client = RelayClient(f"http://127.0.0.1:{self.server_port}", self.tokens["sender"])
            outbox = Outbox(self.desktop_data)
            try:
                if action == "auto_deliver":
                    hospital_tokens = {k: v for k, v in self.tokens.items() if k in FACILITIES}
                    auto_deliver_handover(outbox, sender_client, encounter, facility, hospital_tokens)
                else:
                    outbox.queue(encounter, facility)
                    outbox.sync(sender_client)
            except (KeyError, ValueError) as error:
                raise RelayError(409, str(error)) from None
            return self.operator_state()

        if action == "approve_consent":
            encounter = str(UUID(str(data.get("encounter_id") or "")))
            version = assignment_version(data.get("version"))
            self.store.operate(encounter, None, "approve", {"version": version})
            if self.desktop_data and (self.desktop_data / "handover-outbox.sqlite3").exists():
                from app.handover_transfer import Outbox, RelayClient

                sender_client = RelayClient(f"http://127.0.0.1:{self.server_port}", self.tokens["sender"])
                Outbox(self.desktop_data).sync(sender_client)
            return self.operator_state()

        raise RelayError(400, "Unsupported operator action.")

    def handle_ambulance_action(self, unit_id: str, data: dict) -> dict:
        action = str(data.get("action") or "")
        if action in {"acknowledge", "arrived_scene", "patient_contact", "begin_transport",
                      "arrived_hospital", "set_hospital", "update_location",
                      "request_backup", "escalate_mci", "toggle_oos"}:
            with self.dispatch_lock:
                ok = self.dispatch.ambulance_action(
                    unit_id,
                    action,
                    hospital_id=str(data.get("hospital_id") or "").strip() or None,
                    lat=float(data["lat"]) if data.get("lat") is not None else None,
                    lon=float(data["lon"]) if data.get("lon") is not None else None,
                    speed_kmh=float(data["speed_kmh"]) if data.get("speed_kmh") is not None else None,
                    heading_deg=float(data["heading_deg"]) if data.get("heading_deg") is not None else None,
                )
                if not ok:
                    raise RelayError(409, "Action unavailable for current unit or call state.")
                if action in {"begin_transport", "set_hospital", "update_location"}:
                    self._populate_routes_locked()
                self._save_dispatch_locked()
            return self.ambulance_state(unit_id)

        if action == "add_note":
            note = str(data.get("text") or "").strip()
            with self.dispatch_lock:
                unit_obj = self.dispatch.find_unit(unit_id)
                call_id = unit_obj.assigned_call_id if unit_obj else None
                if not note or not call_id or not self.dispatch.add_call_note(call_id, unit_id, note):
                    raise RelayError(400, "Active assigned call and note text required.")
                self._save_dispatch_locked()
            return self.ambulance_state(unit_id)

        if action in {"queue_transfer", "auto_deliver", "approve_consent"}:
            if action == "approve_consent":
                encounter = str(UUID(str(data.get("encounter_id") or "")))
                version = assignment_version(data.get("version"))
                self.store.operate(encounter, None, "approve", {"version": version})
                if self.desktop_data and (self.desktop_data / "handover-outbox.sqlite3").exists():
                    from app.handover_transfer import Outbox, RelayClient

                    sender_client = RelayClient(f"http://127.0.0.1:{self.server_port}", self.tokens["sender"])
                    Outbox(self.desktop_data).sync(sender_client)
                return self.ambulance_state(unit_id)
            if not self.desktop_data:
                raise RelayError(400, "Desktop encounter store is not linked to this cloud relay.")
            encounter = str(UUID(str(data.get("encounter_id") or "")))
            facility = str(data.get("facility") or "")
            if facility not in FACILITIES:
                with self.dispatch_lock:
                    unit_obj = self.dispatch.find_unit(unit_id)
                    hosp = self.dispatch.find_hospital(unit_obj.target_hospital_id if unit_obj else None)
                    facility = hosp.exchange_facility if hosp else "demo-fhir"
            from app.handover_transfer import Outbox, RelayClient, auto_deliver_handover

            sender_client = RelayClient(f"http://127.0.0.1:{self.server_port}", self.tokens["sender"])
            outbox = Outbox(self.desktop_data)
            try:
                if action == "auto_deliver":
                    hospital_tokens = {k: v for k, v in self.tokens.items() if k in FACILITIES}
                    auto_deliver_handover(outbox, sender_client, encounter, facility, hospital_tokens)
                else:
                    outbox.queue(encounter, facility)
                    outbox.sync(sender_client)
            except (KeyError, ValueError) as error:
                raise RelayError(409, str(error)) from None
            return self.ambulance_state(unit_id)

        raise RelayError(400, "Unsupported ambulance action.")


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
            self._body_drained = True
            data = json.loads(self.rfile.read(length))
            json_bytes(data)
        except (ValueError, RecursionError):
            raise RelayError(400, "Invalid JSON request.") from None
        if not isinstance(data, dict):
            raise RelayError(400, "Expected a JSON object.")
        return data

    def respond(self, status, kind, body, filename=None):
        if not getattr(self, "_body_drained", False) and self.command in {"POST", "PUT"}:
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                length = 0
            if 0 < length <= 65536:
                try:
                    self.rfile.read(length)
                except OSError:
                    pass
        self.send_response(status)
        self.send_header("Connection", "close")
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; "
                         "img-src 'self' blob: data:; connect-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
        if self.server.tls_enabled:
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        origin = self.headers.get("Origin", "").rstrip("/")
        if origin and origin in self.server.allowed_origins:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, OPTIONS")
            self.send_header("Vary", "Origin")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def _serve_tile(self, parts: list[str]) -> tuple[str, bytes, None]:
        style = parts[3]
        try:
            z, x, y = int(parts[4]), int(parts[5][:-4].split("_")[0]), int(parts[5][:-4].split("_")[1])
            tile_file = self.server.tile_cache.tile_path(style, z, x, y)
        except (ValueError, IndexError):
            raise RelayError(400, "Invalid map tile coordinates.") from None
        if tile_file.is_file():
            return "image/png", tile_file.read_bytes(), None
        if self.server.live_network and (raw := self.server.tile_cache.fetch_tile(style, z, x, y)):
            return "image/png", raw, None
        raise RelayError(404, "Map tile unavailable.")

    def dispatch(self):
        if self.headers.get("Host", "").lower() not in self.server.hosts:
            raise RelayError(400, "Unknown relay host.")
        if not self.path.startswith("/"):
            raise RelayError(400, "Invalid request target.")
        parsed = urlsplit(self.path, allow_fragments=False)
        path = parsed.path
        if self.command == "GET" and path == "/healthz":
            with self.server.dispatch_lock:
                units = len(self.server.dispatch.ambulances)
                active = sum(c.status != "Cleared" for c in self.server.dispatch.calls)
                prod = self.server.dispatch.production_mode
            return "application/json", json_bytes({
                "status": "ok",
                "tls": self.server.tls_enabled,
                "production": prod,
                "units": units,
                "active_calls": active,
            }), None
        if self.command == "GET" and path == "/favicon.ico":
            return "image/x-icon", b"", None
        if self.command == "GET" and path in {"/", "/operator", "/hospital", "/ambulance", "/inbox.js", "/inbox.css"}:
            name, kind = {
                "/": ("hospital_inbox.html", "text/html; charset=utf-8"),
                "/operator": ("hospital_inbox.html", "text/html; charset=utf-8"),
                "/hospital": ("hospital_inbox.html", "text/html; charset=utf-8"),
                "/ambulance": ("hospital_inbox.html", "text/html; charset=utf-8"),
                "/inbox.js": ("hospital_inbox.js", "text/javascript; charset=utf-8"),
                "/inbox.css": ("hospital_inbox.css", "text/css; charset=utf-8"),
            }[path]
            return kind, Path(__file__).with_name(name).read_bytes(), None
        client_ip = str(self.client_address[0] if self.client_address else "unknown")
        self.server.check_auth_rate_limit(client_ip)
        supplied = self.headers.get("Authorization", "").encode()
        role = next((key for key, token in self.server.tokens.items()
                     if hmac.compare_digest(supplied, f"Bearer {token}".encode())), None)
        if role is None:
            self.server.record_auth_failure(client_ip)
            self.server.store.record_login("unknown", "unauthorized", path, "FAILED", client_ip, "Invalid bearer token")
            raise RelayError(401, "Enter an authorized demo access token.")
        self.server.clear_auth_failures(client_ip)
        store = self.server.store
        parts = path.strip("/").split("/")
        if self.command == "GET" and parts == ["api", "session"]:
            qs = parse_qs(parsed.query)
            portal = (qs.get("portal") or ["unified"])[0]
            client_tag = (qs.get("client") or ["web"])[0]
            if role == "sender":
                if portal == "hospital":
                    store.record_login("operator", "operator", f"/{portal}", "DENIED", client_ip,
                                       "Operator token rejected on Hospital app")
                    raise RelayError(403, "This is the Hospital Web App. Sign in with a Hospital Staff token.")
                store.record_login("operator", "operator", f"/{portal}", "SUCCESS", client_ip,
                                   f"112 Operator signed in ({client_tag})")
                return "application/json", json_bytes({
                    "role": "operator", "actor": "operator", "label": "112 Operator Dispatch & Transfer Control",
                }), None
            if role.startswith("ambulance:"):
                unit_id = role.split(":", 1)[1]
                if portal in {"operator", "hospital"}:
                    store.record_login("ambulance", unit_id, f"/{portal}", "DENIED", client_ip,
                                       f"Ambulance token rejected on /{portal}")
                    raise RelayError(403, f"Use the Windows Ambulance App (or /ambulance) for {unit_id}.")
                unit_obj = self.server.dispatch.find_unit(unit_id)
                store.record_login("ambulance", unit_id, f"/{portal}", "SUCCESS", client_ip,
                                   f"Ambulance {unit_id} connected ({client_tag})")
                return "application/json", json_bytes({
                    "role": "ambulance",
                    "actor": unit_id,
                    "unit_id": unit_id,
                    "tier": unit_obj.tier if unit_obj else "ALS",
                    "crew": unit_obj.crew if unit_obj else "Paramedic Crew",
                    "label": f"Ambulance MDT · {unit_id}",
                }), None
            if portal == "operator":
                store.record_login("hospital", role, f"/{portal}", "DENIED", client_ip,
                                   "Hospital token rejected on Operator app")
                raise RelayError(403, "This is the Operator Web App. Sign in with the Operator token.")
            store.record_login("hospital", role, f"/{portal}", "SUCCESS", client_ip,
                               f"{FACILITIES[role][0]} signed in ({client_tag})")
            return "application/json", json_bytes({
                "role": "hospital", "actor": role, "facility": role,
                "hospital": FACILITIES[role][0], "mode": FACILITIES[role][1],
                "label": f"{FACILITIES[role][0]} · {FACILITIES[role][1].upper()}",
            }), None

        if parts[:2] == ["api", "telemetry"]:
            if role not in {"sender", "carrier"}:
                raise RelayError(403, "Forbidden: carrier or operator role required.")
            if self.command == "POST" and parts == ["api", "telemetry", "webhook"]:
                return "application/json", json_bytes(self.server.handle_telemetry_ingest(self.payload(), role)), None
            raise RelayError(404, "Route unavailable.")

        if parts[:2] == ["api", "ambulance"]:
            if not role.startswith("ambulance:"):
                raise RelayError(403, "Forbidden: ambulance unit role required.")
            unit_id = role.split(":", 1)[1]
            if self.command == "GET" and parts == ["api", "ambulance", "state"]:
                return "application/json", json_bytes(self.server.ambulance_state(unit_id)), None
            if self.command == "POST" and parts == ["api", "ambulance", "action"]:
                return "application/json", json_bytes(self.server.handle_ambulance_action(unit_id, self.payload())), None
            if self.command == "PUT" and parts == ["api", "ambulance", "live-encounter"]:
                return "application/json", json_bytes(store.upsert_live_clinical(unit_id, self.payload())), None
            if self.command == "GET" and len(parts) == 6 and parts[2] == "tile" and parts[5].endswith(".png"):
                return self._serve_tile(parts)
            raise RelayError(404, "Route unavailable.")

        if parts[:2] == ["api", "operator"]:
            if role != "sender":
                raise RelayError(403, "Forbidden: operator role required.")
            if self.command == "GET" and parts == ["api", "operator", "state"]:
                return "application/json", json_bytes(self.server.operator_state()), None
            if self.command == "GET" and parts == ["api", "operator", "incidents.csv"]:
                return "text/csv; charset=utf-8", self.server.export_incidents_csv(), "secverse-cad-incidents.csv"
            if self.command == "GET" and parts == ["api", "operator", "incidents.json"]:
                with self.server.dispatch_lock:
                    rows = self.server.dispatch.export_incidents()
                    sla = self.server.dispatch.response_sla_metrics()
                return "application/json", json_bytes({"sla": sla, "incidents": rows}), "secverse-cad-incidents.json"
            if self.command == "POST" and parts == ["api", "operator", "dispatch"]:
                return "application/json", json_bytes(self.server.handle_operator_action(self.payload())), None
            if self.command == "GET" and len(parts) == 6 and parts[2] == "tile" and parts[5].endswith(".png"):
                return self._serve_tile(parts)
            raise RelayError(404, "Route unavailable.")

        if parts[:2] == ["api", "inbox"]:
            if role not in FACILITIES:
                raise RelayError(403, "Forbidden: hospital staff role required.")
            if self.command == "GET" and parts == ["api", "inbox"]:
                return "application/json", json_bytes(self.server.hospital_inbox_payload(role)), None
            if self.command == "GET" and len(parts) == 6 and parts[2] == "tile" and parts[5].endswith(".png"):
                return self._serve_tile(parts)
            if self.command == "POST" and parts == ["api", "inbox", "capacity"]:
                return "application/json", json_bytes(self.server.handle_hospital_capacity(role, self.payload())), None
            if self.command == "POST" and parts == ["api", "inbox", "note"]:
                return "application/json", json_bytes(self.server.handle_hospital_note(role, self.payload())), None
            if self.command == "POST" and parts == ["api", "inbox", "activation"]:
                return "application/json", json_bytes(self.server.handle_hospital_activation(role, self.payload())), None

        if len(parts) not in {3, 4} or parts[0] != "api" or not re.fullmatch(r"[a-f0-9-]{36}", parts[2]):
            raise RelayError(404, "Route unavailable.")
        try:
            encounter = str(UUID(parts[2]))
        except ValueError:
            raise RelayError(404, "Route unavailable.") from None
        namespace, action = parts[1], parts[3] if len(parts) == 4 else None
        if namespace == "charts":
            if role not in FACILITIES:
                raise RelayError(403, "Forbidden: hospital staff role required.")
            if action is None and self.command == "GET":
                return "application/fhir+json", store.chart(role, encounter), "imported-handover.fhir.json"
            if action == "detail" and self.command == "GET":
                return "application/json", json_bytes(store.chart_detail(role, encounter)), None
        if namespace == "transfers":
            if role != "sender":
                raise RelayError(403, "Forbidden: operator role required.")
            if self.command == "PUT" and action is None:
                return "application/json", json_bytes(store.assign(encounter, self.payload())), None
            if self.command == "GET" and action is None:
                return "application/json", json_bytes(store.status(encounter)), None
            if self.command == "POST" and action == "approve":
                return "application/json", json_bytes(store.operate(encounter, None, action, self.payload())), None
        if namespace == "inbox" and self.command == "POST":
            if role not in FACILITIES:
                raise RelayError(403, "Forbidden: hospital staff role required.")
            if action in {"request", "accept", "import", "pdf", "fhir", "supplement"}:
                result = store.operate(encounter, role, action, self.payload())
                return result if isinstance(result, tuple) else ("application/json", json_bytes(result), None)
        raise RelayError(404, "Route unavailable.")

    def do_OPTIONS(self):
        if self.headers.get("Host", "").lower() not in self.server.hosts:
            self.respond(400, "application/json", json_bytes({"error": "Unknown relay host."}))
            return
        self.respond(204, "text/plain; charset=utf-8", b"")

    def handle_request(self):
        t0 = monotonic()
        try:
            kind, body, filename = self.dispatch()
            status = 200
        except RelayError as error:
            status, kind, body, filename = error.status, "application/json", json_bytes({"error": str(error)}), None
        except (sqlite3.Error, InvalidTag, OSError):
            status, kind, body, filename = 503, "application/json", json_bytes({"error": "Relay unavailable."}), None
        client_ip = str(self.client_address[0] if self.client_address else "unknown")
        ms = round((monotonic() - t0) * 1000.0, 1)
        clean_path = urlsplit(self.path, allow_fragments=False).path[:120]
        self.server.audit_log.info("%s %s status=%d ip=%s ms=%.1f", self.command, clean_path, status, client_ip, ms)
        try:
            self.respond(status, kind, body, filename)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return

    do_GET = do_POST = do_PUT = handle_request


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve the 3-role SecVerse Edge EMS cloud relay (Operator, Ambulance MDT, Hospital).")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--bind", default="127.0.0.1", help="Bind address (e.g. 0.0.0.0 for LAN/cloud deployments)")
    parser.add_argument("--public-host", default=os.environ.get("SECVERSE_RELAY_HOST"),
                        help="Comma-separated allowed Host headers for cloud/LAN access")
    parser.add_argument("--allowed-origins", default=os.environ.get("SECVERSE_ALLOWED_ORIGINS"),
                        help="Comma-separated explicit CORS Origin URLs")
    parser.add_argument("--database", type=Path, default=Path("data/handover-relay/relay.sqlite3"))
    parser.add_argument("--desktop-data", type=Path, default=None)
    parser.add_argument("--config", type=Path, default=(Path(os.environ["SECVERSE_FLEET_CONFIG"]) if os.environ.get("SECVERSE_FLEET_CONFIG") else None),
                        help="Optional fleet/hospital JSON configuration file")
    parser.add_argument("--live-network", action="store_true", help="Enable live OSRM driving routes and OSM map tiles")
    parser.add_argument("--prefetch-tiles", action="store_true", help="Pre-cache local sector map tiles on startup when live-network is enabled")
    parser.add_argument("--production", action="store_true", default=os.environ.get("SECVERSE_PRODUCTION") == "1",
                        help="Start clean production CAD (no synthetic sample calls or auto-simulation)")
    parser.add_argument("--tls-cert", type=Path, default=None)
    parser.add_argument("--tls-key", type=Path, default=None)
    args = parser.parse_args()
    if bool(args.tls_cert) != bool(args.tls_key):
        parser.error("Provide both --tls-cert and --tls-key to enable TLS.")
    try:
        key = bytes.fromhex(os.environ["SECVERSE_RELAY_DATA_KEY"])
        sender = os.environ["SECVERSE_RELAY_TOKEN"]
        hospitals = {"demo-fhir": os.environ["SECVERSE_FHIR_HOSPITAL_TOKEN"],
                     "demo-pdf": os.environ["SECVERSE_PDF_HOSPITAL_TOKEN"]}
        if len(key) != 32:
            raise ValueError
    except (KeyError, ValueError):
        parser.error("Configure the relay's 32-byte hexadecimal data key and three distinct role tokens.")
    amb_tokens = None
    if raw_amb := os.environ.get("SECVERSE_AMBULANCE_TOKENS"):
        amb_tokens = json.loads(raw_amb)
    carrier_token = os.environ.get("SECVERSE_CARRIER_TOKEN") or None
    fleet_config = None
    if args.config:
        fleet_config = json.loads(args.config.read_text(encoding="utf-8"))
    args.database.parent.mkdir(parents=True, exist_ok=True)
    try:
        with RelayServer(args.port, RelayStore(args.database, key), sender, hospitals,
                         args.public_host, desktop_data=args.desktop_data, live_network=args.live_network,
                         tls_cert=args.tls_cert, tls_key=args.tls_key, bind_host=args.bind,
                         ambulance_tokens=amb_tokens, production=args.production, fleet_config=fleet_config,
                         carrier_token=carrier_token, allowed_origins=args.allowed_origins) as server:
            if args.live_network and args.prefetch_tiles:
                server.tile_cache.prefetch_sector(server.dispatch.center_lat, server.dispatch.center_lon)
            scheme = "https" if server.tls_enabled else "http"
            print(f"SecVerse Cloud Relay listening on {scheme}://{args.bind}:{server.server_port}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
