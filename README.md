<p align="center">
  <img src="assets/readme/secverse-cover.webp" alt="A mint voice waveform travels from a field microphone into a clinical handover record" width="100%">
</p>

<h1 align="center">SecVerse Edge</h1>

<p align="center"><strong>Field-to-Record · Offline voice-to-structured clinical notes</strong></p>

<p align="center">
  <img src="https://img.shields.io/badge/Windows-x64-122335?style=flat-square" alt="Windows x64">
  <img src="https://img.shields.io/badge/Python-3.11-122335?style=flat-square" alt="Python 3.11">
  <img src="https://img.shields.io/badge/Inference-offline-168675?style=flat-square" alt="Offline inference">
  <img src="https://img.shields.io/badge/Virtusa_Jatayu-Season_6-168675?style=flat-square" alt="Virtusa Jatayu Season 6">
</p>

<p align="center">
  <a href="#see-the-workflow">See the workflow</a> ·
  <a href="#run-on-windows">Run on Windows</a> ·
  <a href="docs/unified-demo.md">Demo guide</a> ·
  <a href="docs/unified-qualification.md">Qualification</a> ·
  <a href="docs/phase3-qualification.md">Windows V1.0 baseline</a>
</p>

---

SecVerse turns spoken prehospital observations into a structured, reviewable handover. The Windows app uses MedASR for local transcription and MedGemma 2 E4B to interpret what the responder wants to record, retrieve, or correct. Every entry stays linked to the original transcript, with corrections preserved in an encrypted encounter record.

> The paramedic treats the patient. SecVerse preserves the journey.

## See the workflow

<p align="center">
  <img src="assets/readme/secverse-premium.webp" alt="SecVerse Edge showing voice activity, a synthetic encounter, simulated vital signs, and pending confirmations" width="100%">
  <br>
  <sub>SecVerse Edge for Windows with a synthetic training encounter.</sub>
</p>

The **Overview** brings voice activity, current vitals and pending confirmations together. The **Clinical timeline** shows narration times, source transcripts and corrections. **Handover** previews the PDF and its supplement, with printing and structured data available from the same page. Choose light mode or reduced motion in **Settings**. [Native desktop design and verification](docs/premium-native-ui.md)

| In the field | In the record |
| --- | --- |
| Say **“Hey Jarvis”**, then describe the new encounter. | openWakeWord and Silero arm and segment MedASR input. MedGemma proposes a typed plan to the local controller. |
| Dictate an observation and confirm its readback. | Draft entries preserve source spans, negation, and stated times. Unknown details remain pending. |
| Correct a draft or retrieve an earlier measurement. | Corrected entries preserve version history. Queries use confirmed information from the current encounter. |
| Say **“Close encounter”**, then **“confirm close.”** | SecVerse produces a one-page A4 handover, structured JSON, and a FHIR-lite export. |

## Run on Windows

Use **Windows x64**, **Python 3.11**, and the separately provisioned [model assets](config/models.json). Place each full model directory in the repository’s `models/` tree, along with its configuration and tokenizer files where applicable. The manifest gives the original sources, revisions, destination paths, and primary asset hashes.

From the unified development checkout, run the setup and launcher.

```powershell
& '.\Setup SecVerse.bat'
& '.\Run SecVerse.bat'
```

Setup downloads the locked dependencies into `.venv`. Once the models are ready, say **“Hey Jarvis, start a new encounter.”** Select another microphone under **Settings** if needed.

### Replay the synthetic demonstration

This development demo feeds Piper audio through Silero, MedASR, and MedGemma. It checks the synthetic encounter and exports a handover into the selected output directory.

```powershell
.\.venv\Scripts\python.exe -m scripts.demo --block-network --output data\unified-demo
```

To try individual synthetic utterances in the desktop app, run `& '.\Run SecVerse.bat' --no-mic --synthetic-audio` and open **Voice assistant**. [Microphone and synthetic demo workflows](docs/unified-demo.md)

## Qualification

This branch is a development build for synthetic documentation. The qualification report tracks action validity, clinical extraction, end-to-end completion, and latency separately for reference text and synthetic audio. [Unified qualification](docs/unified-qualification.md) · [Historical Windows qualification](docs/phase3-qualification.md)

## Data and deployment

SecVerse is a prototype for **synthetic encounters**. It stores records under `%LOCALAPPDATA%\SecVerse` by default. Encounter and audit payloads use AES-256-GCM with a Windows DPAPI-protected key. PDF and JSON exports are plaintext on disk. Use `SECVERSE_DATA` to select the data directory and `SECVERSE_MODELS` to select a local model directory. [Architecture and data handling](docs/architecture.md)

| Task | Command |
| --- | --- |
| Run the tests | `& '.\Run Tests.bat'` |
| Check the local models and benchmark providers | `& '.\Run Diagnostics.bat' --benchmark --output data\benchmark.json` |
| Build the Windows executable | `& '.\Package SecVerse.bat'` |

The package is built in `dist\SecVerse`. Keep `SecVerse.exe` and its `_internal` folder together, then point the executable at your model assets.

```powershell
$env:SECVERSE_MODELS = (Resolve-Path models).Path
.\dist\SecVerse\SecVerse.exe
```
