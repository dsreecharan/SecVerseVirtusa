# Synthetic ambulance demonstration

Start SecVerse on the qualified Windows workstation. Check that the overview reports all four clinical models ready, the Voice panel shows a live microphone input level, and the configured speaker can play voice responses.

```powershell
& '.\Run SecVerse.bat' --simulator-scenario changing-readings
```

| Step | Say | Observe |
| --- | --- | --- |
| 1 | “Hey Jarvis, start a patient record.” | The overview opens a synthetic encounter. |
| 2 | “Patient age is 44 years.” Then “Patient name is Jordan Vale.” Then “Incident, patient fell from a bicycle.” Then “No known allergies.” | Confirm each entry after the readback. The report uses the verified demographics, incident, and allergy statement. |
| 3 | “Enable the simulator.” | The monitor shows labeled synthetic measurements. The changing trajectory includes one unavailable oxygen-saturation reading. |
| 4 | “Patient reports severe pain in the left shoulder and mild pain in the right wrist.” | Say “Read back pending entries,” then confirm each finding. Both sides and severities appear in the timeline. |
| 5 | “At fourteen ten, a splint was applied to the right wrist.” | Confirm the procedure. The timeline shows the stated clock time and site. |
| 6 | “At fourteen twelve, aspirin was administered by mouth.” | The synthetic medication entry prompts for its missing dose. |
| 7 | “Correction, the dose was fifty milligrams.” | Confirm the revised entry. The evidence inspector shows the source, and the earlier version remains in the record. |
| 8 | “The left shoulder pain is getting worse.” Then “Five minutes after the previous intervention, the patient reported dizziness.” | Confirm each after readback. The app records a reassessment and a relative time of 14:17 when the preceding anchor is available. |
| 9 | “The responder reported a suspected adverse reaction with dizziness after aspirin.” Then “Leave that pending.” | The wording and uncertainty stay in the record as a deferred item. |
| 10 | “Heart rate is 102 beats per minute.” Then “Disable the simulator.” | Confirm the dictated measurement. The monitor and spoken measurements have distinct provenance. |
| 11 | “Read back pending entries.” Then “Give me the patient summary.” Then “Finish the encounter.” After the closure prompt, say “Confirm close.” | The report shows a draft one-page A4 summary, detailed supplement, complete JSON, and FHIR-lite export. |

During an active encounter the assistant keeps listening through inference. Wait for the listening indicator after it speaks. The microphone is paused during playback, and wake-word standby resumes after the idle window. Say “pause documentation” to suspend capture, then use the wake phrase and say “resume documentation” when ready. If capture is interrupted, repeat the affected utterance as prompted.

The repeatable demonstration uses Piper-generated WAV input, real wake-word detection, Silero segmentation, Whisper transcription, the existing clinical models, spoken-response synthesis, and the encrypted encounter store. It blocks Python networking and verifies the export.

```powershell
.\.venv\Scripts\python.exe -m scripts.demo_phase2 --v1 --output data\phase3\competition-demo
```

If SecVerse missed a statement, wait for the listening indicator and repeat it. If a correction points to the wrong entry, reject the draft, ask for a readback, and correct the selected entry. If a live microphone is unavailable, use the synthetic backup with the same offline models. [Human recording guide](phase2-evaluation.md#record-team-speech)

## Run the packaged app

Keep the executable and its `_internal` directory together. The package uses the separately provisioned model tree. Build and launch it with the following commands.

```powershell
& '.\Package SecVerse.bat'
$env:SECVERSE_MODELS = (Resolve-Path models).Path
.\dist\SecVerse\SecVerse.exe --simulator-scenario changing-readings
```
