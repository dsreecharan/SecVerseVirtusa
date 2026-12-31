from dataclasses import replace

import numpy as np
from scipy.signal import butter, sosfilt, sosfilt_zi

from app.audio.capture import Frame
from app.audio.models import RATE


class MicrophoneProcessing:
    def __init__(self):
        from pywebrtc_audio import AudioProcessor

        self._hpf_sos = butter(2, 140.0, btype="highpass", fs=RATE, output="sos")
        self._hpf_zi = sosfilt_zi(self._hpf_sos) * 0.0
        self.processor = AudioProcessor(sample_rate=RATE, num_channels=1, noise_suppression=True,
                                        high_pass_filter=True)

    def process(self, frame: Frame) -> Frame:
        filtered, self._hpf_zi = sosfilt(self._hpf_sos, frame.pcm.astype(np.float32), zi=self._hpf_zi)
        clean_pcm = np.clip(filtered, -32768.0, 32767.0).astype(np.int16)
        # WebRTC consumes 10 ms blocks. The Windows stream usually delivers 80 ms.
        if clean_pcm.size % (RATE // 100):
            return replace(frame, pcm=clean_pcm)
        return replace(frame, pcm=self.processor.process(clean_pcm))

    def reset(self) -> None:
        self._hpf_zi = sosfilt_zi(self._hpf_sos) * 0.0
        self.processor.reset()
