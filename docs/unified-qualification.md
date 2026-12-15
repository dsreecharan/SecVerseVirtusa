# Unified SecVerse qualification

The Windows V1.0 RC at `4c93a0b` remains the historical baseline. The unified runtime uses the provisioned MedASR and MedGemma 2 E4B checkpoints, retained wake/VAD/TTS assets, and the existing encrypted record and export infrastructure. The old baseline’s runtime and weights were absent on this workstation. Its published results remain available for comparison. [Windows V1.0 qualification](phase3-qualification.md)

## Scope and safety

All 120 automated tests passed. The suite covers malformed and unsupported actions, grounding against the full transcript, scoped negation, exact numeric fields, stale spoken confirmation, previous-record isolation, rollback, and encrypted exports. The model can propose actions through constrained JSON. An independent controller enforces the action schema and separates evidence, consent, and execution.

A packaged trial exposed a verification-focus regression when the model emitted both a dose correction and a redundant new note for its source clause. The controller now applies the correction alone in that situation. For distinct clauses that combine a correction and a new observation, it asks for a separate correction. A regression test verifies that a delivered readback and subsequent approval confirm the replacement dose and supersede the original.

The frozen conversation corpus was committed before connecting either model at `f00b62f`. It contains eight synthetic encounters and 28 turns. Text, clean Piper audio, and reproducible artificial noise are scored independently. Cases remain in the results when recognition or action validation fails. [Frozen corpus](../demo/unified-independent.jsonl)

An encounter only passes when every expected turn passes in sequence. Event scoring requires exact case-insensitive labels and the stated clinical fields. The affirmative-candidate proxy counts surplus structured assertions or a positive status that conflicts with the annotation. Verbatim draft observations are outside this measure.

## Independent evaluation

| Metric | Reference text | Clean Piper audio | +10 dB SNR | +10 dB SNR with WebRTC |
| --- | ---: | ---: | ---: | ---: |
| Complete encounters | 5/8 | 6/8 | 0/8 | 0/8 |
| Complete turns | 24/28 | 26/28 | 8/28 | 9/28 |
| Intent accuracy | 24/28 | 26/28 | 10/28 | 12/28 |
| Valid action plans | 25/28 | 27/28 | 16/28 | 15/28 |
| Word error rate | Reference | 17.2% (34/198) | 40.4% (80/198) | 37.9% (75/198) |
| Medication identity F1 | 100% | 100% | 66.7% | 0% |
| Finding identity F1 | 83.3% | 92.3% | 72.7% | 72.7% |
| Procedure identity F1 | 100% | 100% | 100% | 100% |
| Vital identity F1 | 100% | 100% | 0% | 0% |
| Exact dose / unit / route | 1/1 each | 1/1 each | 0/1 each | 0/1 each |
| Exact assertion | 3/3 | 3/3 | 2/3 | 2/3 |
| Exact blood pressure value | 1/1 | 1/1 | 0/1 | 0/1 |
| Unsupported affirmative-candidate proxy | 0 | 0 | 0 | 0 |

Two medication examples, one annotated dose, and three annotated assertions are too few to establish the proposed accuracy gates. The 95% encounter target was missed in each mode. The noisy run also missed the medication identity, dose, unit, and assertion targets. Noise produced spurious transcript fragments and irrelevant draft observations. The clean run missed an indirect handover after MedASR transcribed “handover” as “handver.” The model also missed that handover in reference text. A reported instruction mixed with a clinical observation was rejected without closing the encounter. The zero proxy count is limited to the specific structured assertions that were scored.

The noisy conditions used the same 28 saved Piper clips and the same seeded noise mix. WebRTC preprocessing reduced the word error count by five and both noisy runs completed zero encounters. The WebRTC run recovered zero of the two medication examples. This fixture measures synthetic noise on one voice.

Phase III previously published 96.8% medication F1 and 102 of 108 complete encounters on its original clean synthetic cohort. Its larger cohort and scoring criteria differ from the independent set above. The old runtime was unavailable for a matched rerun. [Phase III results](phase3-qualification.md)

## Runtime and hardware

The test machine ran Windows x64 build 26300, Python 3.11, Intel Core 7 240H, 15,987 MiB RAM, and an NVIDIA GeForce RTX 5050 Laptop GPU with 8,151 MiB VRAM and driver 621.47. The clean replay used resident CPU MedASR and GPU MedGemma. Startup took 11.36 seconds. Peak process RSS was 2,545 MiB. Peak workstation GPU memory was 3,702 MiB including unrelated consumers.

| Clean replay stage | Median | p95 |
| --- | ---: | ---: |
| MedASR | 149 ms | 323 ms |
| MedGemma first token | 625 ms | 721 ms |
| MedGemma planning | 3,018 ms | 3,314 ms |
| Utterance routed and reply synthesized | 3,257 ms | 3,621 ms |

Median constrained decoding speed was 46.1 tokens per second. The speed measures the model's decoding interval. The clean replay measurement starts after segmentation. In a separate real-time-paced replay of the three-turn medication case, all three turns passed and marked speech end to synthesized reply took a median of 6.88 seconds, with a p95 of 6.98 seconds. The paced estimate includes VAD endpointing and reply synthesis. The 2- and 3-second response targets were missed in these runs. The paced sample cannot establish the 5-second complex-action target.

The Python socket guard was active during evaluation. Runtime checks read all weights locally and verified the hashes of 15 required assets. The socket guard does not test OS-level network isolation.

The diagnostic speech sample exposed a numerical discrepancy across backends. The source says **120/80**. CPU transcribed 120/80 and CUDA transcribed 128/80. Warm CPU runs for that sample took 158 and 164 ms, and warm CUDA runs each took 21 ms. CPU remains the default, and numerical observations still require review.

The separate concurrency benchmark used one utterance and three repeats per configuration with resident GPU MedGemma. LiteRT-LM loaded in 6.50 seconds. The combined process peaked at 2,599 MiB RSS and the workstation GPU peaked at 3,935 MiB occupied with peak sampled utilization of 100%.

| MedASR device | Load | First inference | Serial wall median / p95 | Overlap wall median / p95 |
| --- | ---: | ---: | ---: | ---: |
| CPU | 619 ms | 247 ms | 2,855 / 3,293 ms | 2,732 / 2,928 ms |
| CUDA | 742 ms | 1,927 ms | 2,926 / 2,926 ms | 2,813 / 2,849 ms |

Both devices produced the same transcript across repetitions for this utterance. The overlap probe ran ASR and MedGemma on independent work. In the application, each turn still waits for its own transcript before planning, while the microphone callback queues new frames independently.

## Windows audio

The native Windows capture probe delivered ten complete 1,280-sample WASAPI frames. The Windows WebRTC CPython 3.11 wheel processed those frames. The playback test completed normally once and aborted a second reply on request. PortAudio’s estimated time to first output was 868 ms for the first test and 712 ms for the interrupted test. This includes synthesis and stream startup. Acoustic onset remains unmeasured.

The paced worker callback test passed all seven checks. Both utterances entered the real models, 84 frames arrived while inference was active, and the queue peaked at 36 frames before the deliberate overflow. The playback gate suppressed 100 injected echo frames. One delivered entry was confirmed. The app audited both the deliberately induced queue overflow and the disconnection.

The runtime uses echo-safe microphone gating during playback. Full-duplex acoustic echo cancellation and spoken barge-in remain unqualified. Indian English recordings and real ambulance noise require consented test inputs. The recording helper accepts a separate speaker directory.

## Windows distribution

The application package contains `SecVerse.exe` and its `_internal` runtime directory, including the LiteRT-LM and DirectX shader DLLs. It occupies 4.64 GiB. Keep both items together and supply the locally provisioned model directory. All 25 application modules and entry points checked in the rebuilt executable matched the source bytecode. A standalone CPU run verified the model hashes, generated Piper audio, scored the wake word and VAD, generated a constrained MedGemma plan, and transcribed with MedASR.

The rebuilt executable SHA-256 is `da2f8014f31c5e7b69c51ea7e2b6fc6dc535d71662a3d65bbbaeb8ca484568b3`. The one-click launcher started that executable and initialized a separate encrypted test database.

The rebuilt Windows package passed local asset and model smoke checks using CPU MedASR and GPU MedGemma. Its initial encounter run verified the procedure, recorded the dose replacement, closed the encounter, and passed export integrity and database recovery. MedASR transcribed the replacement approval as “cononfirm that entry.” The controller left the replacement pending and the trial scored six of seven checks. A repeat from `dist\SecVerse` transcribed the approval correctly and passed all seven checks, including confirmation of the replacement dose.

The separate 13-turn software demo passed all seven checks, including the confirmed correction, recorded negation, synthetic monitoring, and closed encounter. It produced a reviewed handover. All four export file hashes matched the authenticated audit. A source smoke trial using a separately generated synthetic voice sample failed to start its encounter, so generated-speech replay can vary.

## Reproduce

```powershell
& '.\Run Tests.bat' -q
& '.\Run Diagnostics.bat' --block-network --benchmark --output data\unified\diagnostics.json
.\.venv\Scripts\python.exe -m scripts.unified_eval --mode text --output data\unified\text.json
.\.venv\Scripts\python.exe -m scripts.unified_eval --mode tts --output data\unified\clean.json
.\.venv\Scripts\python.exe -m scripts.unified_eval --mode tts --snr-db 10 --output data\unified\noise10.json
.\.venv\Scripts\python.exe -m scripts.unified_eval --mode tts --snr-db 10 --noise-suppression --output data\unified\noise10-webrtc.json
.\.venv\Scripts\python.exe -m scripts.unified_eval --mode tts --case medication-volume --paced --output data\unified\paced.json
.\.venv\Scripts\python.exe -m scripts.phase3_audio_queue --output data\unified\audio-queue.json
.\.venv\Scripts\python.exe -m scripts.unified_perf --output data\unified\overlap.json
.\.venv\Scripts\python.exe -m scripts.record_phase2 --case bike-handover --output data\human\speaker-01
```

Run the standalone development build’s encounter check from the repository root.

```powershell
$env:SECVERSE_MODELS = (Resolve-Path models).Path
Start-Process -FilePath '.\dist\SecVerse\SecVerse.exe' -ArgumentList '--self-test', 'data\unified\package-check.json', '--self-test-encounter' -Wait
```

Model paths, source revisions, runtime pins, and SHA-256 values are in the [local asset manifest](../config/models.json). The models are provisioned separately according to their terms. The current decoding path uses greedy CTC. The optional KenLM file remains inventoried for later Windows decoder qualification.

Machine-readable reports from this workstation are under `data/unified/`. They include the `release-*.json` corpus runs, `paced.json`, `audio-queue.json`, `diagnostics.json`, `overlap.json`, and the packaged CPU and encounter checks. The software demo log and reviewed export are under `data/unified/release-demo*`.
