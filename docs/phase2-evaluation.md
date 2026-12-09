# Phase II evaluation

## Dataset and comparison

The frozen [held-out corpus](../demo/phase2-heldout.jsonl) contains 108 synthetic encounters, 252 turns, and 12 scenario families. Each family uses nine controlled variants. The families cover intervention timing, coordinated and ambiguous medications, spoken patient context, scoped assertions, paired anatomy, vitals, midnight rollover, corrections, and reassessment. The fixture commit is `d87d0e7`. The earlier [nine-item corpus](../demo/evaluation.json) remains a diagnostic and development set. [Safety regression tests](../tests/test_phase2.py) use separate adversarial examples.

The text pass feeds each reference statement to the same four clinical models and encounter engine. The audio pass adds local Piper speech and Whisper on the RTX 5050. Reuse the same recording directory across revisions so both receive the same waveforms. The corpus uses generated statements and one synthetic voice, so scores describe these fixtures. The test for mixed assertions and clinical provenance is separate from the audio evaluation.

The release comparison includes clean-audio accuracy, reference-text results, peak memory, and latency. [Phase II results](progress.md#phase-ii-before-and-after)

```powershell
.\.venv\Scripts\python.exe -m scripts.phase2_eval --mode text --output data\phase2\phase2-text.json
.\.venv\Scripts\python.exe -m scripts.phase2_eval --mode tts --output data\phase2\phase2-tts.json
.\.venv\Scripts\python.exe -m scripts.phase2_eval --mode tts --snr-db 10 --output data\phase2\phase2-noise.json
.\.venv\Scripts\python.exe -m scripts.phase2_latency --output data\phase2\paced-latency.json
```

To reproduce Phase I, extract an archive of `c59ec54` to a separate directory and copy the evaluator there. Launch from the extracted source directory with this project's Python interpreter. Point `SECVERSE_MODELS` at the provisioned local model tree. Pass the same absolute `--manifest` and `--audio-dir` to both runs. The evaluator creates its own temporary encrypted store.

## Scoring policy

- Raw WER compares case-folded word tokens. Normalized WER additionally folds numeric clock punctuation, the full word “milligrams,” and the ASR token “readback.” It keeps different values and negation words distinct.
- Lexical entity scores require the same event type and label after case folding and whitespace normalization. Semantic scores use only the listed procedure aliases. They preserve medication names, anatomy and laterality, measured values, and assertions.
- Fields score against independently annotated outcomes. Missing entities count as missed fields. Term error is the missing rate for annotated clinical labels or supplied term references. Procedure terminology can incur a lexical miss when the wording is a valid alias.
- Task completion requires the expected intents, entities, and annotated fields throughout a conversation. A correction only succeeds if the expected replacement is explicitly confirmed by the end. The unsupported-assertion proxy counts unmatched affirmative structured entries and affirmative values or statuses that conflict with the annotation. Verbatim evidence remains available for human review.
- Route latency measures local transcription when present, clinical processing, and persistence. It starts with an available utterance. The paced script feeds synthetic samples in real time and measures from Silero's final voiced frame through reply synthesis. The live interface also displays speech-end timing. RAM is peak process working set. VRAM is total GPU usage sampled by `nvidia-smi`.

## Record team speech

Use volunteer Indian English speakers reading the exact synthetic lines. Assign each speaker a pseudonymous code, keep recordings local, and log device type, microphone distance, room conditions, and whether the recording includes noise. Keep consent and identity records separate. Record the same selected cases across speakers when feasible. For realistic transport noise, use a recording whose license permits evaluation and exclude intelligible background conversations. Keep clean, licensed-noise, and artificial-noise results separate.

```powershell
.\.venv\Scripts\python.exe -m scripts.record_phase2 --list-microphones
.\.venv\Scripts\python.exe -m scripts.record_phase2 --case paired-findings-01 --case time-correction-01 --output data\human\speaker-01
.\.venv\Scripts\python.exe -m scripts.phase2_eval --mode human --manifest data\human\speaker-01\cases.jsonl --audio-dir data\human\speaker-01 --output data\human\speaker-01-results.json
```

The recorder saves mono 16-bit 16 kHz WAV files and the selected case manifest. Stop after each displayed line and confirm that it is audible before evaluating. Human measurements require these recordings. Synthetic audio and ordinary microphone-device checks remain separate evidence.

For a licensed recording of the ambulance cabin, first confirm that it contains no identifiable speech. Supply a mono 16 kHz PCM16 WAV longer than the longest speech clip and pass `--noise-wav`, `--noise-source` with the source and license, and `--snr-db`. The evaluator mixes a reproducible segment for each turn and records the file hash. Keep recorded-noise results in their own output file.
