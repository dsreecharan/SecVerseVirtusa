<p align="center">
  <img src="https://raw.githubusercontent.com/dsreecharan/SecVerseVirtusa/feature/premium-native-ui/assets/readme/secverse-cover.webp" alt="A mint voice waveform travels from a field microphone into a clinical handover record" width="100%">
</p>

<h1 align="center">SecVerse Edge</h1>

<p align="center"><strong>Field-to-Record · Offline voice documentation for prehospital handover</strong></p>

<p align="center">
  <img src="https://img.shields.io/badge/Windows-x64-122335?style=flat-square" alt="Windows x64">
  <img src="https://img.shields.io/badge/Python-3.11-122335?style=flat-square" alt="Python 3.11">
  <img src="https://img.shields.io/badge/Inference-Offline-168675?style=flat-square" alt="Offline inference">
  <img src="https://img.shields.io/badge/Virtusa_Jatayu-Season_6-168675?style=flat-square" alt="Virtusa Jatayu Season 6">
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#demonstrate-secverse">Live demo</a> ·
  <a href="#how-it-works">Architecture</a> ·
  <a href="#records-and-exports">Exports</a> ·
  <a href="#qualification">Qualification</a> ·
  <a href="https://github.com/dsreecharan/SecVerseVirtusa/tree/feature/premium-native-ui">Current app branch</a>
</p>

---

## What SecVerse does

A responder can speak observations as they happen, hear what the system understood, correct it, and create a handover at the end of the encounter. SecVerse Edge is a Windows desktop prototype that demonstrates this workflow with **synthetic encounters**. Audio capture, transcription, interpretation, speech playback, and record storage run on the workstation after setup.

<p align="center">
  <img src="https://raw.githubusercontent.com/dsreecharan/SecVerseVirtusa/feature/premium-native-ui/assets/readme/secverse-premium.webp" alt="SecVerse Edge on Windows showing voice activity, a synthetic encounter, simulated vital signs, and pending confirmations" width="100%">
  <br>
  <sub>The SecVerse Edge desktop with a synthetic training encounter.</sub>
</p>

| Capability | What you can do |
| --- | --- |
| Voice sessions | Start with **Hey Jarvis** or press **Listen now**. Dictate findings, actions, or measurements in short turns. |
| Review by voice | Hear the proposed entry, confirm it, correct a detail, reject it, or leave it pending for later review. |
| Automatic timestamps | See the encounter start time and each narrated entry’s clinical time recorded from speech capture. |
| Manual editing | Select a clinical entry and edit its statement or clinical time. The record keeps its original evidence and revision history. |
| Encounter review | Retrieve confirmed findings by voice and inspect the clinical timeline, simulated vitals, and previous encounters on screen. |
| Handover | Preview and print an A4 handover. Export the record as JSON or FHIR-lite. |

[Native desktop design](https://github.com/dsreecharan/SecVerseVirtusa/blob/feature/premium-native-ui/docs/premium-native-ui.md)

## Quick start

Use an **x64 Windows** workstation with **Git**, **64-bit Python 3.11** available through the Windows Python launcher, and several gigabytes of free disk space for dependencies and model assets. A microphone and speakers or a headset are needed for a live voice demo. Internet access is needed for initial setup. The app uses local files for inference.

### 1. Clone the current app and install the runtime

Open PowerShell and run the following commands. Setup creates *.venv*, installs the pinned packages, and checks their dependencies.

```powershell
git clone --branch feature/premium-native-ui --single-branch https://github.com/dsreecharan/SecVerseVirtusa.git
Set-Location SecVerseVirtusa
py -3.11 --version
& '.\Setup SecVerse.bat'
```

### 2. Provision the local models

Model weights are downloaded from their publishers. Use an authorized Hugging Face account to accept the terms and obtain access to any gated checkpoints. Keep the file layout below, or point *SECVERSE_MODELS* to an existing model directory with that layout. The manifest lists the exact revisions, destinations, SHA-256 hashes, and asset terms. [Model manifest](https://github.com/dsreecharan/SecVerseVirtusa/blob/feature/premium-native-ui/config/models.json) · [MedASR](https://huggingface.co/google/medasr) · [MedGemma LiteRT-LM](https://huggingface.co/litert-community/medgemma-2-e4b-it-litert-lm) · [Hugging Face CLI](https://huggingface.co/docs/huggingface_hub/guides/cli)

Run these commands from the repository root to download the pinned assets.

```powershell
$hf = '.\.venv\Scripts\hf.exe'
& $hf auth login

$medAsrFiles = @(
    'model.safetensors', 'config.json', 'preprocessor_config.json',
    'processor_config.json', 'tokenizer.json', 'tokenizer_config.json',
    'spiece.model', 'added_tokens.json'
)
& $hf download google/medasr @medAsrFiles --revision ae1e4845b4b07479735d93e1e591e566435b7104 --local-dir models/asr/medasr

& $hf download litert-community/medgemma-2-e4b-it-litert-lm medgemma-2-e4b-it.litertlm --revision 077ef7b1dcf9f25bc846966d45fbe7f9264a3ddc --local-dir models/intelligence/medgemma-2-e4b

$piperVoice = 'en/en_US/lessac/medium/en_US-lessac-medium.onnx'
& $hf download rhasspy/piper-voices $piperVoice "$piperVoice.json" --revision 7e394cbe8861b97c4b4bccbae60f2ce57dcd916f --local-dir models/tts
```

Download the ONNX files for the wake phrase and speech detection from the openWakeWord release. [openWakeWord v0.5.1 assets](https://github.com/dscripka/openWakeWord/releases/tag/v0.5.1) · [Silero VAD](https://github.com/snakers4/silero-vad) · [Piper Lessac voice card](https://huggingface.co/rhasspy/piper-voices/blob/7e394cbe8861b97c4b4bccbae60f2ce57dcd916f/en/en_US/lessac/medium/MODEL_CARD)

```powershell
$wakeRelease = 'https://github.com/dscripka/openWakeWord/releases/download/v0.5.1'
New-Item -ItemType Directory -Force -Path models/wakeword, models/vad | Out-Null
foreach ($file in @('embedding_model.onnx', 'melspectrogram.onnx', 'hey_jarvis_v0.1.onnx')) {
    Invoke-WebRequest -Uri "$wakeRelease/$file" -OutFile "models/wakeword/$file"
}
Invoke-WebRequest -Uri "$wakeRelease/silero_vad.onnx" -OutFile 'models/vad/silero_vad.onnx'
```

### 3. Check readiness and launch

```powershell
& '.\Run Diagnostics.bat' --output data\diagnostics.json
& '.\Run SecVerse.bat'
```

Diagnostics checks the local model hashes and exercises the model runtimes with a Python network guard. Wait for **Offline ready** in the app. After setup, double-click **Run SecVerse.bat** for subsequent launches. The launcher uses a packaged build when one is available and can also run from the Python environment.

## Demonstrate SecVerse

Use a quiet room and synthetic details. From **Overview**, click **Listen now** or say **“Hey Jarvis”** and wait for the listening indicator. After each app reply, wait for the indicator before taking your next turn. The microphone pauses during playback to reduce echo.

| Step | Say or do this | What to show |
| --- | --- | --- |
| Open | **“Please open a fresh patient chart.”** | **Overview** shows an active encounter with its opening time. |
| Narrate | **“The patient reports severe pain in the left shoulder.”** | **Clinical timeline** shows a draft and the automatically captured clinical time. |
| Correct | **“Correction, the pain was in the right shoulder.”** | The readback changes to right shoulder. The original text remains in the entry history. |
| Confirm | **“Yes, that’s correct.”** | After the corrected readback, the entry moves from pending to confirmed. |
| Retrieve | **“What findings have we confirmed?”** | SecVerse answers from the confirmed information in this encounter. |
| Show the simulator | Open **Vitals** and connect the simulated monitor. | Synthetic measurements appear in the vitals view. |
| Finish | **“Finish the encounter.”** Wait for the closure prompt, then say **“Confirm close.”** | The encounter closes. Open **Handover** to inspect the report and available exports. |

### Edit an entry and explain its timestamp

Select an entry in **Clinical timeline** and click **Edit entry**. Review the statement and clinical time, then save the correction. For an earlier encounter, select it in **Encounter history** and click **Open clinical entries**. Saved changes are audited and appear in the next generated handover.

The opening request sets the encounter start time. For each new observation, the app defaults **Clinical time** to the moment it first detected speech for that utterance. An explicit event time takes precedence. Historical events with an unresolved time remain marked as unresolved. The desktop displays local time and the handover uses UTC. [Demo guide and timestamp behavior](https://github.com/dsreecharan/SecVerseVirtusa/blob/feature/premium-native-ui/docs/unified-demo.md)

### Rehearse without a microphone

Start the desktop with synthetic audio enabled and enter sample utterances in **Voice assistant**. For an automated replay, the second command feeds a synthetic dialogue through the local voice pipeline and writes its results and handover to a new run directory.

```powershell
& '.\Run SecVerse.bat' --no-mic --synthetic-audio

$demoOutput = Join-Path 'data' ('demo-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
.\.venv\Scripts\python.exe -m scripts.demo --block-network --output $demoOutput
```

| If this happens | Check this |
| --- | --- |
| The wake phrase is missed | Select the correct input in **Settings**, then try **Listen now**. |
| An approval or closure is missed | Wait for playback and the listening indicator. If the session has expired, use **Listen now**. For closure, use **“Finish the encounter”**, then **“Confirm close”** after the prompt. |
| Startup reports a missing or mismatched model | Run diagnostics, check the reported path against the model manifest, and confirm *SECVERSE_MODELS* points to the intended root. |

## How it works

| Stage | Implementation |
| --- | --- |
| **1. Capture** | PortAudio captures microphone input on Windows. openWakeWord detects **Hey Jarvis**, Silero VAD finds speech boundaries, and optional WebRTC processing reduces noise. |
| **2. Transcribe** | MedASR runs locally through Transformers. The runtime retains the source transcript and associates it with capture timing. |
| **3. Interpret** | MedGemma 2 E4B runs through LiteRT-LM and proposes typed actions for documentation, corrections, retrieval, and handover. |
| **4. Validate and review** | The controller checks the action schema, source evidence, encounter state, and entry version. Piper reads back proposals. Explicit finish commands have a direct route to the separate closure confirmation. |
| **5. Store and export** | The encounter service and SQLite preserve approved changes, revisions, and audit events. The PySide6 desktop exposes the timeline, vitals, history, and handover preview. |

MedASR defaults to CPU. MedGemma can use a compatible GPU with a CPU fallback. [Runtime architecture](https://github.com/dsreecharan/SecVerseVirtusa/blob/feature/premium-native-ui/docs/architecture.md) · [Runtime and hardware measurements](https://github.com/dsreecharan/SecVerseVirtusa/blob/feature/premium-native-ui/docs/unified-qualification.md#runtime-and-hardware)

## Records and exports

The encounter database is stored under *%LOCALAPPDATA%\SecVerse* by default. Record and audit payloads use **AES-256-GCM** with a key protected by Windows **DPAPI**. An audit hash chain links the events. The app processes microphone audio in memory and stores transcript evidence with the record.

| File | Contents |
| --- | --- |
| *handover.pdf* | One-page A4 summary of the encounter. The status is **REVIEWED** when the encounter is closed, has at least one confirmed entry, and has no pending or unresolved review items. Other reports are marked **DRAFT / UNRESOLVED**. |
| *supplement.pdf* | Additional timeline detail when the main page needs a supplement. |
| *encounter.json* | Structured entries, timestamps, evidence, review status, and the audit trail through the export request. |
| *fhir-lite.json* | A partial FHIR-shaped representation for prototyping. Formal FHIR conformance is unverified. |
| *manifest.json* | SHA-256 hashes of the generated report files. |

The PDF and JSON exports are plaintext files. Use synthetic data in this development build. [Storage and export design](https://github.com/dsreecharan/SecVerseVirtusa/blob/feature/premium-native-ui/docs/architecture.md)

| Environment variable | Purpose |
| --- | --- |
| *SECVERSE_MODELS* | Set the local root for the provisioned model files. |
| *SECVERSE_DATA* | Set a separate data root for an isolated demo or test run. |

## Develop and package

| Location | Contains |
| --- | --- |
| [app/audio](https://github.com/dsreecharan/SecVerseVirtusa/tree/feature/premium-native-ui/app/audio) · [app/voice.py](https://github.com/dsreecharan/SecVerseVirtusa/blob/feature/premium-native-ui/app/voice.py) | Audio capture, wake and speech detection, and local voice runtimes. |
| [app/intelligence](https://github.com/dsreecharan/SecVerseVirtusa/tree/feature/premium-native-ui/app/intelligence) · [app/clinical](https://github.com/dsreecharan/SecVerseVirtusa/tree/feature/premium-native-ui/app/clinical) | Action planning and validation, clinical schemas, and extraction logic. |
| [app/encounters.py](https://github.com/dsreecharan/SecVerseVirtusa/blob/feature/premium-native-ui/app/encounters.py) · [app/storage.py](https://github.com/dsreecharan/SecVerseVirtusa/blob/feature/premium-native-ui/app/storage.py) | Encounter lifecycle, entry revisions, encrypted persistence, and audit. |
| [app/ui.py](https://github.com/dsreecharan/SecVerseVirtusa/blob/feature/premium-native-ui/app/ui.py) · [app/reporting.py](https://github.com/dsreecharan/SecVerseVirtusa/blob/feature/premium-native-ui/app/reporting.py) | Native desktop UI, report generation, and structured exports. |
| [config](https://github.com/dsreecharan/SecVerseVirtusa/tree/feature/premium-native-ui/config) · [demo](https://github.com/dsreecharan/SecVerseVirtusa/tree/feature/premium-native-ui/demo) · [scripts](https://github.com/dsreecharan/SecVerseVirtusa/tree/feature/premium-native-ui/scripts) · [tests](https://github.com/dsreecharan/SecVerseVirtusa/tree/feature/premium-native-ui/tests) | Model manifest, synthetic fixtures, reproducible evaluation, and automated tests. |

```powershell
& '.\Run Tests.bat' -q
& '.\Run Diagnostics.bat' --benchmark --output data\benchmark.json
& '.\Package SecVerse.bat'
```

The build produces *dist\SecVerse\SecVerse.exe* and its *_internal* runtime folder. Keep them together and point the executable at separately provisioned model assets.

```powershell
$env:SECVERSE_MODELS = (Resolve-Path models).Path
& '.\dist\SecVerse\SecVerse.exe'
```

[Packaged runtime verification](https://github.com/dsreecharan/SecVerseVirtusa/blob/feature/premium-native-ui/docs/unified-qualification.md#windows-distribution) · [Icon license](https://github.com/dsreecharan/SecVerseVirtusa/blob/feature/premium-native-ui/assets/ui/lucide/LICENSE)

## Qualification

- **Automated checks** · 134 tests passed on the app revision with manual entry edits and the voice closure fix. Coverage includes grounding, stale confirmation, corrections, timestamps, encounter isolation, and exports.
- **End-to-end demonstration** · A 13-turn clean synthetic replay completed the encounter and generated a reviewed handover. This exercise covers a prepared workflow.
- **Independent synthetic evaluation** · The published eight-encounter study completed **6 of 8** encounters in clean synthetic audio and **0 of 8** at +10 dB SNR, including the run with noise suppression. The results define the current scope of the prototype. [Unified evaluation and reproduction commands](https://github.com/dsreecharan/SecVerseVirtusa/blob/feature/premium-native-ui/docs/unified-qualification.md)
- **Test workstation** · Windows x64, Intel Core 7 240H, about 16 GB RAM, and an NVIDIA GeForce RTX 5050 Laptop GPU with about 8 GB VRAM. The clean replay used CPU MedASR and GPU MedGemma. [Hardware and latency results](https://github.com/dsreecharan/SecVerseVirtusa/blob/feature/premium-native-ui/docs/unified-qualification.md#runtime-and-hardware)

[Earlier Windows V1.0 qualification](https://github.com/dsreecharan/SecVerseVirtusa/blob/feature/premium-native-ui/docs/phase3-qualification.md)
