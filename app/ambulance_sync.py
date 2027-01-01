from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

import requests

from app.encounters import describe, parse_intent
from app.storage import dpapi, utc_now

_CHATTER_TOKENS = frozenset({
    "confirm", "confirm all", "confirm pending entries", "confirm the entry",
    "skip", "skip that", "yes", "yeah", "okay", "ok", "inform", "and follow", "and from",
})


def _is_voice_chatter(event: dict) -> bool:
    if event.get("kind") != "observation" or (event.get("fields") or {}):
        return False
    raw = str(event.get("text") or "").strip().casefold().rstrip(".!?")
    return not raw or raw in _CHATTER_TOKENS or bool(parse_intent(raw))


def build_live_clinical_payload(record: dict | None, unit_id: str, call_id: str | None = None) -> dict | None:
    """Summarize active or closed clinical extractions for real-time operator & pre-arrival sync."""
    if not record or not isinstance(record, dict) or not record.get("id"):
        return None
    events = [
        e for e in record.get("events", ())
        if e.get("verification") not in {"deleted", "superseded", "rejected"}
        and not _is_voice_chatter(e)
    ]
    meds: list[dict] = []
    procs: list[dict] = []
    vitals_map: dict[str, dict] = {}
    findings: list[dict] = []
    allergies: list[dict] = []
    incident = ""
    timeline: list[dict] = []
    confirmed_count = 0
    pending_count = 0

    for ev in events:
        verif = str(ev.get("verification") or "pending")
        if verif == "confirmed":
            confirmed_count += 1
        elif verif in {"pending", "deferred"}:
            pending_count += 1

        kind = str(ev.get("kind") or "observation")
        fields = ev.get("fields") or {}
        cat = str(fields.get("category") or "")
        clock = ev.get("clinical_time") or ev.get("created_at") or ""

        if cat == "incident":
            incident = str(ev.get("text") or "").strip()
        elif cat == "allergies":
            allergies.append({
                "text": str(ev.get("text") or ""),
                "allergen": fields.get("allergen"),
                "reaction_type": fields.get("reaction_type"),
                "assertion": ev.get("assertion", "reported"),
                "verification": verif,
            })
        elif kind == "medication":
            meds.append({
                "label": ev.get("label", ""),
                "dose": fields.get("dose", ""),
                "dose_unit": fields.get("dose_unit", ""),
                "route": ev.get("normalized_route") or fields.get("route", ""),
                "assertion": ev.get("assertion", "completed"),
                "verification": verif,
                "unresolved": list(ev.get("unresolved") or []),
                "time": clock,
            })
        elif kind == "procedure":
            procs.append({
                "label": ev.get("label", ""),
                "site": fields.get("site", ""),
                "laterality": fields.get("laterality", ""),
                "assertion": ev.get("assertion", "completed"),
                "verification": verif,
                "unresolved": list(ev.get("unresolved") or []),
                "time": clock,
            })
        elif kind in {"vital", "device"}:
            if fields.get("value") is not None:
                lbl = str(ev.get("label") or kind)
                vitals_map[lbl.casefold()] = {
                    "label": lbl,
                    "value": str(fields.get("value")),
                    "unit": str(fields.get("unit") or ""),
                    "source": "device" if kind == "device" else "narration",
                    "verification": verif,
                    "time": clock,
                }
        elif kind == "finding":
            findings.append({
                "label": ev.get("label", ""),
                "severity": fields.get("severity", ""),
                "site": fields.get("site", ""),
                "laterality": fields.get("laterality", ""),
                "assertion": ev.get("assertion", "reported"),
                "verification": verif,
                "time": clock,
            })

        if kind != "device":
            timeline.append({
                "time": clock,
                "kind": kind,
                "summary": describe(ev),
                "text": str(ev.get("text") or ""),
                "verification": verif,
                "assertion": ev.get("assertion", "reported"),
            })

    patient = record.get("patient") or {}
    return {
        "unit_id": unit_id,
        "call_id": call_id,
        "encounter_id": record["id"],
        "patient_id": patient.get("id", f"EMS-{record['id'][:8].upper()}"),
        "patient_age": patient.get("age"),
        "status": record.get("status", "active"),
        "revision": int(record.get("revision") or 1),
        "started_at": record.get("started_at"),
        "closed_at": record.get("closed_at"),
        "updated_at": utc_now(),
        "confirmed_count": confirmed_count,
        "pending_count": pending_count,
        "incident": incident,
        "allergies": allergies,
        "vitals": list(vitals_map.values()),
        "medications": meds,
        "procedures": procs,
        "findings": findings,
        "timeline": timeline[-15:],
    }


class OfflineSyncOutbox:
    """Offline-first encrypted SQLite cache & retry queue for ambulance live sync and dispatch."""

    def __init__(self, data: Path):
        self.data = data
        data.mkdir(parents=True, exist_ok=True)
        self.path = data / "ambulance-sync.sqlite3"
        self._session_logged: set[tuple[str, str]] = set()
        with self._tx() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS clinical_queue (
                unit_id TEXT NOT NULL,
                encounter_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                digest TEXT NOT NULL,
                payload BLOB NOT NULL,
                synced INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (unit_id, encounter_id)
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS action_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                unit_id TEXT NOT NULL,
                action TEXT NOT NULL,
                payload BLOB NOT NULL,
                created_at TEXT NOT NULL,
                synced INTEGER NOT NULL DEFAULT 0
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS dispatch_cache (
                unit_id TEXT PRIMARY KEY,
                last_call_id TEXT,
                payload BLOB NOT NULL,
                cached_at TEXT NOT NULL
            )""")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=4)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def _tx(self, write: bool = True):
        with closing(self._connect()) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def queue_clinical_snapshot(self, unit_id: str, record: dict | None, call_id: str | None = None) -> bool:
        payload = build_live_clinical_payload(record, unit_id, call_id)
        if not payload:
            return False
        stable = {k: v for k, v in payload.items() if k != "updated_at"}
        raw = json.dumps(stable, sort_keys=True, ensure_ascii=False).encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        with self._tx() as db:
            old = db.execute(
                "SELECT digest FROM clinical_queue WHERE unit_id=? AND encounter_id=?",
                (unit_id, payload["encounter_id"]),
            ).fetchone()
            if old and old["digest"] == digest:
                return False
            blob = dpapi(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            db.execute(
                """INSERT INTO clinical_queue (unit_id, encounter_id, revision, digest, payload, synced, updated_at)
                   VALUES (?, ?, ?, ?, ?, 0, ?)
                   ON CONFLICT(unit_id, encounter_id) DO UPDATE SET
                   revision=excluded.revision, digest=excluded.digest, payload=excluded.payload,
                   synced=0, updated_at=excluded.updated_at""",
                (unit_id, payload["encounter_id"], payload["revision"], digest, blob, utc_now()),
            )
            return True

    def queue_dispatch_action(self, unit_id: str, action: str, data: dict | None = None) -> None:
        body = {"action": action, **(data or {})}
        blob = dpapi(json.dumps(body, ensure_ascii=False).encode("utf-8"))
        with self._tx() as db:
            db.execute(
                "INSERT INTO action_queue (unit_id, action, payload, created_at, synced) VALUES (?, ?, ?, ?, 0)",
                (unit_id, action, blob, utc_now()),
            )
            row = db.execute("SELECT payload FROM dispatch_cache WHERE unit_id=?", (unit_id,)).fetchone()
            if row:
                cached = json.loads(dpapi(row["payload"], decrypt=True))
                unit = cached.get("unit") or {}
                if action == "arrived_scene":
                    unit["status"] = "On Scene"
                    if cached.get("navigation"):
                        cached["navigation"]["leg"] = "On Scene"
                elif action == "begin_transport":
                    unit["status"] = "Transporting"
                    if cached.get("navigation"):
                        cached["navigation"]["leg"] = "To Hospital"
                elif action == "arrived_hospital":
                    unit["status"] = "Available"
                    unit["assigned_call_id"] = None
                    cached["active_call"] = None
                    if cached.get("navigation"):
                        cached["navigation"]["leg"] = "Standby"
                cached["unit"] = unit
                db.execute(
                    "UPDATE dispatch_cache SET payload=?, cached_at=? WHERE unit_id=?",
                    (dpapi(json.dumps(cached, ensure_ascii=False).encode("utf-8")), utc_now(), unit_id),
                )

    def load_cached_dispatch(self, unit_id: str) -> tuple[str | None, dict | None]:
        with self._tx(write=False) as db:
            row = db.execute("SELECT last_call_id, payload FROM dispatch_cache WHERE unit_id=?", (unit_id,)).fetchone()
            if not row:
                return None, None
            return row["last_call_id"], json.loads(dpapi(row["payload"], decrypt=True))

    def pending_counts(self, unit_id: str) -> tuple[int, int]:
        with self._tx(write=False) as db:
            c = db.execute("SELECT COUNT(*) FROM clinical_queue WHERE unit_id=? AND synced=0", (unit_id,)).fetchone()[0]
            a = db.execute("SELECT COUNT(*) FROM action_queue WHERE unit_id=? AND synced=0", (unit_id,)).fetchone()[0]
            return int(c), int(a)

    def sync(self, url: str | None, token: str | None, unit_id: str, *, offline_override: bool = False) -> dict:
        prev_call_id, cached = self.load_cached_dispatch(unit_id)
        pending_c, pending_a = self.pending_counts(unit_id)
        if offline_override or not url or not token:
            return {
                "online": False,
                "state": cached,
                "new_call": None,
                "pending_clinical": pending_c,
                "pending_actions": pending_a,
                "error": "Offline mode active" if offline_override else "Relay not configured",
            }
        headers = {"Authorization": f"Bearer {token}"}
        try:
            with requests.Session() as session:
                session.trust_env = False
                session_key = (url.rstrip("/"), unit_id)
                if session_key not in self._session_logged:
                    sess_resp = session.get(
                        url.rstrip("/") + "/api/session?portal=ambulance&client=windows-app",
                        headers=headers, timeout=(2, 4), allow_redirects=False,
                    )
                    if sess_resp.status_code == 200:
                        self._session_logged.add(session_key)
                # 1) Push queued offline crew actions sequentially
                with self._tx(write=False) as db:
                    actions = db.execute(
                        "SELECT id, payload FROM action_queue WHERE unit_id=? AND synced=0 ORDER BY id ASC",
                        (unit_id,),
                    ).fetchall()
                for row in actions:
                    body = json.loads(dpapi(row["payload"], decrypt=True))
                    resp = session.post(url.rstrip("/") + "/api/ambulance/action", json=body, headers=headers,
                                        timeout=(2, 4), allow_redirects=False)
                    if resp.status_code >= 500:
                        resp.raise_for_status()
                    with self._tx() as db:
                        db.execute("UPDATE action_queue SET synced=1 WHERE id=?", (row["id"],))

                # 2) Push queued live clinical snapshots
                with self._tx(write=False) as db:
                    snapshots = db.execute(
                        "SELECT encounter_id, revision, payload FROM clinical_queue WHERE unit_id=? AND synced=0",
                        (unit_id,),
                    ).fetchall()
                for row in snapshots:
                    payload = json.loads(dpapi(row["payload"], decrypt=True))
                    resp = session.put(url.rstrip("/") + "/api/ambulance/live-encounter", json=payload, headers=headers,
                                       timeout=(2, 4), allow_redirects=False)
                    if resp.status_code >= 300:
                        resp.raise_for_status()
                    with self._tx() as db:
                        db.execute(
                            "UPDATE clinical_queue SET synced=1 WHERE unit_id=? AND encounter_id=? AND revision<=?",
                            (unit_id, row["encounter_id"], row["revision"]),
                        )

                # 3) Fetch authoritative ambulance assignment & navigation state
                resp = session.get(url.rstrip("/") + "/api/ambulance/state", headers=headers,
                                   timeout=(2, 4), allow_redirects=False)
                if resp.status_code >= 300:
                    resp.raise_for_status()
                state = resp.json()
        except (requests.RequestException, ValueError, OSError) as error:
            pc, pa = self.pending_counts(unit_id)
            return {
                "online": False,
                "state": cached,
                "new_call": None,
                "pending_clinical": pc,
                "pending_actions": pa,
                "error": str(error),
            }

        active_call = state.get("active_call")
        call_id = active_call.get("call_id") if active_call else None
        is_new_assignment = bool(call_id and call_id != prev_call_id)
        with self._tx() as db:
            blob = dpapi(json.dumps(state, ensure_ascii=False).encode("utf-8"))
            db.execute(
                """INSERT INTO dispatch_cache (unit_id, last_call_id, payload, cached_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(unit_id) DO UPDATE SET
                   last_call_id=excluded.last_call_id, payload=excluded.payload, cached_at=excluded.cached_at""",
                (unit_id, call_id, blob, utc_now()),
            )
        pc, pa = self.pending_counts(unit_id)
        return {
            "online": True,
            "state": state,
            "new_call": active_call if is_new_assignment else None,
            "pending_clinical": pc,
            "pending_actions": pa,
            "error": "",
        }
