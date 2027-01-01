from __future__ import annotations

import base64
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

import requests

from app.handover_protocol import DOCUMENT_STATES, FACILITIES, IDENTIFIER_SYSTEM, MAX_PACKET_BYTES
from app.reporting import fhir_lite, report_status, summary_pdf, supplement_pdf
from app.storage import Store, dpapi, json_bytes, utc_now

EXPORT_ACTIONS = {"export_requested", "report_exported", "entry_read_back"}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
LOCAL_RELAY_CREDENTIALS = "SECVERSE_LOCAL_RELAY_CREDENTIALS"


class HandoverReviewRequired(ValueError):
    pass


def transfer_configuration() -> tuple[str, str] | None:
    url = os.environ.get("SECVERSE_RELAY_URL", "").rstrip("/")
    token = os.environ.get("SECVERSE_RELAY_TOKEN", "")
    try:
        parsed = urlsplit(url)
        parsed.port
    except ValueError:
        return None
    local = parsed.scheme == "http" and parsed.hostname in LOOPBACK_HOSTS
    allow_lan_http = parsed.scheme == "http" and os.environ.get("SECVERSE_CLOUD_ALLOW_HTTP") == "1"
    if (not token or not parsed.hostname or not (local or allow_lan_http or parsed.scheme == "https")
            or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment):
        return None
    return url, token


def local_hospital_tokens(configuration: tuple[str, str]) -> dict[str, str]:
    url, sender = configuration
    path = os.environ.get(LOCAL_RELAY_CREDENTIALS)
    if not path or urlsplit(url).hostname not in LOOPBACK_HOSTS:
        return {}
    try:
        auth = json.loads(dpapi(Path(path).read_bytes(), decrypt=True))
        hospitals = auth["hospitals"]
        if auth["sender"] == sender:
            return {facility: hospitals[facility] for facility in FACILITIES if isinstance(hospitals.get(facility), str)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return {}


def local_ambulance_tokens(configuration: tuple[str, str]) -> dict[str, str]:
    url, sender = configuration
    path = os.environ.get(LOCAL_RELAY_CREDENTIALS)
    if not path or urlsplit(url).hostname not in LOOPBACK_HOSTS:
        return {}
    try:
        auth = json.loads(dpapi(Path(path).read_bytes(), decrypt=True))
        ambulances = auth.get("ambulances") or {}
        if auth.get("sender") == sender and isinstance(ambulances, dict):
            return {str(unit): str(tok) for unit, tok in ambulances.items() if isinstance(tok, str)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return {}


def reviewed_snapshot(store: Store, encounter_id: str) -> tuple[dict, dict]:
    record = store.get(encounter_id)
    if not record["patient"].get("synthetic") or report_status(record) != "REVIEWED":
        raise HandoverReviewRequired("Close and review the synthetic encounter before sending its handover.")
    audit = store.audit(encounter_id, expected_revision=record["revision"])
    clinical = next(event for event in reversed(audit) if event["action"] not in EXPORT_ACTIONS)
    return record, clinical


def document_bundle(record: dict, document_id: str, date: str) -> dict:
    """Build the synthetic relay's FHIR R4 document envelope."""
    entries = fhir_lite(record, document_id, date)["entry"]
    resources = [item["resource"] for item in entries]
    # The desktop FHIR-lite export uses the same ID for Patient and Encounter.
    # Give each resource its own stable fullUrl in the document bundle.
    keys = [f"{item['resourceType']}/{item['id']}" for item in resources]
    references = {key: f"urn:uuid:{uuid5(NAMESPACE_URL, IDENTIFIER_SYSTEM + ':' + key)}" for key in keys}
    for resource in resources:
        if resource['resourceType'] == 'Encounter':
            resource['class'] = {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "EMER"}
        for key in ("subject", "encounter", "context"):
            if key in resource:
                resource[key]["reference"] = references[resource[key]["reference"]]
    patient = references[f"Patient/{record['id']}"]
    encounter = references[f"Encounter/{record['id']}"]
    author_id = str(uuid5(NAMESPACE_URL, IDENTIFIER_SYSTEM + ":demo-ems"))
    author_url = f"urn:uuid:{author_id}"
    sections = []
    for kind, title in (("MedicationAdministration", "Medications administered"),
                        ("Procedure", "Procedures performed"), ("Observation", "Observations")):
        section_entries = [
            {"reference": references[f"{kind}/{item['id']}"]}
            for item in resources if item["resourceType"] == kind
        ]
        if section_entries:
            sections.append({"title": title, "entry": section_entries})
    composition = {
        "resourceType": "Composition", "id": document_id, "status": "final",
        "type": {"text": "Synthetic prehospital handover"},
        "subject": {"reference": patient}, "encounter": {"reference": encounter},
        "date": date, "author": [{"reference": author_url}], "title": "Prehospital handover",
    }
    if sections:
        composition["section"] = sections
    return {
        "resourceType": "Bundle", "id": document_id, "type": "document", "timestamp": date,
        "identifier": {"system": IDENTIFIER_SYSTEM, "value": document_id},
        "meta": {"tag": [{"system": IDENTIFIER_SYSTEM, "code": "synthetic"}]},
        "entry": [
            {"fullUrl": f"urn:uuid:{document_id}", "resource": composition},
            {"fullUrl": author_url, "resource": {"resourceType": "Organization", "id": author_id,
                                                "name": "SecVerse demo EMS"}},
            *[{"fullUrl": references[f"{item['resourceType']}/{item['id']}"], "resource": item}
              for item in resources],
        ],
    }


def package_handover(record: dict, clinical: dict, data: Path) -> dict:
    document_id = str(uuid5(UUID(record["id"]), f"handover:{clinical['revision']}"))
    date = clinical["at"]
    with TemporaryDirectory(prefix="relay-preview-", dir=data) as folder:
        path = Path(folder) / "handover.pdf"
        overflow = summary_pdf(path, record, "REVIEWED", document_id, date)
        files = {"handover.pdf": base64.b64encode(path.read_bytes()).decode("ascii")}
        if overflow:
            supplement = Path(folder) / "supplement.pdf"
            supplement_pdf(supplement, record)
            files["supplement.pdf"] = base64.b64encode(supplement.read_bytes()).decode("ascii")
    result = {"clinical_revision": clinical["revision"], "bundle": document_bundle(record, document_id, date),
              "files": files, "synthetic": True}
    if len(json_bytes(result)) > MAX_PACKET_BYTES - 4096:
        raise ValueError("This handover exceeds the demo relay's upload size.")
    return result


class Outbox:
    """Persist approved transfer snapshots under the current Windows account."""

    def __init__(self, data: Path):
        self.data = data
        data.mkdir(parents=True, exist_ok=True)
        self.path = data / "handover-outbox.sqlite3"
        with self.write() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS outbox (
                encounter TEXT PRIMARY KEY, version INTEGER NOT NULL, clinical_revision INTEGER NOT NULL,
                facility TEXT NOT NULL, state TEXT NOT NULL, package BLOB NOT NULL, message TEXT NOT NULL
            )""")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=4)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def write(self):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def queue(self, encounter: str, facility: str) -> None:
        if facility not in FACILITIES:
            raise ValueError("Choose a demo hospital.")
        record, clinical = reviewed_snapshot(Store(self.data), encounter)
        with closing(self.connect()) as db:
            old = db.execute("SELECT * FROM outbox WHERE encounter=?", (encounter,)).fetchone()
        if old:
            if old["facility"] != facility:
                raise ValueError("This encounter already has a receiving hospital.")
            if old["clinical_revision"] == clinical["revision"]:
                return
        package = dpapi(json_bytes(package_handover(record, clinical, self.data)))
        _, verified = reviewed_snapshot(Store(self.data), encounter)
        if verified["revision"] != clinical["revision"]:
            raise ValueError("The encounter changed while queuing. Review it and try again.")
        with self.write() as db:
            current = db.execute("SELECT version FROM outbox WHERE encounter=?", (encounter,)).fetchone()
            expected = old["version"] if old else None
            if (current["version"] if current else None) != expected:
                raise ValueError("The transfer changed while queuing. Try again.")
            db.execute(
                """INSERT INTO outbox VALUES (?, ?, ?, ?, 'queued', ?, '')
                   ON CONFLICT(encounter) DO UPDATE SET version=excluded.version,
                   clinical_revision=excluded.clinical_revision,
                   state='queued', package=excluded.package, message=''""",
                (encounter, (expected or 0) + 1, clinical["revision"], facility, package),
            )

    def rows(self) -> list[dict]:
        with closing(self.connect()) as db:
            return [dict(row) for row in db.execute(
                "SELECT encounter, version, facility, state, message FROM outbox ORDER BY rowid DESC")]

    def update(self, encounter: str, version: int, state: str, message: str = "") -> None:
        with self.write() as db:
            db.execute("UPDATE outbox SET state=?, message=? WHERE encounter=? AND version=?",
                       (state, message, encounter, version))

    def restore_delivered_handover(self, row: sqlite3.Row, remote: dict) -> bool:
        revision, facility, state = remote["clinical_revision"], remote["facility"], remote["state"]
        if facility not in FACILITIES or state not in DOCUMENT_STATES:
            raise ValueError("The relay returned an invalid delivery status.")
        if facility == row["facility"] and revision < row["clinical_revision"]:
            return False
        receipt = remote.get("receipt")
        message = f"Receipt {receipt}" if receipt else ""
        if facility != row["facility"]:
            message = f"Delivery is locked to {FACILITIES[facility][0]}."
            if receipt:
                message += f" Receipt {receipt}."
        with self.write() as db:
            db.execute("""UPDATE outbox SET version=?,clinical_revision=?,facility=?,state=?,message=?,package=X''
                          WHERE encounter=? AND version=? AND facility=?""",
                       (remote["version"], revision, facility, state, message,
                        row["encounter"], row["version"], row["facility"]))
        return True

    def approve(self, client: RelayClient, encounter: str, version: int) -> None:
        with closing(self.connect()) as db:
            row = db.execute("SELECT version,clinical_revision,state FROM outbox WHERE encounter=?", (encounter,)).fetchone()
        if not row or row["version"] != version or row["state"] != "consent_requested":
            raise ValueError("Sync the current consent request before approving it.")
        try:
            _, clinical = reviewed_snapshot(Store(self.data), encounter)
            if clinical["revision"] != row["clinical_revision"]:
                raise HandoverReviewRequired("Review and queue the current handover before approving consent.")
        except (HandoverReviewRequired, KeyError):
            self.update(encounter, version, "needs_review", "Queue the updated handover before approving consent.")
            return
        path = f"/api/transfers/{encounter}/approve"
        client.call("POST", path, {"version": version})

    def sync(self, client: RelayClient) -> None:
        with closing(self.connect()) as db:
            entries = db.execute("SELECT * FROM outbox").fetchall()
        for row in entries:
            encounter, version = row["encounter"], row["version"]
            path = f"/api/transfers/{encounter}"
            try:
                if row["state"] == "queued":
                    try:
                        _, clinical = reviewed_snapshot(Store(self.data), encounter)
                    except (HandoverReviewRequired, KeyError):
                        self.update(encounter, version, "needs_review", "Review the encounter and queue it again.")
                        continue
                    if clinical["revision"] != row["clinical_revision"]:
                        self.update(encounter, version, "needs_review", "Queue the updated handover before sharing.")
                        continue
                    packet = json.loads(dpapi(row["package"], decrypt=True))
                    try:
                        remote = client.call("PUT", path, {**packet, "version": version, "facility": row["facility"]})
                    except RelayRejected as error:
                        if error.status != 409 or not self.restore_delivered_handover(row, client.call("GET", path)):
                            raise
                        continue
                elif row["state"] not in {"accepted", "needs_review"}:
                    remote = client.call("GET", path)
                else:
                    continue
                if remote["version"] != version or remote["facility"] != row["facility"]:
                    raise ValueError("The relay has a different handover version or receiving hospital.")
                if remote["state"] not in DOCUMENT_STATES:
                    raise ValueError("The relay returned an unknown transfer status.")
                receipt = remote.get("receipt")
                self.update(encounter, version, remote["state"], f"Receipt {receipt}" if receipt else "")
            except RelayUnavailable as error:
                self.update(encounter, version, row["state"], str(error))
                break
            except (requests.RequestException, ValueError, OSError, KeyError, RuntimeError) as error:
                self.update(encounter, version, row["state"], str(error))


class RelayUnavailable(ValueError):
    pass


class RelayRejected(ValueError):
    def __init__(self, status: int):
        super().__init__(f"The relay rejected the request (HTTP {status}).")
        self.status = status


class RelayClient:
    def __init__(self, url: str, token: str):
        self.url = url
        self.token = token

    def call(self, method: str, path: str, payload: dict | None = None) -> dict:
        try:
            with requests.Session() as session:
                session.trust_env = False
                response = session.request(method, self.url + path, json=payload, timeout=(2, 4),
                                           allow_redirects=False, headers={"Authorization": f"Bearer {self.token}"})
        except requests.RequestException:
            raise RelayUnavailable("Relay unavailable. Queued handovers will retry.") from None
        if response.status_code >= 300:
            raise RelayRejected(response.status_code)
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("The relay returned an invalid response.")
        return data


def auto_deliver_handover(
    outbox: Outbox,
    client: RelayClient,
    encounter: str,
    facility: str,
    hospital_tokens: dict[str, str] | None = None,
) -> dict | None:
    """Queue, sync, and automatically complete simulated hospital consent & import when authorized."""
    outbox.queue(encounter, facility)
    outbox.sync(client)
    tokens = hospital_tokens or {}
    row = next((item for item in outbox.rows() if item["encounter"] == encounter), None)
    if not row:
        return None
    target_facility = row["facility"]
    token = tokens.get(target_facility)
    if not token:
        return row
    hospital = RelayClient(client.url, token)
    mode = FACILITIES[target_facility][1]
    version = row["version"]
    state = row["state"]
    if mode == "fhir":
        if state == "awaiting_request":
            hospital.call("POST", f"/api/inbox/{encounter}/request", {"version": version})
            outbox.sync(client)
            row = next((item for item in outbox.rows() if item["encounter"] == encounter), row)
            state = row["state"]
        if state == "consent_requested":
            outbox.approve(client, encounter, version)
            outbox.sync(client)
            row = next((item for item in outbox.rows() if item["encounter"] == encounter), row)
            state = row["state"]
        if state == "available":
            hospital.call("POST", f"/api/inbox/{encounter}/fhir", {"version": version})
            state = "retrieved"
        if state == "retrieved":
            hospital.call("POST", f"/api/inbox/{encounter}/import", {"version": version})
            outbox.sync(client)
    else:
        if state == "available":
            with requests.Session() as session:
                session.trust_env = False
                pdf_resp = session.post(
                    f"{client.url}/api/inbox/{encounter}/pdf",
                    json={"version": version},
                    timeout=(2, 4),
                    allow_redirects=False,
                    headers={"Authorization": f"Bearer {token}"},
                )
            if pdf_resp.status_code >= 300 or not pdf_resp.content.startswith(b"%PDF-"):
                raise RelayRejected(pdf_resp.status_code)
            state = "retrieved"
        if state == "retrieved":
            hospital.call(
                "POST",
                f"/api/inbox/{encounter}/accept",
                {"version": version, "receipt": f"HMIS-PDF-{encounter[:8].upper()}"},
            )
            outbox.sync(client)
    return next((item for item in outbox.rows() if item["encounter"] == encounter), row)
