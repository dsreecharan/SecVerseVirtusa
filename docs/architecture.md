# SecVerse Edge architecture

## Runtime

The PySide6 main thread owns the desktop views. A worker loads local models, opens a PortAudio stream, runs inference, writes records, and publishes model results to Qt through signals. The PortAudio callback copies only PCM frames into a bounded queue. If a gap interrupts an utterance, the worker discards the incomplete segment and re-arms the audio pipeline. Windows Audio Session API is preferred when the selected input supports it.

Idle audio feeds openWakeWord in 80 ms blocks. Once armed, Silero scores 32 ms windows with recurrent state and a pre-roll buffer. Whisper receives grouped speech segments as 16 kHz audio. The application suspends clinical capture during Piper playback and drains the input queue before re-arming. CUDA mode uses CTranslate2 with the project’s NVIDIA DLLs. Auto mode reports any fallback to CPU INT8.

The three Safetensors checkpoints use local Transformers token-classification pipelines. The clinical findings model uses its original spaCy transformer pipeline. Credential-free local paths and offline Hugging Face configuration apply before model loading. Diagnostics and the synthetic integration test can also block Python socket calls.

## Evidence and review

Every dictated entry retains a link to its utterance, original transcript, model spans, and the timestamps available for the source. Explicit time-of-day and time-of-day calculated from a preceding stated time are distinct from capture time. Negated, historical, planned, uncertain, and completed assertions are recorded independently of verification. Numeric values and units require spoken evidence when applicable.

When the rules cannot associate a dose and route uniquely, those fields stay unresolved. Corrections create a pending replacement and preserve the earlier version. Confirming a replacement supersedes the preceding entry. Finalization requires a distinct second voice command. Pending and deferred entries mark a handover as draft.

The simulator emits a predefined synthetic series independently of documented interventions. It records the device and scenario, measurement and receipt timestamps, validity, and signal quality. The UI shows the age of the most recent sample.

## Persistence and export

SQLite stores the latest encrypted snapshot and a keyed, tamper-evident audit chain. Snapshot and audit updates occur in one WAL transaction. The AES-256-GCM key is protected under the Windows account running the app. Filesystem metadata, export contents, screen content, and process memory are outside this protection. The audit chain detects modifications to retained rows. Restoring an entire older database image also restores its earlier audit state.

The summary is always one A4 page. A detailed PDF supplements long records or multi-sample simulator timelines. The complete JSON export includes drafts, correction history, audit through the export request, and simulated measurements. The FHIR-lite projection uses R4 resource shapes for confirmed positive findings, stated measurements, completed procedures, and completed medications. Standards validation is pending. Clock-only values stay annotations.

Upstream references for the model runtime and export shapes are [CTranslate2](https://github.com/OpenNMT/CTranslate2/releases), [openWakeWord](https://github.com/dscripka/openWakeWord), [Piper](https://github.com/OHF-Voice/piper1-gpl), [HL7 R4 Procedure](https://hl7.org/fhir/R4/procedure.html), and [HL7 R4 MedicationAdministration](https://hl7.org/fhir/R4/medicationadministration.html).
