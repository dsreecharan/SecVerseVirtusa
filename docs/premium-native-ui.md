# SecVerse Edge native desktop

The Windows launcher opens the desktop workspace. **Overview** keeps voice status, encounter timing, vitals and pending confirmations in one view. **Clinical timeline** shows the clinical time, verification status, source transcript and correction trail for each entry. **Vitals** provides separate views for documented readings and the simulated monitor. **Handover** previews the printable one-page report and supplement, and provides access to printing and both JSON exports.

The voice display follows actual worker states. The microphone waveform uses captured input levels. The speaker waveform uses the audio played through the selected output. Clinical review and confirmation continue through the spoken readback. **Settings** provides input and output selection, dark and light themes, and reduced motion.

## Desktop architecture

SecVerse uses Qt Widgets with native Windows window chrome, Qt’s high-DPI scaling and resolution-independent Lucide icons. Qt Quick offers GPU-accelerated scene rendering. The Qt Widgets shell retains existing desktop and accessibility integrations, while the waveform and timeline paint only their visible content. Page fades and measured-value emphasis use short, opt-out animations. [Qt interface comparison](https://doc.qt.io/qt-6/topics-ui.html) · [Qt high-DPI behavior](https://doc.qt.io/qt-6/highdpi.html) · [Lucide license](https://lucide.dev/license)

The existing audio and inference worker supplies states and records to the desktop through Qt signals. PDF rendering and printing run in a single background document queue. The clinical record, report generation and export verification continue through the existing storage and reporting APIs.

## Windows verification

| Check | Result |
| --- | --- |
| Automated suite | 121 passed |
| Offline synthetic audio replay | 13 turns, seven checks passed, reviewed handover generated |
| Live-style audio queue replay | Seven checks passed, including spoken approval, playback gating, and the overflow and disconnection audit |
| Native speaker playback | Selected WASAPI output completed playback and produced 36 audio level samples |
| Desktop and high DPI | All eight pages captured in both themes at 100% and at 150% scaling in a 980 × 680 logical window |
| Handover and supplement | Both previewed and passed background virtual printing with the original page counts |
| Packaged Windows encounter | The one-click launcher opened the installed build. All seven encounter checks passed, including confirmed correction, closure, export integrity, and database recovery. |

A desktop run used CPU MedASR and GPU MedGemma for six synthetic audio turns while changing pages every 240 ms. A precise 16 ms UI timer recorded a 16.01 ms median interval, a 16.61 ms 95th percentile and one 135.49 ms gap during inference. These figures measure main-thread timer responsiveness. Process RSS peaked at 2,720 MiB during the run. With the model worker stopped, the previous shell used 107.4 MiB RSS and the new shell used 115.9 MiB RSS in the same offscreen setup.

The timing run misheard the request to finish the encounter, so the automatic flow left the chart open. The 13-turn replay completed its separate synthetic encounter and confirmed its correction. Recorded synthetic audio, stepped playback and on-device speaker checks cover the exercised workflow. Real-world noise and accent coverage remain as reported in the existing qualification. [Unified model qualification](unified-qualification.md)
