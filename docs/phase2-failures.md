# Phase II failure analysis

The baseline for this phase is `c59ec54`. Before changing the parser, the baseline passed 16 unit tests, the offline model diagnostics, and the 20-utterance synthetic demonstration. The nine-utterance evaluation reproduced different errors from the original report because Piper resynthesized its inputs. The clean pass measured 6.15% WER, 66.7% lexical findings F1, and 66.7% lexical procedure F1. The larger comparison uses identical saved WAVs across both revisions.

| Baseline evidence | Raw and postprocessed behavior | Cause and handling |
| --- | --- | --- |
| “A dressing was applied at 16:20.” → “Addressing was applied at 16.20.” | The procedure model emitted date-related spans without a procedure name. The record stored the misheard sentence verbatim. The clean reference also produced no trained procedure name. | ASR substitution plus a model coverage gap. Exact “dressing” can support a procedure when the action is stated. “Addressing” remains verbatim and needs readback. |
| “The team planned a cervical collar but has not placed it.” → unchanged | The procedure model emitted `PROCEDURE_NAME=cervical collar`. Phase I then split off “has not placed it” as a separate negated observation. | A continuation of the same assertion was treated as an independent observation. Phase II keeps the status qualifier with the planned intervention. |
| “Five minutes later the patient reports nausea.” → “Five minutes later the patient reports Nosella.” | The reference transcript produced `DISEASE=nausea`. The ASR version yielded `DISEASE=Nosella` and a procedure name over the same token. | ASR substitution and disagreement across model types. SecVerse retains the transcript, suppresses an unsupported procedure interpretation, and requires review of the proposed finding. |
| “No chest pain and reports dizziness.” → unchanged | The findings model emitted spans for “No chest pain,” “reports,” and “dizziness.” The procedure model proposed names for “chest” and “dizziness.” | Phase I applied a single clause-level negation. Phase II splits the new reporting cue, and the verb “reports” remains model evidence without becoming its own finding. |
| “Aspirin and morphine were administered” → unchanged | WordPiece aggregation produced `DRUG_NAME=aspirin and` alongside `DRUG_NAME=morphine`. | An adjacent coordinator leaked into the drug span. The lexical coordinator is now excluded from the primary entity while the raw span is retained. A shared dose is left unassigned. |
| “Aspirin 2 mg was given…” → “Aspirin 2-Mg was given…” | The medication labels survived transcription. The initial parser missed both doses in similarly formatted coordinated statements. | The evidence parser accepted a space between value and unit. It now also accepts a hyphenated written separator. The exact transcript stays available. |
| “The pain is getting worse.” → unchanged | The findings model returned a generic “pain” span. No new anatomical qualifier was spoken. | Phase II can reassess a unique preceding pain finding. Multiple plausible sites leave an unresolved verbatim statement. |

## Remaining clean-audio misses

- Whisper produced “ondincetron” for “ondansetron” in `medication-04`. The medication model proposed that transcript spelling. The evaluator treats it as a wrong drug name. The scripted next turn confirms the entry without evaluating the readback, so this case illustrates why confirmation alone cannot detect transcription errors.
- In `coordinated-medications-09`, Whisper rendered “by mouth” as “by Melf.” The first medication had a dose but lacked a route, while the second kept its explicitly stated intravenous route.
- In the scores-and-glucose scenarios, Whisper repeatedly rendered “pain score” as “Payne's score.” These turns stayed as verbatim observations. It rendered “mg/dL” as “mg slash DL” or other variants. The glucose value survived while the unit remained missing.
- Exact unit scoring counts differences such as “mm Hg” versus “mmHg” and “out of 15” versus “out of fifteen.” A future normalized unit metric can credit only these meaning-preserving forms while keeping the strict metric alongside it.

A follow-up comparison can test human-confirmed readbacks, explicit re-dictation for uncertain drug and unit fields, and domain phrase hints with the current Whisper model. Ambiguous medication identity should still require an explicit spoken choice.

The word-level tokenizer files for the three Transformer models use BERT WordPiece with a 512-token model window. The spaCy model emits entities for findings, status, course, severity, anatomy, and laterality. The local trace command emits the unaggregated BIO predictions for the three Transformer pipelines, the native spaCy spans, the aggregated predictions, and the resulting clinical events. The full evaluation JSON retains the source text, ASR hypothesis, aggregated model spans, expected events, and recorded draft events on each scored turn.

```powershell
.\.venv\Scripts\python.exe -m scripts.trace_clinical 'A dressing was applied at 16:20.' 'Addressing was applied at 16.20.' 'Five minutes later the patient reports Nosella.' --output data\phase2\clinical-traces.json
```
