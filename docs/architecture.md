# SecVerse Edge architecture

## Runtime

The PySide6 main thread owns the desktop views. A worker loads local models, opens a PortAudio stream, runs inference, writes records, and publishes results through Qt signals. The callback copies PCM into a 128-frame queue of about ten seconds at 16 kHz. Inference leaves the input gate open. The worker consumes buffered speech before playing a response. An overflow, disconnected device, or truncated utterance produces a repeat prompt and an audit event for the active encounter.

Idle audio feeds openWakeWord in 80 ms blocks. Once armed, Silero scores 32 ms windows with recurrent state and a pre-roll buffer. Whisper receives grouped speech segments as 16 kHz audio. Standby follow-up defaults to 12 seconds and active encounter listening defaults to 45 seconds of idle time. Pausing returns to wake-word listening. The worker mutes audio input atomically only when the queue is empty and Silero has no active utterance. Playback and its short tail are half-duplex. CUDA mode retains the mixed INT8/FP16 default and automatic CPU INT8 fallback.

The three Safetensors checkpoints use local Transformers token-classification pipelines. The clinical findings model uses its original spaCy transformer pipeline. Models remain loaded for the worker lifetime, exact voice commands bypass clinical inference, and one exact transcript repeat can reuse a previous extraction. The cache clears at encounter close. Local paths and offline Hugging Face configuration apply before model loading. Diagnostics and synthetic integration tests can also block Python socket calls.

## Evidence and review

The clinical parser splits independent assertions and uses the model spans alongside explicitly stated terminology. It binds measurements and medication attributes using the local source span. It retains lexical evidence, original model outputs, assertion boundaries, reporter when stated, and whether an event is structured, partial, ambiguous, or verbatim. An unrecognized statement remains available for review through its verbatim observation and original utterance.

Time-of-day, journey-relative expressions, and timestamps from capture or persistence are separate. Relative clock times can chain across midnight when the source identifies a unique preceding event. Reassessment and explicit reported association are separate relationship types. Temporal order carries no causal interpretation. Corrections create a pending replacement and preserve the earlier version. Confirming a replacement supersedes the preceding entry. Finalization requires a distinct second voice command. The timeline has an expandable evidence inspector.

The simulator emits a selectable synthetic trajectory independently of documented interventions. It records the encounter, device, scenario sequence, measurement and receipt timestamps, validity, and signal quality. Reconnecting continues the encounter's selected trajectory. The UI shows the age of the most recent sample and indicates stale data.

## Persistence and export

SQLite stores the latest encrypted snapshot and a keyed, tamper-evident audit chain. Snapshot and audit updates occur in one WAL transaction. The AES-256-GCM key is protected under the Windows account running the app. Filesystem metadata, export contents, screen content, and process memory are outside this protection. The audit chain detects modifications to retained rows. Restoring an entire older database image also restores its earlier audit state.

The summary is one A4 page with incident, history, allergies, assessments, interventions, reported changes, measurements, and verification status when documented. A detailed PDF supplements long records or multi-sample simulator timelines. Deferred, uncertain, and unresolved entries keep the handover in draft. The complete JSON export includes drafts, correction history, audit through the export request, and simulated measurements. The FHIR-lite projection uses R4 resource shapes for confirmed positive findings, stated measurements, completed procedures, and completed medications. Standards validation is pending. Clock-only values stay annotations.

Upstream references for the model runtime and export shapes are [CTranslate2](https://github.com/OpenNMT/CTranslate2/releases), [openWakeWord](https://github.com/dscripka/openWakeWord), [Piper](https://github.com/OHF-Voice/piper1-gpl), [HL7 R4 Procedure](https://hl7.org/fhir/R4/procedure.html), and [HL7 R4 MedicationAdministration](https://hl7.org/fhir/R4/medicationadministration.html).
