# Synthetic ambulance demonstration

Start SecVerse on the qualified Windows workstation. Check that the overview reports all four clinical models ready, the Voice panel shows a live microphone input level, and the configured speaker can play voice responses.

| Step | Say | Observe |
| --- | --- | --- |
| 1 | “Hey Jarvis, start a new encounter.” | The overview shows a synthetic patient and an open encounter. |
| 2 | “The patient reports left shoulder pain.” | SecVerse reads back a draft finding. Say “confirm that entry.” If it found several entries, ask it to read them back first. |
| 3 | “Connect simulator.” | The Simulated monitor shows labeled device samples and their timestamps. |
| 4 | “Aspirin was administered by mouth.” | The draft entry has an explicitly unresolved dose. This is a fictional documentation example. |
| 5 | “Correction, the dose was 50 milligrams.” | The corrected version remains pending until you say “confirm that entry.” |
| 6 | “At 14:10, a splint was applied.” | The timeline preserves the stated time. Review and confirm the entry. |
| 7 | “Five minutes later, the patient says breathing is easier.” | The observation captures the reported change. If the preceding stated time is available, the record links the chronology. |
| 8 | “No chest pain.” | The timeline retains the negation. |
| 9 | “Close encounter.” Then “confirm close.” | Reports presents the one-page PDF, complete JSON, and FHIR-lite export. Pending entries result in a draft handover. |

Wake-word listening resumes after a short follow-up window. If the microphone is disconnected, reconnect it or choose another input in Settings. For repeatable judging or a hardware fallback, this command synthesizes and stores the audio fixtures, segments them with Silero, and runs them through the same Whisper and clinical pipeline.

```powershell
.\.venv\Scripts\python.exe -m scripts.demo --block-network --output data\competition-demo
```

The repeatable run uses recorded synthetic input after activation. Use the live demonstration to evaluate the actual microphone, wake phrase, and audible responses.
