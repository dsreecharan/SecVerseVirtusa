from dataclasses import replace

from app.audio.capture import Frame
from app.audio.models import RATE


class MicrophoneProcessing:
    def __init__(self):
        from pywebrtc_audio import AudioProcessor

        self.processor = AudioProcessor(sample_rate=RATE, num_channels=1, noise_suppression=True,
                                        high_pass_filter=True)

    def process(self, frame: Frame) -> Frame:
        # WebRTC consumes 10 ms blocks. The Windows stream usually delivers 80 ms.
        if frame.pcm.size % (RATE // 100):
            return frame
        return replace(frame, pcm=self.processor.process(frame.pcm))

    def reset(self) -> None:
        self.processor.reset()
