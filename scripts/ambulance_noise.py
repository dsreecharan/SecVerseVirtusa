"""Synthetic ambulance, field, wind/air, siren, and cabin disturbance generators for testing and training."""
from __future__ import annotations

import math

import numpy as np
from scipy.signal import butter, lfilter

from app.audio.models import RATE


def siren_wail(length: int, rng: np.random.Generator, *, yelp: bool = False) -> np.ndarray:
    """Generate realistic two-tone wail/yelp ambulance siren waveform (550-1550 Hz sweep)."""
    t = np.arange(length, dtype=np.float32) / RATE
    sweep_hz = float(rng.uniform(2.2, 3.8)) if yelp else float(rng.uniform(0.28, 0.55))
    center_hz = float(rng.uniform(820.0, 1020.0))
    span_hz = float(rng.uniform(280.0, 420.0))
    phase_offset = float(rng.uniform(0.0, 2 * math.pi))
    inst_freq = center_hz + span_hz * np.sin(2.0 * math.pi * sweep_hz * t + phase_offset)
    phase = 2.0 * math.pi * np.cumsum(inst_freq) / RATE
    wave = np.sin(phase) + 0.35 * np.sin(2.0 * phase) + 0.15 * np.sin(3.0 * phase)
    std = float(np.std(wave)) or 1.0
    return (wave / std).astype(np.float32)


def wind_air_blast(length: int, rng: np.random.Generator) -> np.ndarray:
    """Generate sub-bass wind/air turbulence & HVAC blower noise."""
    b_low, a_low = butter(2, 220.0 / (RATE * 0.5), btype="lowpass")
    raw = rng.normal(0.0, 1.0, size=length).astype(np.float32)
    low = lfilter(b_low, a_low, raw).astype(np.float32)
    t = np.arange(length, dtype=np.float32) / RATE
    gust = 0.55 + 0.45 * np.sin(2.0 * math.pi * float(rng.uniform(0.6, 1.8)) * t + float(rng.uniform(0, 6.28)))
    wind = low * gust + 0.12 * raw
    std = float(np.std(wind)) or 1.0
    return (wind / std).astype(np.float32)


def diesel_cabin_noise(length: int, rng: np.random.Generator) -> np.ndarray:
    """Generate ambulance diesel engine + road rumble + pink cabin ambient noise."""
    t = np.arange(length, dtype=np.float32) / RATE
    f0 = float(rng.uniform(58.0, 88.0))
    engine = (0.7 * np.sin(2.0 * math.pi * f0 * t)
              + 0.45 * np.sin(2.0 * math.pi * (2.0 * f0) * t)
              + 0.25 * np.sin(2.0 * math.pi * (3.0 * f0) * t))
    b_pink, a_pink = butter(1, 0.15)
    pink = lfilter(b_pink, a_pink, rng.normal(0.0, 1.0, size=length).astype(np.float32))
    cabin = engine + 0.85 * pink
    std = float(np.std(cabin)) or 1.0
    return (cabin / std).astype(np.float32)


def mix_at_snr(speech_pcm: np.ndarray, noise_norm: np.ndarray, snr_db: float,
               *, speech_rms: float = 2400.0) -> np.ndarray:
    """Mix clean int16 speech with normalized noise waveform at target SNR (dB)."""
    speech_f = speech_pcm.astype(np.float32)
    cur_rms = float(np.sqrt(np.mean(speech_f ** 2))) or 1.0
    speech_f = speech_f * (speech_rms / cur_rms)
    if len(noise_norm) < len(speech_f):
        reps = int(math.ceil(len(speech_f) / max(1, len(noise_norm))))
        noise_norm = np.tile(noise_norm, reps)
    noise_slice = noise_norm[:len(speech_f)].astype(np.float32)
    n_rms = float(np.sqrt(np.mean(noise_slice ** 2))) or 1.0
    noise_target = speech_rms / (10.0 ** (snr_db / 20.0))
    mixed = speech_f + noise_slice * (noise_target / n_rms)
    return np.clip(mixed, -32768.0, 32767.0).astype(np.int16)
