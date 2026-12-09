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
  <a href="docs/demo.md">Demo guide</a> ·
  <a href="docs/phase3-qualification.md">Verification</a> ·
  <a href="docs/windows-release.md">Windows V1.0 release candidate</a>
</p>

---

SecVerse turns spoken prehospital observations into a structured, reviewable handover. The Windows app listens for a wake phrase, transcribes locally, extracts clinical details, and reads proposed entries back for confirmation. Every entry stays linked to the original transcript, with corrections preserved in an encrypted encounter record.

> The paramedic treats the patient. SecVerse preserves the journey.

## See the workflow

<p align="center">
  <img src="assets/readme/secverse-desktop.png" alt="SecVerse Edge on Windows showing a synthetic encounter with confirmed findings, a corrected medication, and clinical timestamps" width="100%">
  <br>
  <sub>Native Windows desktop after a synthetic transport scenario. The timeline shows the original entry, its confirmed correction, and the stated and relative event times.</sub>
</p>

<p align="center">
  <img src="assets/readme/secverse-workflow.png" alt="SecVerse workflow. Listen with wake-word and speech detection, extract with Whisper and four clinical models, verify by readback and correction, then export PDF, JSON, and FHIR-lite." width="100%">
</p>

| In the field | In the record |
| --- | --- |
| Say **“Hey Jarvis, start a new encounter.”** | Wake detection, speech segmentation, and transcription run on-device. Whisper uses CUDA when available and can fall back to CPU. |
| Dictate an observation and confirm the readback. | Draft entries preserve source spans, negation, and stated times. Unknown details stay unresolved. |
| Correct a draft or connect the simulated monitor. | The previous entry stays in the audit history. Simulated vitals carry a visible source label. |
| Say **“Close encounter”**, then **“confirm close.”** | SecVerse produces a one-page A4 handover, structured JSON, and a FHIR-lite export. |

## Run on Windows

Use **Windows x64**, **Python 3.11**, and the separately provisioned [model assets](config/models.json). Place each full model directory in the repository’s `models/` tree, along with its configuration and tokenizer files where applicable. The manifest gives the original sources, revisions, destination paths, and primary asset hashes.

```powershell
git clone https://github.com/dsreecharan/SecVerseVirtusa.git
Set-Location SecVerseVirtusa
& '.\Setup SecVerse.bat'
& '.\Run SecVerse.bat'
```

Setup downloads the locked dependencies into `.venv`. Once the models are ready, say **“Hey Jarvis, start a new encounter.”** Select another microphone under **Settings** if needed.

### Replay the synthetic demonstration

This command runs the 32-utterance Windows V1.0 ambulance scenario with Piper and the offline speech and clinical pipeline. It prints the verification results and saves the handover and exports under `data\competition-demo`.

```powershell
.\.venv\Scripts\python.exe -m scripts.demo_phase2 --v1 --output data\competition-demo
```

To try individual synthetic utterances in the desktop app, run `& '.\Run SecVerse.bat' --no-mic --synthetic-audio` and open **Voice intelligence**. Follow the [live demo guide](docs/demo.md) for the microphone workflow.

## What we verified

| Check | Result |
| --- | --- |
| Automated tests | **97 passed**, including scoped assertions, version-bound voice confirmation, and encrypted persistence |
| End-to-end synthetic demo | **32 utterances**, from wake detection through a draft handover with a deferred concern |
| Local model runtime | **11 primary asset hashes** checked alongside offline inference |
| Synthetic evaluation | **108 regression scenarios** compared across three phases, plus **30 independent synthetic scenarios** |

The clean regression run measured 96.8% medication F1 and 94.4% strict encounter completion. The independent cohort and noisy audio report their own results. Human speech, representative transport noise, and physical printing remain pending. [Verification and benchmark notes](docs/phase3-qualification.md)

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
