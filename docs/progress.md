# Development progress

## Implemented

- Windows-native UI, live audio path, local model loaders, and command-driven encounter orchestration.
- Evidence-linked clinical entries, verification and dose correction, encrypted snapshots and audit history, and a synthetic device gateway.
- One-page handover summary, supplementary PDF, complete JSON, and a limited FHIR-lite projection.
- Setup, diagnostics, tests, repeatable synthetic demonstration, and Windows packaging entry points.

## Verification

- 16 automated tests passed for clinical event qualification, ambiguous intervention fields, correction history, encrypted persistence, audit tamper detection, and draft export behavior.
- The Windows WASAPI default headset microphone opened and captured 16 kHz PCM frames. Windows accepted a short Piper playback test. The native desktop loaded the persisted demo encounter and showed its PDF preview.
- All 11 primary model asset hashes matched. Offline Python network blocking was enabled during successful real-model inference with Piper, openWakeWord, Silero, Whisper, and the four clinical classifiers.
- When CUDA was hidden from the diagnostic process, automatic mode loaded the CPU INT8 model, transcribed audio, and recorded the CUDA failure reason.
- The 20-utterance local demo detected the synthetic activation phrase, started an encounter, captured and confirmed a dose correction, preserved negation and clinical time, closed through speech, and exported a reviewed one-page handover. Both the A4 summary and supplement were rendered and inspected.
- A separate continuous synthetic clip tested wake detection and command segmentation together. SecVerse transcribed the command and opened an encounter.
- The bundled `dist\SecVerse\SecVerse.exe` passed its offline model self-test using the externally provisioned workspace models. Its self-test verified CUDA mixed INT8/FP16 and all four clinical models.

## Benchmark on the RTX 5050 laptop

Measured with one 8.43-second Piper passage. The GPU numbers are total workstation VRAM sampled immediately after model load. Times include local Whisper decoding and exclude voice activity detection, clinical extraction, and spoken readback.

| Provider | First decode | Repeated decodes | GPU memory sampled after load |
| --- | ---: | ---: | ---: |
| CUDA FP16 | 1,507 ms | 411, 424 ms | 2,333 MiB |
| CUDA mixed INT8/FP16 | 397 ms | 363, 366 ms | 1,353 MiB |
| CPU INT8 | 5,291 ms | 5,331 ms | System GPU baseline only |

All three modes returned the same text on the test passage. The raw word error rate was 14.3% because Whisper rendered the spoken blood pressure numbers as digits. CUDA mixed INT8/FP16 is the default based on lower sampled VRAM and comparable decoding for this passage. Clinical extraction across four CPU pipelines took 1,498 ms on the separate benchmark utterance.

## Exploratory accuracy

The first evaluation used nine Piper Lessac en_US phrases, each in clean audio and 10 dB synthetic low-frequency noise. Word error rate was 9.23% in both conditions. Exact-match candidate entity F1 was 100% for the two medications and the two vital signs, 33.3% for findings, and 0% for procedures. The evaluation flags lexical span mismatches, including loss of a stated side. It uses a single synthetic voice and very few examples per category. These measurements cannot support clinical accuracy claims.

## Remaining evaluation

- Capture a held-out speech set with Indian English speakers and realistic transport noise. A single synthetic voice cannot establish robustness or clinical accuracy.
- Exercise wake-word recognition and playback with a live human speaker, microphone placement and noise representative of the competition, and a physical printer.
- The demonstration uses synthetic patient identifiers. Rich demographics, broad clinical terminology normalization, automated retention policy, and a validated FHIR profile remain outside the current implementation.
