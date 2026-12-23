# SecVerse Edge — Ambulance-to-Hospital Handover Relay Architecture & Demo Guide

## 1. Plain-Language Overview

In emergency care, paramedics verbally document what happened at the scene and during transport while a hospital team prepares to receive the patient. In India, receiving hospitals do not run one uniform software platform—some use government platforms like **NIC eHospital** or **C-DAC eSushrut**, some use private vendor or in-house Hospital Information Systems (HIS/HMIS), and some facilities have limited or no FHIR integration.

**SecVerse Edge** solves this without forcing every hospital to change its database:
1. The ambulance responder dictates, verifies, corrects, and closes the patient encounter **offline** on the workstation.
2. When ready to hand over, the responder opens **Hospital exchange**, picks the receiving hospital, and queues the approved handover into an **encrypted local outbox** (Windows DPAPI + AES-256-GCM).
3. The **Handover Relay** delivers the approved package to *only* that selected hospital, tracks simulated responder/patient consent, and returns a verifiable **receipt** (the receiving hospital's local chart reference or PDF filing reference) back to the ambulance.

---

## 2. India Interoperability Context & ABDM Alignment

- **Diverse HIS / HMIS Landscape:** Indian facilities span **NIC eHospital**, **C-DAC eSushrut**, commercial/custom HIS platforms, and facilities at varying stages under National Medical Commission (NMC) integration guidance (ABDM-enabled software, software needing integration, and facilities without software).
- **ABDM Standards:**
  - **HL7 FHIR R4 profiles** define the standard clinical fields and relationships for exchange.
  - **ABHA (Ayushman Bharat Health Account)** links a patient's records across participating providers.
  - **HIE-CM (Health Information Exchange and Consent Manager)** coordinates consent-based sharing while each provider retains its clinical record in its own system.
- **National Adoption Scale vs. Ambulance Handover Readiness:** As of **30 November 2026**, the Ministry of Health and Family Welfare reported **6.25 lakh registered health facilities** and **over 131 crore health records linked with ABHA**. While these adoption figures show rapid ecosystem reach, an individual receiving hospital's **ambulance handover readiness** must still be assessed separately by verifying whether its software can:
  1. Match the incoming patient,
  2. Import the required clinical fields into its chart, and
  3. Return an import or filing acknowledgment.

---

## 3. Architecture Diagram: Ambulance → Relay → Selected Hospital

```text
+------------------------------------------+       +------------------------------------+       +------------------------------------------+
|         AMBULANCE WORKSTATION            |       |      HANDOVER RELAY (LOCAL /       |       |        SELECTED RECEIVING HOSPITAL       |
|                                          |       |      STANDALONE HTTPS SERVICE)     |       |                                          |
|  1. Voice Capture, Whisper, NER, Review  |       |                                    |       |  Option A: FHIR R4-Ready HIS             |
|  2. Local SQLite (AES-256-GCM + DPAPI)   |       |  Stores ONLY approved package:     |       |  (e.g., eHospital / eSushrut)            |
|     [Stays local: raw audio, raw         |       |   - fhir-document.json (Bundle)    |------>|   - Requests handover -> Consent -> Pull |
|      transcripts, encounter.json, audit] |       |   - handover.pdf (+ supplement)    |       |   - Imports Composition + resources      |
|                                          |       |   - delivery metadata & SHA-256    |       |   - Returns chart ref (e.g. EHOSP-...)   |
|  3. Encrypted Local Outbox (DPAPI+GCM)   |------>|                                    |       +------------------------------------------+
|     - Queues offline, auto-retries       |       |  State Machine:                    |       +------------------------------------------+
|     - Corrections send as Version v2, v3 |<------|   1. uploaded_to_relay             |       |  Option B: PDF-Only / Legacy HMIS        |
|     - Displays Relay & Hospital Receipts |       |   2. retrieved_by_hospital         |------>|   - Requests handover -> Consent -> Pull |
+------------------------------------------+       |   3. acknowledged (chart/PDF ref)  |<------|   - Downloads handover.pdf & attaches    |
                                                   +------------------------------------+       |   - Enters manual ack (e.g. HMIS-PDF)    |
                                                                                                +------------------------------------------+
```

### Delivery States Explained
1. **Uploaded to relay:** The ambulance outbox uploaded the approved, integrity-hashed package; the relay generated a `relay_receipt_id`.
2. **Retrieved by hospital:** After the hospital requested access and simulated consent was approved, the selected hospital downloaded the FHIR document or PDF.
3. **Acknowledged after import or filing:** The hospital either imported the FHIR document into its chart or manually filed the PDF and returned its local `hospital_chart_ref` to SecVerse.

---

## 4. Comparison: FHIR R4 Document vs. PDF Handover

| Dimension | FHIR R4 Document (`fhir_document`) | PDF Handover (`handover.pdf` + `supplement.pdf`) |
| --- | --- | --- |
| **Encoding & Structure** | **JSON** encoding; **HL7 FHIR R4-shaped `document` Bundle** with **`Composition`** as entry `[0]` referencing `Patient`, `Encounter`, and confirmed `Observation`, `MedicationAdministration` (dose + route), and `Procedure` resources. | Human-readable **A4 PDF** (`handover.pdf` 1-page summary + optional `supplement.pdf` detailed timeline). |
| **What It Means** | JSON is the wire encoding; **FHIR defines what each field means and how resources link**. | Fixed visual document for clinical staff to read, print, or attach. |
| **Receiving Hospital Action** | Compatible HIS parses and maps structured resources directly into its own patient chart. | Staff download the PDF, match the patient manually, attach to their local chart/register, and submit a manual acknowledgment reference. |
| **Privacy Boundary** | Both formats are built solely from the **reviewed encounter**. Raw audio, raw transcripts, `encounter.json`, and the local audit chain never leave the ambulance workstation. | Same boundary—only the approved handover documents and delivery metadata are sent to the relay. |

---

## 5. Current Prototype Scope & Standalone HTTPS Mode

- **Current Prototype:** Uses an in-process **local relay** (`app/exchange.py`), **encrypted DPAPI + AES-256-GCM outbox** (`outbox.sqlite3`), **simulated consent**, and **synthetic patient encounters**.
- **Standalone Relay Server:** `python -m app.exchange --host 127.0.0.1 --port 8443` runs the same relay protocol over HTTP (`RelayHTTPClient` / `ThreadingHTTPServer`), ready to sit behind TLS/HTTPS reverse proxy.
- **Path to Live ABDM Production:** Requires onboarded ABDM participants/HFR IDs, real HIE-CM consent workflows, formal validation against agreed ABDM NRCES FHIR R4 clinical document profiles, and integration testing with each receiving hospital's HIS.

---

## 6. Jury Demo Walkthrough (Two Encounters)

1. Open **Hospital exchange** in SecVerse Edge and click **Create 2 jury demo encounters** (or close two spoken encounters).
2. **Encounter 1 → FHIR-Ready Hospital (`Metro General Hospital · NIC eHospital`):**
   - Select Encounter 1 and `Metro General Hospital`, click **Queue & send to relay** (shows `Uploaded to relay` + `RLY-...` receipt).
   - Click **1. Hospital requests** → **2. Approve consent** → **3. Retrieve & import / file**.
   - Inspect **FHIR R4 Document (Composition)** and **Hospital Receipt & Privacy** to show the imported chart reference (`EHOSP-...`).
3. **Encounter 2 → PDF-Only Hospital (`District Government Hospital · Legacy HMIS`):**
   - Select Encounter 2 and `District Government Hospital`, click **Queue & send to relay**.
   - Click **1. Hospital requests** → **2. Approve consent**, click **Open handover PDF** to view `handover.pdf`, enter a local filing reference (e.g., `HMIS-PDF-4029`), and click **3. Retrieve & import / file**.
   - Show the verified manual acknowledgment receipt (`HMIS-PDF-4029`) in SecVerse's outbox table.
4. *(Optional)* Check **Relay offline**, queue a correction/new version, and uncheck **Relay offline** (or click **Retry pending**) to demonstrate encrypted offline outbox queuing, retry, and `v2` versioning.
