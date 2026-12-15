# Development progress

## Unified medical intelligence

The Windows development branch uses resident MedASR and MedGemma with validated actions, raw evidence inspection, and version-bound spoken confirmation. The new report records the independent corpus results, local performance, and remaining qualification gaps. [Unified qualification](unified-qualification.md) · [Architecture](architecture.md)

## Phase III

The Windows V1.0 release candidate adds offline medication terminology, more precise dose and vital parsing, version-bound live verification, and export integrity checks. The original synthetic cohort remains the cross-phase regression set. A separate 30-scenario set measures generalization to new wording and event structures. [Phase III outcomes and release gates](phase3-qualification.md) · [Windows release notes](windows-release.md)

## Phase II implementation

- Clinical extraction binds doses, routes, anatomy, assertions, and time to the supporting statement. Patient context links reassessments and relative times to earlier events. Unresolved references and suspected reactions stay available for review.
- The microphone remains active during inference and pauses during assistant playback. Verification supports clarification, corrections with preserved history, deferral, and an explicitly confirmed close.
- The desktop shows source evidence and per-turn timing. Adjustable device scenarios include missing signals and reconnects. The A4 handover highlights deferred concerns and labels simulated readings. Complete JSON, a PDF supplement, and FHIR-lite accompany the summary.

## Phase II before and after

The comparison uses the same 108 frozen scenarios and 252 turns on Phase I (`c59ec54`) and Phase II. Both audio passes use identical clean Piper WAVs and local Whisper on the RTX 5050 laptop. These are synthetic measurements from 12 scenario families and one voice. See the [scoring and reproduction guide](phase2-evaluation.md) and [failure investigation](phase2-failures.md).

| Entity | Phase I semantic precision / recall / F1 | Phase II semantic precision / recall / F1 | Lexical F1, Phase I → Phase II |
| --- | ---: | ---: | ---: |
| Medication | 62.5% / 63.5% / 63.0% | 68.8% / 69.8% / 69.3% | 63.0% → 69.3% |
| Procedure | 79.1% / 75.6% / 77.3% | 100% / 97.8% / 98.9% | 6.8% → 98.9% |
| Clinical finding | 12.5% / 12.7% / 12.6% | 100% / 100% / 100% | 12.6% → 100% |
| Vital sign | 100% / 66.7% / 80.0% | 100% / 81.5% / 89.8% | 80.0% → 89.8% |

| Other clean-audio metrics | Phase I | Phase II |
| --- | ---: | ---: |
| Raw / normalized word error rate | 7.84% / 7.05% | 7.84% / 7.05% |
| Annotated clinical terminology error proxy | 58.7% | 58.7% |
| Dose / dose unit exact match | 33.3% / 33.3% | 74.1% / 74.1% |
| Administration route | 70.4% | 70.4% |
| Anatomy / laterality | 0% / 0% | 97.4% / 97.4% |
| Clinical assertion | 49.2% | 88.1% |
| Event relationship | 0% | 100% |
| Timestamp | 57.4% | 92.6% |
| Unsupported assertion proxy, count / rate | 66 / 24.4% | 15 / 6.0% |
| Intent recognition | 71.4% | 100% |
| Confirmed correction | 0% | 100% |
| Complete encounter task | 11.1% | 72.2% |

With reference text in place of ASR, Phase II scored 100% on the four entity classes above and completed 108 of 108 synthetic encounter tasks. Phase I completed 30. The remaining voice gaps include substituted drug names, lost administration wording, and missed values. Medication and vital F1, dose and unit, route, and overall assertions fell below the Phase II targets on synthetic audio. Targeted human recordings can quantify how often these patterns occur with team speakers. The application retains source evidence and sends uncertain entries to review.

With a 10 dB artificial noise mixture, Phase II scored 65.7% medication F1, 97.7% procedure F1, 97.7% findings F1, and 89.8% vital F1. Raw WER was 8.11%, normalized WER was 7.94%, and 67.6% of tasks completed. This run tested the same 108 synthetic cases using generated low-frequency noise.

| Clean-audio runtime metric | Phase I | Phase II |
| --- | ---: | ---: |
| ASR median / p95 | 318 / 363 ms | 305 / 341 ms |
| Command processing median / p95 | 318 / 432 ms | 296 / 318 ms |
| Clinical processing median / p95 | 454 / 525 ms | 430 / 508 ms |
| Peak process RAM / sampled total VRAM | 3,320 / 1,396 MiB | 3,320 / 1,304 MiB |

Route timing begins with a segmented utterance and ends when the reply is available. These measurements exclude endpointing, audio synthesis, and playback. An isolated offline diagnostic on an 8-second passage took 386 ms on CUDA mixed INT8/FP16 and 5.8 seconds on CPU INT8. The clinical models took 1.96 seconds on the first diagnostic request and 0.13 ms for the identical cached transcript. Normal clinical route measurements above include warm, varied speech.

With audio fed in real time through Silero, commands took a median 1.32 seconds from the final voiced frame to a synthesized reply and clinical dictation took 1.62 seconds. The slowest calls took 1.37 and 1.64 seconds respectively. Each group has three synthetic utterances on CUDA. The measurement includes endpointing, transcription, processing, and reply synthesis. Physical playback and human mic input require a separate test.

## Phase II verification

- 57 automated tests passed, including the original 16. The safety suite passed checks for scoped assertions, source preservation, explicit verification and closure, playback isolation, timeout and fault handling, simulated provenance, restart, and export failures.
- All 11 provisioned asset hashes matched. Offline checks passed for the four clinical models, Piper, Silero, openWakeWord, CUDA FP16 and mixed INT8/FP16, and CPU INT8.
- The Windows package at `dist\phase2\SecVerse` passed its offline self-test on CUDA mixed INT8/FP16 and on automatic CPU INT8 fallback with CUDA hidden. The tests used the existing model tree.
- Both offline model-driven demos passed. The [Phase II walkthrough](demo.md) spans 29 utterances and verifies chronology, reassessment, corrected medication, a deferred suspected reaction, and all export formats.
- Windows WASAPI delivered 16 kHz frames from the selected microphone. The native desktop displayed an encounter timeline, source spans, and simulated readings. The generated A4 handover and both pages of its supplement passed a visual review.
- Team speech recordings, licensed ambulance-noise recordings, an integrated live-speaker session, and physical printing remain pending. The packager uses the existing separately provisioned model tree.

## Phase I baseline

### Implemented

- Windows-native UI, live audio path, local model loaders, and command-driven encounter orchestration.
- Evidence-linked clinical entries, verification and dose correction, encrypted snapshots and audit history, and a synthetic device gateway.
- One-page handover summary, supplementary PDF, complete JSON, and a limited FHIR-lite projection.
- Setup, diagnostics, tests, repeatable synthetic demonstration, and Windows packaging entry points.

### Verification

- 16 automated tests passed for clinical event qualification, ambiguous intervention fields, correction history, encrypted persistence, audit tamper detection, and draft export behavior.
- The Windows WASAPI default headset microphone opened and captured 16 kHz PCM frames. Windows accepted a short Piper playback test. The native desktop loaded the persisted demo encounter and showed its PDF preview.
- All 11 primary model asset hashes matched. Offline Python network blocking was enabled during successful real-model inference with Piper, openWakeWord, Silero, Whisper, and the four clinical classifiers.
- When CUDA was hidden from the diagnostic process, automatic mode loaded the CPU INT8 model, transcribed audio, and recorded the CUDA failure reason.
- The 20-utterance local demo detected the synthetic activation phrase, started an encounter, captured and confirmed a dose correction, preserved negation and clinical time, closed through speech, and exported a reviewed one-page handover. Both the A4 summary and supplement were rendered and inspected.
- A separate continuous synthetic clip tested wake detection and command segmentation together. SecVerse transcribed the command and opened an encounter.
- The bundled `dist\SecVerse\SecVerse.exe` passed its offline model self-test using the externally provisioned workspace models. Its self-test verified CUDA mixed INT8/FP16 and all four clinical models.

### Benchmark on the RTX 5050 laptop

Measured with one 8.43-second Piper passage. The GPU numbers are total workstation VRAM sampled immediately after model load. Times include local Whisper decoding and exclude voice activity detection, clinical extraction, and spoken readback.

| Provider | First decode | Repeated decodes | GPU memory sampled after load |
| --- | ---: | ---: | ---: |
| CUDA FP16 | 1,507 ms | 411, 424 ms | 2,333 MiB |
| CUDA mixed INT8/FP16 | 397 ms | 363, 366 ms | 1,353 MiB |
| CPU INT8 | 5,291 ms | 5,331 ms | System GPU baseline only |

All three modes returned the same text on the test passage. The raw word error rate was 14.3% because Whisper rendered the spoken blood pressure numbers as digits. CUDA mixed INT8/FP16 is the default based on lower sampled VRAM and comparable decoding for this passage. Clinical extraction across four CPU pipelines took 1,498 ms on the separate benchmark utterance.

### Exploratory accuracy

The first evaluation used nine Piper Lessac en_US phrases, each in clean audio and 10 dB synthetic low-frequency noise. Word error rate was 9.23% in both conditions. Exact-match candidate entity F1 was 100% for the two medications and the two vital signs, 33.3% for findings, and 0% for procedures. The evaluation flags lexical span mismatches, including loss of a stated side. It uses a single synthetic voice and very few examples per category. These measurements cannot support clinical accuracy claims.

### Remaining evaluation at the end of Phase I

- Capture a held-out speech set with Indian English speakers and realistic transport noise. A single synthetic voice cannot establish robustness or clinical accuracy.
- Exercise wake-word recognition and playback with a live human speaker, microphone placement and noise representative of the competition, and a physical printer.
- The demonstration uses synthetic patient identifiers. Rich demographics, broad clinical terminology normalization, automated retention policy, and a validated FHIR profile remain outside the current implementation.
