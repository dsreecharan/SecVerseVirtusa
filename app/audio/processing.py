from dataclasses import replace

import numpy as np
from scipy.signal import butter, sosfilt, sosfilt_zi

from app.audio.capture import Frame
from app.audio.models import RATE


class MicrophoneProcessing:
    def __init__(self):
        from pywebrtc_audio import AudioProcessor

        self._hpf_sos = butter(2, 85.0, btype="highpass", fs=RATE, output="sos")
        self._hpf_zi = sosfilt_zi(self._hpf_sos) * 0.0
        self.processor = AudioProcessor(
            sample_rate=RATE,
            num_channels=1,
            noise_suppression=True,
            high_pass_filter=False,
            ns_level=1,
        )
        self.aec_processor = AudioProcessor(
            sample_rate=RATE,
            num_channels=1,
            echo_cancellation=True,
            noise_suppression=True,
            high_pass_filter=False,
            ns_level=1,
            stream_delay_ms=40,
        )

    def process(self, frame: Frame, far: np.ndarray | None = None) -> Frame:
        filtered, self._hpf_zi = sosfilt(self._hpf_sos, frame.pcm.astype(np.float32), zi=self._hpf_zi)
        clean_pcm = np.clip(filtered, -32768.0, 32767.0).astype(np.int16)
        # WebRTC consumes 10 ms blocks. The Windows stream usually delivers 80 ms.
        if clean_pcm.size % (RATE // 100):
            return replace(frame, pcm=clean_pcm)
        if far is not None and far.size > 0:
            far_arr = np.asarray(far, dtype=np.int16).reshape(-1)
            if far_arr.size > clean_pcm.size:
                far_arr = far_arr[-clean_pcm.size:]
            elif far_arr.size < clean_pcm.size:
                far_arr = np.pad(far_arr, (clean_pcm.size - far_arr.size, 0))
            return replace(frame, pcm=self.aec_processor.process(clean_pcm, far_arr))
        return replace(frame, pcm=self.processor.process(clean_pcm))

    def reset(self) -> None:
        self._hpf_zi = sosfilt_zi(self._hpf_sos) * 0.0
        self.processor.reset()
        self.aec_processor.reset()
