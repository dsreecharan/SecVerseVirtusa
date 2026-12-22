# Unified SecVerse demo

Launch the desktop with `Run SecVerse.bat`. Wait for **Offline ready**. The default wake model listens for **“Hey Jarvis.”** Use **Listen now** on **Overview** or **Voice assistant** to open a session manually. The microphone is gated during the assistant’s reply. Wait for the listening indicator before confirming a readback, or use **Stop reply** to interrupt playback.

| Step | Example synthetic dialogue | What to check |
| --- | --- | --- |
| Start | “Please open a fresh patient chart.” | A new encounter opens. |
| Document | “The patient reports severe pain in the left shoulder.” | The timeline shows a pending finding and the narration timestamp under **Clinical time**. |
| Correct | “Correction, the pain was in the right shoulder.” | The revised entry remains pending alongside its original evidence. |
| Verify | “Confirm.” | The delivered replacement is confirmed. |
| Retrieve | “What findings have we confirmed?” | The answer comes from the current encounter. |
| Handover | “Prepare the handover.” | **Handover** previews the generated report and its supplement when available. |
| Close | “Finish the encounter.” After the closure prompt finishes playing, say “Confirm close.” | SecVerse closes the encounter and generates the handover. |

If transcription is unclear, wait for listening and repeat the specific detail. Use **Clinical timeline** to inspect the original ASR transcript and correction history. Open **Vitals** to connect the simulated monitor or view documented readings. Corrections and separate observations work best as separate turns.

Say **“Confirm all entries”** to approve the complete pending or deferred entries in the active encounter. If an entry still needs a readback, SecVerse reads the batch aloud. Wait for listening, then repeat the command. Entries with missing details or conflicting revisions remain available for review.

SecVerse sets the encounter start from the spoken opening request. When you document a current observation or action, **Clinical time** defaults to the moment SecVerse first detected your speech. The app labels this as narration time and uses the computer’s local time. The handover uses UTC. A stated event time takes precedence, and unresolved historical times stay unresolved.

To correct an entry by hand, select it in **Clinical timeline**, click **Edit entry**, and review the corrected statement and clinical time before saving. For a misheard medicine, enter the exact name in **Corrected medication name**. You can also say **“Correction, the medication name was ...”** and review its readback. If several entries could match, select the intended entry in the timeline. The correction preserves the recorded dose, route and time, and incomplete entries still require review. For an earlier encounter, select it in **Encounter history** and click **Open clinical entries**. SecVerse stores each correction as a revision with its original evidence. Drafts remain available for voice confirmation, and a new handover includes the saved edit.

To remove a clinical entry from an active or saved encounter, select it in **Clinical timeline**, choose **Delete entry**, and confirm. The entry disappears from the working record and regenerated handover. The audit keeps the deletion and prior evidence. Previously exported copies remain on disk.

In **Vitals**, use **Connect simulator** to preview synthetic readings before opening an encounter. Preview samples are never saved. Connect it during an active encounter to include subsequent simulated samples in that encounter.

The spoken patient summary and handover group confirmed administrations and completed procedures from the entire encounter. The handover highlights medication names, recorded doses and routes, and procedure names near the top. **Interventions to verify** flags entries that still need review. If the one-page handover runs out of space, open **Supplement** for the complete lists. Generate a new handover after saving a correction to include the revised entry.

When SecVerse hears an administration with a dose and an unrecognized name, it keeps the dose and any stated route in a medication draft. A spelling suggestion needs an explicit name correction before confirmation. A medication name and dose mentioned without a statement that it was given remain unresolved.

Run the software replay from the repository root. It sends speech through the local models and uses the same explicit control as the desktop simulator button to add synthetic measurements. Use a fresh output directory for a new run.

```powershell
.\.venv\Scripts\python.exe -m scripts.demo --block-network --output data\unified-demo
.\.venv\Scripts\python.exe -m scripts.unified_eval --mode tts --output data\unified\clean.json
```

The old diagnostic and demo commands are reproducible from the previous release checkout at `4c93a0b` with its original dependencies and model assets. [Windows V1.0 baseline](phase3-qualification.md)
