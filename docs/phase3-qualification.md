# Windows V1.0 qualification

Phase III was based on `15285e1`. The workspace reproduced the 57 Phase II tests and the original evaluation on the identical 252 WAVs. The Phase II demo initially misheard “Connect simulator” as “Kinect Simulator.” A fresh synthesis passed and the final judging script uses “Enable the simulator.” The Phase III package retains the existing Whisper, four clinical models, openWakeWord, Silero, and Piper.

## Clinical accuracy

The 108-case regression cohort is the established cross-phase comparison. The 30-case, 93-turn independent synthetic cohort was written and frozen at `94ade68` before runtime changes. Labels came from the stated synthetic facts. Team clinical review of the labels remains pending. Text, clean Piper speech, and speech mixed with generated noise were measured separately. Both revisions used the same WAVs within each cohort. [Frozen fixtures](../demo/phase3-independent.jsonl) · [Matching and score definitions](phase2-evaluation.md)

| Clean regression audio, 108 scenarios | Phase I | Phase II | Phase III |
| --- | ---: | ---: | ---: |
| Medication F1 | 63.0% | 69.3% | 96.8% |
| Procedure F1 | 77.3% | 98.9% | 98.9% |
| Findings F1 | 12.6% | 100% | 99.2% |
| Vitals F1 | 80.0% | 89.8% | 100% |
| Strict task completion | 12/108 | 78/108 | 102/108 |
| Raw / normalized WER | 7.84% / 7.05% | 7.84% / 7.05% | 5.12% / 5.00% |

| Phase III clean results | Regression precision / recall / F1 | Independent precision / recall / F1 |
| --- | ---: | ---: |
| Medication | 96.8% / 96.8% / 96.8% | 90.5% / 90.5% / 90.5% |
| Procedure | 100% / 97.8% / 98.9% | 100% / 100% / 100% |
| Finding | 98.4% / 100% / 99.2% | 100% / 100% / 100% |
| Vital | 100% / 100% / 100% | 100% / 100% / 100% |

Regression denominators were 63 medication, 45 procedure, 63 finding, and 54 vital references. Independent denominators were 21, 4, 5, and 12 respectively. Lexical and semantic scores were identical on the Phase III clean passes. The phase I procedure alias allowance and the exact-match baseline remain documented in the evaluation output.

| Independent cohort | Phase II text | Phase III text | Phase II clean | Phase III clean |
| --- | ---: | ---: | ---: | ---: |
| Medication F1 | 95.0% | 100% | 80.0% | 90.5% |
| Procedure, finding, and vital F1 | 100% each | 100% each | 100% each | 100% each |
| Strict task completion | 17/30 | 30/30 | 11/30 | 23/30 |
| Dose and unit exact match | 8/13 | 13/13 | 5/13 | 11/13 |
| Route exact match | 14/15 | 15/15 | 10/15 | 12/15 |
| Assertion exact match | 41/44 | 44/44 | 38/44 | 42/44 |
| Raw / normalized WER | — | — | 11.48% / 9.94% | 10.31% / 9.74% |

On regression clean audio, Phase III scored 27/27 for dose and unit, 27/27 for route, 38/39 for anatomy and laterality, 249/252 for assertion, 53/54 for timestamp, and 27/27 for event relationship. On independent clean audio, it scored 4/4 for laterality and 10/14 for timestamp. The independent set passed 77/93 individual turns, 28/35 explicit confirmation outcomes, both annotated closures, and its confirmed correction. Some confirmation misses are deliberate refusals of entries with unresolved dose, route, or identity.

The transcript metrics counted 94 raw word errors over 1,837 regression reference words and 53 over 514 independent reference words. Medication-name transcript errors were 2/63 and 3/21 respectively. Numeric-token edit errors were 18/171 and 8/46. The terminology proxy missed 106/225 regression surface terms and 9/42 independent terms. It counts differences from the annotated wording, including equivalent forms. Exact attribute checks preserve distinct medication names, quantities, routes, and laterality.

Generated 10 dB noise produced 90.7% strict completion and 5.50% raw WER on the regression cohort. The independent cohort produced 20/30 complete tasks and 11.28% raw WER at 10 dB, and 17/30 complete tasks and 12.84% raw WER at 5 dB. These cases use low-frequency artificial noise.

## Failure analysis

- The Phase II trace covers 39 failing turns. It records the audio hypothesis, raw BIO predictions and native spaCy spans, aggregated entities, final structured fields and asserted times, and independent expectations. Direct model traces separated phonetic substitutions from parser errors.
- On 58 development clips, short clinical hotwords changed normalized word edits from 84 to 45. A short prose prompt yielded 71 edits and beam size five yielded 84. Phase III kept the hotword setting and exact terminology matching. It also fixed evidenced numeric formatting, unit variants, and the scoped “considered” assertion.
- On independent audio, Whisper still rendered “apixaban” as “Epixabin,” “IV” as “Roman 4,” and an explicit glucose unit as “ml slash L.” The unknown drug candidate stays unresolved. The route and glucose unit remain missing when they are acoustically ambiguous. A later study can measure explicit re-dictation with real speakers and evaluate domain hints on separate recordings.
- The clean independent set missed the 95% targets for medication F1, combined dose/unit, route and complete tasks, the 98% assertion target, and the 10% raw WER target. The clean regression set missed the 95% strict task target by one complete case. The unsupported assertion proxy remained nonzero on synthetic audio, at two regression and one independent event. The defined safety cases passed separately.

## Verification and evidence

- 97 automated tests passed, including the original 57 with expectation updates for exact dictionary recovery and separate blood pressure components. Tests covered stale live confirmations, playback isolation, explicit closure, scoped assertions and contractions, future administration, ambiguous doses, simulation provenance, audit verification, key and payload corruption, storage-full rollback, an interrupted writer process, failed exports, and opt-in plaintext export expiration.
- The legacy, Phase II, and 32-turn V1.0 demonstrations passed with actual local models. In the production worker, paced PCM supplied 42 frames during inference. Both utterances were captured, a live-source readback confirmed once, 104 injected playback frames generated no closure, and buffer overflow and disconnection generated audit entries.
- Windows WASAPI read 15 valid input frames and Windows accepted synchronous Piper playback. Five generated wake utterances activated the detector. One of ten negative synthetic controls, the bare word “Jarvis,” activated it. The gate requires an explicit command to start an encounter. Workstation speech tests and representative noise stay separate from this probe.
- Desktop testing visited all eight sections at two window sizes and checked timeline, evidence, simulated readings, and PDF preview. The synthetic handover and two-page supplement rendered at A4. The software printer produced both page counts, and the no-default and failed-job paths preserved the generated PDF. The available printer list contained virtual devices.
- The setup entry point succeeded offline with the already provisioned dependencies. The locked dependency resolution dry run and `pip check` passed. Windows DPAPI and the portable runtime were tested with local model assets. FHIR-lite checks cover resource shape and local references. Full FHIR validation remains pending.

## Extended encounter

The replay lasted 1,800 seconds by wall clock and closed successfully. It processed 165 actual model-driven audio turns and 132 simulator batches, retained 590 entries, and reopened the encrypted store mid-run. The final audit verified 299 entries. All 165 turns reached segmentation and routing. The final one-page handover, 21-page A4 supplement, and structured exports took 266 ms together. The combined speech-end-to-audio-ready median and p95 were 1.58 and 2.35 seconds.

Windows entered Modern Standby for approximately 7 minutes 40 seconds. Kernel-Power events 506 and 507 align with the large gap in both backend sampling and the UI timer. The run provides about 22 minutes of awake observation. Work proceeded after Windows resumed. A separate native Qt test replayed the 590-entry record 40 times, with a 26.7 ms p95 snapshot update and a 141.3 ms maximum heartbeat interval against a 100 ms timer.

The encrypted database grew from 86,016 to 1,966,080 bytes. Peak process RAM was 3,349 MiB. Sampled total workstation VRAM peaked at 5,113 MiB during concurrent builds and model runs. The follow-up smoke with the decimal and identity fixes repeated the resume, deferral, export, and integrity checks. The final regression suite separately covered the later contracted-negation changes.

## Performance

| Clean regression audio on the RTX 5050 | Phase II baseline | Phase III |
| --- | ---: | ---: |
| ASR median / p95, 252 turns | 305 / 341 ms | 310 / 345 ms |
| Command processing median / p95, 63 turns | 296 / 318 ms | 307 / 321 ms |
| Clinical processing median / p95, 189 turns | 430 / 508 ms | 452 / 568 ms |
| Peak process RAM | 3,320 MiB | 3,320 MiB |
| Peak total sampled VRAM | 1,304 MiB | 1,636 MiB |

The route table measures from an available utterance through handling and persistence. The paced benchmark starts at Silero's final voiced frame and includes reply synthesis. The repeated Phase II benchmark measured 1.36 seconds median for commands and 1.54 seconds for dictation, with three utterances per group. The Phase III benchmark measured 1.24 seconds median and 1.42 seconds p95 for commands, and 1.55 seconds median and 1.75 seconds p95 for dictation, with 12 per group. The Windows speaker probe measured a synchronous call. Physical playback-start timing remains unmeasured.

Eight complete exports of each record included PDF, supplement, JSON, hashes, and audit. Median and p95 times were 88.6 and 121.7 ms for the judging demo, and 231.2 and 275.6 ms for the extended record.

The packaged synthetic encounter path initialized in 12.42 seconds on CUDA and 15.09 seconds with CUDA hidden. Both runs passed export integrity, structured round-trip, and database recovery. Windows polling found zero TCP endpoints belonging to the executable in 38 CUDA and 44 CPU samples. These are process snapshots taken during the offline checks.

## Release gates

| Gate | Status | Evidence |
| --- | --- | --- |
| A — Functional completeness | PASS | Desktop, provisioned models, voice workflow, encrypted store, and all report formats passed the synthetic integration runs. |
| B — Clinical documentation integrity | PASS | The defined safety tests passed for unsupported facts, cross-medication association, stale confirmation, correction history, and simulation provenance. Synthetic cohort errors remain separately measured. |
| C — Performance | PASS | Command and clinical response targets passed on CUDA, and export generation stayed below the target. The extended scenario resumed after host standby and finished with an intact audit. |
| D — Offline operation | PASS | Complete model and report workflows used local assets under Python socket blocking. The portable self-tests sampled process TCP endpoints separately. |
| E — Human interaction | PENDING EXTERNAL INPUT | Consenting Indian English speakers are needed for integrated microphone, loudspeaker, wake-word, and dialogue qualification. |
| F — Release packaging | PASS | Windows setup resolved the lockfile. The portable executable and bundled modules passed the CUDA and automatic CPU fallback encounter checks. |
| G — External hardware | PENDING EXTERNAL INPUT | Software printing passed. Physical printing and representative, licensed ambulance-cabin audio require external inputs. |

The evidence supports a **Windows V1.0 Release Candidate**. Release gates and benchmark targets describe this competition prototype on the tested hardware.

## Reproduce the qualification

Use `scripts.phase2_eval` on both cohorts and reuse the WAV directory across revisions. For the older revision, extract commit `15285e1`, run from that directory with the provisioned Python interpreter and `SECVERSE_MODELS`, and copy the evaluation script to score the same fixture and postconditions. The JSON output contains per-turn references, transcripts, model evidence, proposed actions, expected outcomes, denominators, timings, and peaks.

```bat
".venv\Scripts\python.exe" -m scripts.phase2_eval --manifest demo\phase3-independent.jsonl --mode text --output data\phase3\independent-text.json
".venv\Scripts\python.exe" -m scripts.phase2_eval --manifest demo\phase3-independent.jsonl --mode tts --audio-dir data\phase3\independent-audio --snr-db 10 --output data\phase3\independent-noise10.json
".venv\Scripts\python.exe" -m scripts.trace_evaluation_failures data\phase3\baseline\clean.json --output data\phase3\clinical-trace.json
".venv\Scripts\python.exe" -m scripts.phase2_latency --rounds 4 --output data\phase3\paced.json
".venv\Scripts\python.exe" -m scripts.phase3_audio_queue --output data\phase3\audio-queue.json
".venv\Scripts\python.exe" -m scripts.phase3_stability --duration-seconds 1800 --output data\phase3\stability
```

Use consenting team speakers with the supplied recorder and a fresh pseudonymous directory for each dataset. Record room, microphone placement and noise conditions separately. Never use identifiable patient speech. Licensed, non-identifiable ambulance sound and physical sheets from a printer are required to close the remaining external gates. [Recording instructions](phase2-evaluation.md#record-team-speech) · [Launch and packaging commands](windows-release.md)
