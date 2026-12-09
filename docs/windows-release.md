# SecVerse Edge Windows V1.0 Release Candidate

SecVerse captures a synthetic prehospital journey on one Windows workstation. This candidate is intended for a competition demonstration. Human speech, representative ambulance noise, and physical printing have separate qualification gates. [Qualification results](phase3-qualification.md)

## Install and launch

Use Windows x64 and Python 3.11 for a source installation. Run setup from the repository with network access to the package sources. Provision the full model folders listed in the manifest, including each configuration and tokenizer. CUDA mixed INT8/FP16 uses a compatible NVIDIA driver and the supplied runtime DLLs. Automatic mode can use CPU INT8 when CUDA is unavailable. [Model manifest](../config/models.json)

These commands use Windows Command Prompt and start from the repository root.

```bat
"Setup SecVerse.bat"
"Run SecVerse.bat" --simulator-scenario changing-readings
"Run Diagnostics.bat" --block-network --benchmark --output data\phase3\diagnostics.json
"Run Tests.bat" -q
".venv\Scripts\python.exe" -m scripts.phase2_eval --manifest demo\phase3-independent.jsonl --mode tts --audio-dir data\phase3\independent-audio --output data\phase3\evaluation.json
".venv\Scripts\python.exe" -m scripts.demo_phase2 --v1 --output data\phase3\judging-demo
".venv\Scripts\python.exe" -m scripts.record_phase2 --manifest demo\phase3-independent.jsonl --case decimal-01 --case encounter-review-29 --output data\human\speaker-01
"Package SecVerse.bat"
```

The portable layout is `dist\SecVerse\SecVerse.exe` and its adjacent `_internal` directory. Copy the entire folder together. Set the path to the provisioned model tree before launching a relocated copy. Use a Windows account with write access to its data directory.

```bat
set "SECVERSE_MODELS=%CD%\models"
dist\SecVerse\SecVerse.exe --simulator-scenario changing-readings
start "" /wait "dist\SecVerse\SecVerse.exe" --self-test "%CD%\data\phase3\package-check.json" --self-test-encounter
```

Use a fresh output directory for a replay if an earlier demonstration ended with an open encounter. [Judging walkthrough and recovery](demo.md)

## Changes in this candidate

- Local Whisper decoding uses a short clinical vocabulary prompt. An offline NLM RxNorm ingredient list supplements the existing medication model. Exact names, verified brand mappings, and unresolved model mentions retain source evidence.
- Medication parsing preserves dose, volume, concentration, and route separately. Ambiguous identities and quantities stay pending. Readbacks expand common units and say each decimal digit.
- Live voice confirmation requires the delivered readback of the same entry version. A separate delivered closure prompt guards ending an encounter.
- Blood pressure readings store both components and repeat measurements retain their history. Dictated and simulated readings carry distinct provenance.
- Exports include a SHA-256 manifest tied to the encrypted audit. The handover preserves valid initial and latest readings, unresolved items, and a reference to the supplement when needed. The FHIR-lite projection checks local resource shapes and references.
- The Windows print path supports A4 multi-page PDFs and preserves the generated files when submission fails.

## Local data and retention

The default data directory is `%LOCALAPPDATA%\SecVerse`. An alternate `SECVERSE_DATA` path can keep judging data isolated. A Windows account protects the database key with DPAPI. Exported PDF and JSON files are plaintext. Normal operation processes audio in memory. The demo and recorder save WAV files when launched. Use synthetic patient information throughout.

An operator can preview expiration for local exports of closed encounters. Add the second flag to remove eligible PDF and JSON copies and record the action in the audit. Encrypted encounter records remain available under the same Windows account.

```bat
"Run SecVerse.bat" --prune-exports-after-days 30
"Run SecVerse.bat" --prune-exports-after-days 30 --apply-export-retention
```

Protect the database and Windows account when making backups. Use a SQLite-aware backup or stop SecVerse before copying the SQLite database and any associated WAL files. If Windows cannot unlock the database, preserve the files and restore a verified copy with the original account. [Architecture and report formats](architecture.md)
