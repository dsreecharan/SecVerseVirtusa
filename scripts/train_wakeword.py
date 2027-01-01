from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import math
import os
import random
import subprocess
import tempfile
import wave
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
from huggingface_hub import hf_hub_download
from openwakeword.model import Model as OWWModel
from openwakeword.utils import AudioFeatures
from piper_tts import PiperVoice, SynthesisConfig
from scipy.signal import butter, lfilter, resample_poly

from app.audio.capture import Capture
from app.audio.models import RATE
from app.settings import Settings
from scripts.ambulance_noise import (
    diesel_cabin_noise,
    indian_traffic_horn_noise,
    monsoon_rain_wind_noise,
    siren_wail,
    wind_air_blast,
)

CLIP_SAMPLES = RATE * 2  # 32,000 samples -> exactly 16 x 96 openWakeWord embedding frames.

POSITIVE_PHRASES = (
    "Hey SecVerse",
    "Hey, SecVerse",
    "Hey Sec Verse",
    "Hey Secverse",
    "Hey Sekhverse",
    "Hey Sickverse",
    "Hey Sec-verse",
    "Hey Techverse",
)

HARD_NEGATIVE_PHRASES = (
    "Hey",
    "Hey there",
    "Hey doctor",
    "Hey nurse",
    "Hey paramedic",
    "Hey Jarvis",
    "Hey Siri",
    "Hey Google",
    "Sec",
    "Second",
    "Second dose",
    "Second verse",
    "First",
    "Verse",
    "Severe",
    "Severe chest pain",
    "Several minutes",
    "Emergency services arrived",
    "Emergency services notified",
    "Emergency services",
    "Service arrived",
    "Adverse reaction",
    "Reverse shock",
    "Observe the patient",
    "Preserve airway",
    "Worst pain",
    "Patient reports chest pain",
    "Oxygen was started",
    "Blood pressure was 120 over 80",
    "Heart rate was 102 beats per minute",
    "Aspirin 300 milligrams was given orally",
    "Start a new encounter",
    "Close encounter",
    "Confirm",
    "Confirm close",
    "Skip this clarification",
    "Patient summary",
    "Yes, that is correct",
    "The patient fell from a bicycle",
    "At fourteen ten, a splint was applied",
    "There is no chest pain",
    "Six percent",
    "Sixty four",
    "Check the vitals",
    "Safe transfer",
    "Section two",
    "Correct the entry",
    "Correct the last entry",
    "Fix that entry",
    "Epinephrine one milligram pushed intravenously",
    "Aspirin three hundred twenty five milligrams pushed",
    "Naloxone two milligrams pushed intranasally",
    "Tourniquet applied to left leg",
    "Needle decompression performed",
    "IO access established",
    "Blood pressure ninety over sixty",
    "Twelve lead ECG performed",
    "Patient is unresponsive",
)

VOICE_REPOS = (
    ("en/en_GB/vctk/medium/en_GB-vctk-medium.onnx", 109),
    ("en/en_US/arctic/medium/en_US-arctic-medium.onnx", 18),
    ("en/en_US/hfc_male/medium/en_US-hfc_male-medium.onnx", 1),
    ("en/en_US/hfc_female/medium/en_US-hfc_female-medium.onnx", 1),
)


class HeySecVerseNet(nn.Module):
    """Lightweight BiGRU + Residual MLP wake-word classifier matching openWakeWord [1, 16, 96]."""

    def __init__(self, hidden: int = 64):
        super().__init__()
        self.norm = nn.LayerNorm(96)
        self.gru = nn.GRU(96, hidden, num_layers=1, batch_first=True, bidirectional=True)
        self.head = nn.Sequential(
            nn.Linear(hidden * 4 + 96, 128),
            nn.LayerNorm(128),
            nn.GELU(),
            nn.Dropout(0.25),
            nn.Linear(128, 64),
            nn.GELU(),
            nn.Dropout(0.15),
            nn.Linear(64, 1),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        z = self.norm(x)
        seq, _ = self.gru(z)
        mean_pool = seq.mean(dim=1)
        last_steps = seq[:, -1, :]
        last_emb = z[:, -1, :]
        feat = torch.cat((mean_pool, last_steps, last_emb), dim=1)
        return self.head(feat)


class ExportWrapper(nn.Module):
    def __init__(self, backbone: HeySecVerseNet):
        super().__init__()
        self.backbone = backbone

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return torch.sigmoid(self.backbone(x))


def resample_to_16k(pcm: np.ndarray, src_rate: int) -> np.ndarray:
    if src_rate == RATE:
        return pcm.astype(np.int16)
    g = math.gcd(src_rate, RATE)
    out = resample_poly(pcm.astype(np.float32), RATE // g, src_rate // g)
    return np.clip(out, -32768, 32767).astype(np.int16)


def synthesize_piper(voice: PiperVoice, text: str, speaker_id: int | None, length_scale: float, noise_scale: float) -> np.ndarray:
    buf = io.BytesIO()
    cfg = SynthesisConfig(
        speaker_id=speaker_id,
        length_scale=length_scale,
        noise_scale=noise_scale,
        noise_w_scale=0.8,
        normalize_audio=True,
    )
    with wave.open(buf, "wb") as wav:
        voice.synthesize_wav(text, wav, syn_config=cfg)
    buf.seek(0)
    with wave.open(buf, "rb") as wav:
        rate = wav.getframerate()
        pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
    return resample_to_16k(pcm, rate)


def synthesize_sapi(phrases: tuple[str, ...]) -> list[tuple[str, str, np.ndarray]]:
    """Synthesize samples using Windows built-in Male (David) and Female (Zira) voices."""
    results: list[tuple[str, str, np.ndarray]] = []
    with tempfile.TemporaryDirectory(prefix="sapi-wake-") as tmp:
        items = []
        ps_lines = ["Add-Type -AssemblyName System.Speech"]
        for vname, gender in (("Microsoft David Desktop", "male"), ("Microsoft Zira Desktop", "female")):
            for rate_val in (-2, 0, 2):
                for idx, phrase in enumerate(phrases):
                    wav_path = Path(tmp) / f"{gender}_{rate_val}_{idx}.wav"
                    items.append((f"sapi:{gender}:{rate_val}", phrase, wav_path))
                    ps_lines.append(
                        f"$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                        f"try {{ $s.SelectVoice('{vname}'); $s.Rate = {rate_val}; "
                        f"$s.SetOutputToWaveFile('{wav_path}'); $s.Speak('{phrase}'); $s.Dispose() }} catch {{}}"
                    )
        script = "\n".join(ps_lines)
        enc = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        try:
            subprocess.run(["powershell", "-NoProfile", "-EncodedCommand", enc], check=False, timeout=90)
        except Exception:
            return results
        for spk, phrase, wav_path in items:
            if wav_path.is_file() and wav_path.stat().st_size > 44:
                with wave.open(str(wav_path), "rb") as w:
                    rate = w.getframerate()
                    ch = w.getnchannels()
                    pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
                    if ch > 1:
                        pcm = pcm[::ch]
                results.append((spk, phrase, resample_to_16k(pcm, rate)))
    return results


def pitch_tempo_shift(pcm: np.ndarray, factor: float) -> np.ndarray:
    """Shift pitch/formant slightly via resampling without external deps."""
    if abs(factor - 1.0) < 0.01 or len(pcm) < 400:
        return pcm
    n_out = max(400, int(round(len(pcm) / factor)))
    xp = np.linspace(0.0, len(pcm) - 1, num=len(pcm), dtype=np.float32)
    xq = np.linspace(0.0, len(pcm) - 1, num=n_out, dtype=np.float32)
    shifted = np.interp(xq, xp, pcm.astype(np.float32))
    return np.clip(shifted, -32768, 32767).astype(np.int16)


def pink_noise(rng: np.random.Generator, length: int) -> np.ndarray:
    b, a = butter(1, 0.15)
    white = rng.normal(0.0, 1.0, size=length).astype(np.float32)
    pink = lfilter(b, a, white).astype(np.float32)
    std = float(np.std(pink)) or 1.0
    return pink / std


def capture_room_noise(seconds: float = 2.0) -> list[np.ndarray]:
    chunks = []
    try:
        cap = Capture(None)
        import time
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            fr = cap.next(0.1)
            if fr is not None:
                chunks.append(fr.pcm)
        cap.close()
    except Exception:
        return []
    if not chunks:
        return []
    buf = np.concatenate(chunks)
    return [buf[i:i + CLIP_SAMPLES] for i in range(0, max(0, len(buf) - CLIP_SAMPLES + 1), RATE // 2)]


def make_clip(
    rng: np.random.Generator,
    speech: np.ndarray,
    *,
    align_end: bool,
    noise_pool: list[np.ndarray],
    prefix_clip: np.ndarray | None = None,
) -> np.ndarray:
    """Place speech cleanly in a 2.0s (32,000-sample) window with realistic level, offset, and noise."""
    speech_f = speech.astype(np.float32)
    rms = float(np.sqrt(np.mean(speech_f ** 2))) or 1.0
    target_rms = float(rng.uniform(450.0, 6200.0))
    speech_f *= target_rms / rms

    canvas = np.zeros(CLIP_SAMPLES, dtype=np.float32)
    if prefix_clip is not None and len(prefix_clip) > 800:
        pf = prefix_clip.astype(np.float32)
        prms = float(np.sqrt(np.mean(pf ** 2))) or 1.0
        pf *= float(rng.uniform(350.0, 3000.0)) / prms
        p_len = min(len(pf), int(CLIP_SAMPLES * 0.45))
        canvas[:p_len] += pf[-p_len:]

    if len(speech_f) >= CLIP_SAMPLES - 640:
        start = max(0, len(speech_f) - (CLIP_SAMPLES - 640))
        speech_f = speech_f[start:]

    if align_end:
        # Align speech end near sample 25,600..31,360 (inside the last 1..5 embedding steps of 32,000)
        end_pos = int(rng.integers(CLIP_SAMPLES - 6400, CLIP_SAMPLES - 320))
        start_pos = max(0, end_pos - len(speech_f))
    else:
        max_start = max(0, CLIP_SAMPLES - len(speech_f))
        start_pos = int(rng.integers(0, max_start + 1))

    end_actual = min(CLIP_SAMPLES, start_pos + len(speech_f))
    canvas[start_pos:end_actual] += speech_f[:end_actual - start_pos]

    # Add realistic background noise (room, ambulance siren, wind/air, diesel cabin, or colored noise)
    r = rng.random()
    if r < 0.25 and noise_pool:
        bg = noise_pool[int(rng.integers(0, len(noise_pool)))].astype(np.float32)
        bg_rms = float(np.sqrt(np.mean(bg ** 2))) or 1.0
        snr_db = float(rng.uniform(5.0, 24.0))
        noise_target = target_rms / (10.0 ** (snr_db / 20.0))
        canvas += bg * (noise_target / bg_rms)
    elif r < 0.45:
        siren = siren_wail(CLIP_SAMPLES, rng, yelp=(rng.random() < 0.45)) + 0.5 * diesel_cabin_noise(CLIP_SAMPLES, rng)
        s_rms = float(np.sqrt(np.mean(siren ** 2))) or 1.0
        snr_db = float(rng.uniform(4.0, 18.0))
        noise_target = target_rms / (10.0 ** (snr_db / 20.0))
        canvas += siren * (noise_target / s_rms)
    elif r < 0.65:
        wind = wind_air_blast(CLIP_SAMPLES, rng) + 0.4 * pink_noise(rng, CLIP_SAMPLES)
        w_rms = float(np.sqrt(np.mean(wind ** 2))) or 1.0
        snr_db = float(rng.uniform(4.0, 20.0))
        noise_target = target_rms / (10.0 ** (snr_db / 20.0))
        canvas += wind * (noise_target / w_rms)
    elif r < 0.90:
        n = pink_noise(rng, CLIP_SAMPLES) if rng.random() < 0.7 else rng.normal(0.0, 1.0, CLIP_SAMPLES).astype(np.float32)
        snr_db = float(rng.uniform(6.0, 28.0))
        noise_target = target_rms / (10.0 ** (snr_db / 20.0))
        canvas += n * noise_target

    return np.clip(canvas, -32768, 32767).astype(np.int16)


def load_indian_noise_tar(tar_path: Path | None, max_files: int = 50) -> list[np.ndarray]:
    if not tar_path or not tar_path.is_file():
        return []
    import tarfile

    clips: list[np.ndarray] = []
    with tarfile.open(tar_path) as tf:
        members = [m for m in tf.getmembers() if m.name.endswith(".wav")][:max_files]
        for member in members:
            raw = tf.extractfile(member).read()
            try:
                with wave.open(io.BytesIO(raw), "rb") as w:
                    rate = w.getframerate()
                    ch = w.getnchannels()
                    pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
                    if ch > 1:
                        pcm = pcm[::ch]
                res = resample_to_16k(pcm, rate)
                for off in range(0, max(1, len(res) - CLIP_SAMPLES + 1), RATE):
                    seg = res[off:off + CLIP_SAMPLES]
                    if len(seg) < CLIP_SAMPLES:
                        seg = np.pad(seg, (0, CLIP_SAMPLES - len(seg)))
                    clips.append(seg)
            except Exception:
                continue
    return clips


def download_training_voices(cache_dir: Path) -> list[tuple[str, PiperVoice, int]]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    loaded = []
    for rel_onnx, n_spk in VOICE_REPOS:
        onnx_path = hf_hub_download("rhasspy/piper-voices", rel_onnx, local_dir=cache_dir)
        hf_hub_download("rhasspy/piper-voices", rel_onnx + ".json", local_dir=cache_dir)
        loaded.append((Path(rel_onnx).stem, PiperVoice.load(onnx_path, config_path=onnx_path + ".json"), n_spk))
    en_in_rel = "en_IN-dataset=spicor-english-base=ljspeech-epochs=1089.onnx"
    en_in_onnx = hf_hub_download("navgurukul-ai-labs/text-to-speech-en-IN-piper", en_in_rel, local_dir=cache_dir)
    hf_hub_download("navgurukul-ai-labs/text-to-speech-en-IN-piper", en_in_rel + ".json", local_dir=cache_dir)
    loaded.append(("en_IN-spicor-medium", PiperVoice.load(en_in_onnx, config_path=en_in_onnx + ".json"), 1))
    return loaded


def build_dataset(settings: Settings, cache_dir: Path, capture_room: bool,
                  indian_noise_tar: Path | None = None) -> tuple[tuple[np.ndarray, np.ndarray], tuple[np.ndarray, np.ndarray]]:
    rng = np.random.default_rng(42)
    voices: list[tuple[str, PiperVoice, int]] = [
        ("en_US-lessac-medium", PiperVoice.load(
            str(settings.asset("tts/en/en_US/lessac/medium/en_US-lessac-medium.onnx")),
            config_path=str(settings.asset("tts/en/en_US/lessac/medium/en_US-lessac-medium.onnx.json")),
        ), 1),
        *download_training_voices(cache_dir),
    ]

    print("Collecting room & Indian street noise samples...", flush=True)
    noise_pool = capture_room_noise(2.0) if capture_room else []
    indian_noise_pool = load_indian_noise_tar(indian_noise_tar, max_files=50)
    noise_pool.extend(indian_noise_pool)

    # Synthesize base clips grouped by speaker ID for clean speaker-disjoint train/val split
    pos_by_spk: dict[str, list[np.ndarray]] = {}
    neg_by_spk: dict[str, list[np.ndarray]] = {}

    for voice_name, voice, n_spk in voices:
        print(f"Synthesizing multi-gender samples from {voice_name} ({n_spk} speakers)...", flush=True)
        for sid in range(n_spk):
            spk_key = f"{voice_name}:{sid}"
            sid_arg = sid if n_spk > 1 else None
            # Every speaker says multiple Hey SecVerse variations + random length_scale
            phrases = list(rng.choice(POSITIVE_PHRASES, size=3, replace=False))
            if "vctk" not in voice_name:
                phrases = list(POSITIVE_PHRASES)
            pos_list = []
            for p in phrases:
                ls = float(rng.uniform(0.84, 1.18))
                ns = float(rng.uniform(0.45, 0.85))
                pos_list.append(synthesize_piper(voice, p, sid_arg, ls, ns))
            pos_by_spk[spk_key] = pos_list

            neg_phrases = list(HARD_NEGATIVE_PHRASES) if n_spk == 1 else list(rng.choice(HARD_NEGATIVE_PHRASES, size=8, replace=False))
            neg_list = []
            for n_p in neg_phrases:
                ls = float(rng.uniform(0.85, 1.18))
                neg_list.append(synthesize_piper(voice, n_p, sid_arg, ls, 0.667))
            neg_by_spk[spk_key] = neg_list

    print("Synthesizing Windows SAPI Male (David) + Female (Zira) samples...", flush=True)
    for spk, _phrase, pcm in synthesize_sapi(("Hey SecVerse", "Hey Sec Verse", "Hey, SecVerse")):
        pos_by_spk.setdefault(spk, []).append(pcm)
    for spk, _phrase, pcm in synthesize_sapi(HARD_NEGATIVE_PHRASES):
        neg_by_spk.setdefault(spk, []).append(pcm)

    all_speakers = sorted(pos_by_spk.keys())
    rng.shuffle(all_speakers)
    n_val = max(8, int(len(all_speakers) * 0.15))
    val_speakers = set(all_speakers[:n_val])

    train_clips, train_labels = [], []
    val_clips, val_labels = [], []

    # Collect all negative raw speech chunks for cross-talk/prefix injection
    all_neg_raw = [c for lst in neg_by_spk.values() for c in lst]

    for spk in all_speakers:
        is_val = spk in val_speakers
        target_clips = val_clips if is_val else train_clips
        target_labels = val_labels if is_val else train_labels

        n_aug = 6 if is_val else 16
        for raw_pos in pos_by_spk[spk]:
            for j in range(n_aug):
                # Add subtle vocal-tract pitch shift on augmented copies for extreme pitch coverage (bass to soprano)
                factor = 1.0 if j < 2 else float(rng.uniform(0.86, 1.16))
                aug = pitch_tempo_shift(raw_pos, factor)
                prefix = all_neg_raw[int(rng.integers(0, len(all_neg_raw)))] if rng.random() < 0.25 else None
                target_clips.append(make_clip(rng, aug, align_end=True, noise_pool=noise_pool, prefix_clip=prefix))
                target_labels.append(1.0)

        for raw_neg in neg_by_spk.get(spk, ()):
            for j in range(3 if is_val else 7):
                factor = 1.0 if j == 0 else float(rng.uniform(0.88, 1.14))
                aug = pitch_tempo_shift(raw_neg, factor)
                target_clips.append(make_clip(rng, aug, align_end=(j % 2 == 0), noise_pool=noise_pool))
                target_labels.append(0.0)

    # Pure disturbance / ambulance siren / wind / diesel / Indian horn & monsoon / room noise negatives in both splits
    for _ in range(1600):
        t = rng.random()
        if t < 0.28 and noise_pool:
            bg = noise_pool[int(rng.integers(0, len(noise_pool)))].astype(np.float32) * float(rng.uniform(0.3, 1.8))
            clip = np.clip(bg, -32768, 32767).astype(np.int16)
        elif t < 0.44:
            amp = float(rng.uniform(120.0, 4500.0))
            s = siren_wail(CLIP_SAMPLES, rng, yelp=(rng.random() < 0.5)) + 0.3 * diesel_cabin_noise(CLIP_SAMPLES, rng)
            clip = np.clip(s * amp, -32768, 32767).astype(np.int16)
        elif t < 0.60:
            amp = float(rng.uniform(120.0, 4500.0))
            h = indian_traffic_horn_noise(CLIP_SAMPLES, rng) + 0.4 * monsoon_rain_wind_noise(CLIP_SAMPLES, rng)
            clip = np.clip(h * amp, -32768, 32767).astype(np.int16)
        elif t < 0.72:
            amp = float(rng.uniform(120.0, 4500.0))
            w = wind_air_blast(CLIP_SAMPLES, rng) + 0.4 * diesel_cabin_noise(CLIP_SAMPLES, rng)
            clip = np.clip(w * amp, -32768, 32767).astype(np.int16)
        elif t < 0.80:
            amp = float(rng.uniform(30.0, 3500.0))
            n = pink_noise(rng, CLIP_SAMPLES) if rng.random() < 0.6 else rng.normal(0, 1, CLIP_SAMPLES)
            clip = np.clip(n * amp, -32768, 32767).astype(np.int16)
        elif t < 0.92:
            # Periodic 50Hz / 60Hz AC hum + radio squelch clicks
            t_ax = np.arange(CLIP_SAMPLES, dtype=np.float32) / RATE
            freq = 50.0 if rng.random() < 0.5 else 60.0
            hum = (np.sin(2 * math.pi * freq * t_ax) + 0.5 * np.sin(4 * math.pi * freq * t_ax)) * float(rng.uniform(200, 1800))
            hum[int(rng.integers(0, CLIP_SAMPLES))] += float(rng.uniform(-12000, 12000))
            clip = np.clip(hum, -32768, 32767).astype(np.int16)
        else:
            clip = np.zeros(CLIP_SAMPLES, dtype=np.int16)
        if rng.random() < 0.15:
            val_clips.append(clip)
            val_labels.append(0.0)
        else:
            train_clips.append(clip)
            train_labels.append(0.0)

    print(f"Extracting openWakeWord embeddings (train={len(train_clips)}, val={len(val_clips)})...", flush=True)
    af = AudioFeatures(
        melspec_model_path=str(settings.asset("wakeword/melspectrogram.onnx")),
        embedding_model_path=str(settings.asset("wakeword/embedding_model.onnx")),
        ncpu=4,
    )
    x_train = af.embed_clips(np.stack(train_clips), batch_size=128, ncpu=4).astype(np.float32)
    y_train = np.array(train_labels, dtype=np.float32)
    x_val = af.embed_clips(np.stack(val_clips), batch_size=128, ncpu=4).astype(np.float32)
    y_val = np.array(val_labels, dtype=np.float32)
    return (x_train, y_train), (x_val, y_val)


def train_and_export(settings: Settings, cache_dir: Path, out_path: Path, capture_room: bool,
                     indian_noise_tar: Path | None = None) -> dict:
    torch.manual_seed(42)
    (x_train, y_train), (x_val, y_val) = build_dataset(settings, cache_dir, capture_room, indian_noise_tar=indian_noise_tar)

    pos_count = float((y_train == 1.0).sum())
    neg_count = float((y_train == 0.0).sum())
    pos_weight = torch.tensor([min(1.25, neg_count / max(1.0, pos_count))], dtype=torch.float32)

    ds_train = torch.utils.data.TensorDataset(torch.from_numpy(x_train), torch.from_numpy(y_train))
    loader = torch.utils.data.DataLoader(ds_train, batch_size=128, shuffle=True)

    model = HeySecVerseNet(hidden=64)
    criterion = nn.BCEWithLogitsLoss(pos_weight=pos_weight)
    optimizer = torch.optim.AdamW(model.parameters(), lr=2.5e-3, weight_decay=2e-4)
    epochs = 24
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=epochs)

    best_f1 = -1.0
    best_state = None
    xv_t = torch.from_numpy(x_val)

    for epoch in range(1, epochs + 1):
        model.train()
        total_loss = 0.0
        for bx, by in loader:
            optimizer.zero_grad()
            logits = model(bx).squeeze(1)
            loss = criterion(logits, by)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 2.0)
            optimizer.step()
            total_loss += float(loss.item()) * len(by)
        scheduler.step()

        model.eval()
        with torch.no_grad():
            probs = torch.sigmoid(model(xv_t).squeeze(1)).numpy()
        pred = probs >= 0.5
        tp = int(((pred == 1) & (y_val == 1)).sum())
        fp = int(((pred == 1) & (y_val == 0)).sum())
        fn = int(((pred == 0) & (y_val == 1)).sum())
        prec = tp / max(1, tp + fp)
        rec = tp / max(1, tp + fn)
        f1 = 2 * prec * rec / max(1e-6, prec + rec)
        score_sel = (1.25 * prec * rec) / max(1e-6, 0.25 * rec + prec)
        fpr = fp / max(1, int((y_val == 0).sum()))
        if epoch in (1, 6, 12, 18, 24) or score_sel > best_f1:
            print(f"Epoch {epoch:02d} loss={total_loss/len(y_train):.4f} val_prec={prec:.4f} val_rec={rec:.4f} val_fpr={fpr:.4f}", flush=True)
        if score_sel >= best_f1:
            best_f1 = score_sel
            best_state = {k: v.clone() for k, v in model.state_dict().items()}

    model.load_state_dict(best_state)
    model.eval()
    wrapper = ExportWrapper(model).eval()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    dummy = torch.zeros(1, 16, 96, dtype=torch.float32)
    torch.onnx.export(
        wrapper,
        dummy,
        str(out_path),
        input_names=["x.1"],
        output_names=["score"],
        dynamic_axes={"x.1": {0: "batch"}, "score": {0: "batch"}},
        opset_version=14,
        dynamo=False,
    )

    # Verify streaming openWakeWord integration directly
    oww = OWWModel(
        wakeword_models=[str(out_path)],
        inference_framework="onnx",
        ncpu=1,
        melspec_model_path=str(settings.asset("wakeword/melspectrogram.onnx")),
        embedding_model_path=str(settings.asset("wakeword/embedding_model.onnx")),
    )
    piper = PiperVoice.load(
        str(settings.asset("tts/en/en_US/lessac/medium/en_US-lessac-medium.onnx")),
        config_path=str(settings.asset("tts/en/en_US/lessac/medium/en_US-lessac-medium.onnx.json")),
    )
    pos_pcm = np.concatenate([np.zeros(RATE, np.int16), synthesize_piper(piper, "Hey SecVerse", None, 1.0, 0.667), np.zeros(RATE, np.int16)])
    oww.reset()
    pos_peak = max(float(max(oww.predict(pos_pcm[i:i + 1280]).values(), default=0.0)) for i in range(0, len(pos_pcm) - 1279, 1280))
    neg_pcm = np.concatenate([np.zeros(RATE, np.int16), synthesize_piper(piper, "Severe chest pain arrived", None, 1.0, 0.667), np.zeros(RATE, np.int16)])
    oww.reset()
    neg_peak = max(float(max(oww.predict(neg_pcm[i:i + 1280]).values(), default=0.0)) for i in range(0, len(neg_pcm) - 1279, 1280))
    digest = hashlib.file_digest(out_path.open("rb"), "sha256").hexdigest()
    metrics = {"out_path": str(out_path), "sha256": digest, "best_val_f1": round(best_f1, 4),
               "streaming_pos_peak": round(pos_peak, 4), "streaming_neg_peak": round(neg_peak, 4)}
    print("EXPORTED:", json.dumps(metrics, indent=2), flush=True)
    return metrics


def main() -> int:
    parser = argparse.ArgumentParser(description="Train custom openWakeWord ONNX model for 'Hey SecVerse'.")
    parser.add_argument("--cache-dir", type=Path, default=Path(os.environ.get("TEMP", ".")) / "secverse_tts_train")
    parser.add_argument("--output", type=Path, default=Settings.local().models / "wakeword" / "hey_secverse_v0.1.onnx")
    parser.add_argument("--no-room-noise", action="store_true")
    parser.add_argument("--indian-noise-tar", type=Path, default=None)
    args = parser.parse_args()
    train_and_export(Settings.local(), args.cache_dir, args.output, capture_room=not args.no_room_noise,
                     indian_noise_tar=args.indian_noise_tar)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
