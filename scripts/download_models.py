from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
import urllib.request
from pathlib import Path

from app.diagnostics import asset_integrity
from app.settings import Settings

MANIFEST_PATH = Path(__file__).resolve().parents[1] / "config" / "models.json"
OPENWAKEWORD_RELEASE_BASE = "https://github.com/dscripka/openWakeWord/releases/download/v0.5.1"

HF_SNAPSHOTS = (
    ("deepdml/faster-whisper-large-v3-turbo-ct2", "4df90f75321148c3a29a9e2351b7ddf8f5b115a8", "asr/whisper-large-v3-turbo"),
    ("genzeonplatform/healthcare-brain-medication-ner", "f7acc9e280a6b4227261efd148a758669b79c599", "clinical/medication-ner"),
    ("genzeonplatform/healthcare-brain-procedure-surgery-ner", "0894325ca11fd3a024b9cfd674c0cd62873eebd1", "clinical/procedure-ner"),
    ("genzeonplatform/healthcare-brain-clinical-findings-ner", "cc1df017a22680c625d47ae138f4e0b94bdb523", "clinical/findings-ner"),
    ("genzeonplatform/healthcare-brain-vitals-ner", "1cd59503b235a4212c1e41ff0e2436ba0588028e", "clinical/vitals-ner"),
)

PIPER_FILES = (
    "en/en_US/lessac/medium/en_US-lessac-medium.onnx",
    "en/en_US/lessac/medium/en_US-lessac-medium.onnx.json",
)
PIPER_REVISION = "7e394cbe8861b97c4b4bccbae60f2ce57dcd916f"

RELEASE_FILES = (
    ("embedding_model.onnx", "wakeword/embedding_model.onnx"),
    ("hey_jarvis_v0.1.onnx", "wakeword/hey_jarvis_v0.1.onnx"),
    ("melspectrogram.onnx", "wakeword/melspectrogram.onnx"),
    ("silero_vad.onnx", "vad/silero_vad.onnx"),
)
BUNDLED_ROOT = Path(__file__).resolve().parents[1] / "assets"
BUNDLED_FILES = (
    ("wakeword/hey_secverse_v0.1.onnx", "wakeword/hey_secverse_v0.1.onnx"),
)


def _safe_destination(root: Path, relative: str) -> Path:
    resolved_root = root.resolve()
    target = (resolved_root / relative).resolve()
    if not target.is_relative_to(resolved_root):
        raise ValueError(f"Unsafe model destination outside root: {relative}")
    return target


def _manifest_hashes() -> dict[str, str]:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    return {name: digest for entry in manifest for name, digest in entry["files"].items()}


def _file_matches_sha256(path: Path, expected: str) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest() == expected


def _retry(operation, label: str, attempts: int = 3) -> None:
    for attempt in range(1, attempts + 1):
        try:
            operation()
            return
        except Exception as error:
            if attempt == attempts:
                raise RuntimeError(f"Failed downloading {label} after {attempts} attempts: {error}") from error
            print(f"Retrying {label} ({attempt}/{attempts}) after error: {error}", flush=True)
            time.sleep(2 * attempt)


def _download_hf_snapshots(models_root: Path, expected_hashes: dict[str, str]) -> None:
    from huggingface_hub import snapshot_download
    from huggingface_hub.errors import RevisionNotFoundError

    for repo_id, revision, rel_dir in HF_SNAPSHOTS:
        dest = _safe_destination(models_root, rel_dir)
        matching_files = {k: v for k, v in expected_hashes.items() if k.startswith(rel_dir + "/")}
        if matching_files and all(_file_matches_sha256(_safe_destination(models_root, k), v) for k, v in matching_files.items()):
            print(f"[skip] {repo_id} already verified in {rel_dir}", flush=True)
            continue
        dest.mkdir(parents=True, exist_ok=True)
        print(f"[download] {repo_id} -> {rel_dir}", flush=True)

        def fetch(rev=revision) -> None:
            try:
                snapshot_download(repo_id=repo_id, revision=rev, local_dir=str(dest))
            except RevisionNotFoundError:
                snapshot_download(repo_id=repo_id, revision="main", local_dir=str(dest))

        _retry(fetch, repo_id)


def _download_piper(models_root: Path, expected_hashes: dict[str, str]) -> None:
    from huggingface_hub import hf_hub_download

    tts_dir = _safe_destination(models_root, "tts")
    tts_dir.mkdir(parents=True, exist_ok=True)
    for rel_file in PIPER_FILES:
        manifest_key = f"tts/{rel_file}"
        target = _safe_destination(models_root, manifest_key)
        expected = expected_hashes.get(manifest_key)
        if expected and _file_matches_sha256(target, expected):
            print(f"[skip] {manifest_key} already verified", flush=True)
            continue
        if not expected and target.is_file() and target.stat().st_size > 0:
            print(f"[skip] {manifest_key} already present", flush=True)
            continue
        print(f"[download] rhasspy/piper-voices/{rel_file} -> {manifest_key}", flush=True)
        _retry(
            lambda f=rel_file: hf_hub_download(
                repo_id="rhasspy/piper-voices",
                filename=f,
                revision=PIPER_REVISION,
                local_dir=str(tts_dir),
            ),
            rel_file,
        )


def _download_release_onnx(models_root: Path, expected_hashes: dict[str, str]) -> None:
    for filename, rel_dest in RELEASE_FILES:
        dest = _safe_destination(models_root, rel_dest)
        expected = expected_hashes.get(rel_dest)
        if expected and _file_matches_sha256(dest, expected):
            print(f"[skip] {rel_dest} already verified", flush=True)
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        url = f"{OPENWAKEWORD_RELEASE_BASE}/{filename}"
        print(f"[download] {url} -> {rel_dest}", flush=True)

        def fetch(u=url, d=dest) -> None:
            tmp = d.with_suffix(d.suffix + ".part")
            urllib.request.urlretrieve(u, tmp)
            tmp.replace(d)

        _retry(fetch, filename)


def _install_bundled_files(models_root: Path, expected_hashes: dict[str, str]) -> None:
    for rel_src, rel_dest in BUNDLED_FILES:
        dest = _safe_destination(models_root, rel_dest)
        expected = expected_hashes.get(rel_dest)
        if expected and _file_matches_sha256(dest, expected):
            print(f"[skip] {rel_dest} already verified", flush=True)
            continue
        source = (BUNDLED_ROOT / rel_src).resolve()
        if not source.is_relative_to(BUNDLED_ROOT.resolve()) or not source.is_file():
            raise FileNotFoundError(f"Missing bundled asset: {rel_src}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)
        print(f"[install] bundled {rel_src} -> {rel_dest}", flush=True)


def provision_models(settings: Settings) -> dict:
    """Download any missing/corrupt SecVerse models and verify SHA-256 checksums."""
    models_root = settings.models.resolve()
    models_root.mkdir(parents=True, exist_ok=True)
    cache_dir = models_root / ".hf_cache"
    prior_hf_home = os.environ.get("HF_HOME")
    os.environ["HF_HOME"] = str(cache_dir)
    expected_hashes = _manifest_hashes()
    try:
        _download_hf_snapshots(models_root, expected_hashes)
        _download_piper(models_root, expected_hashes)
        _download_release_onnx(models_root, expected_hashes)
        _install_bundled_files(models_root, expected_hashes)
    finally:
        if prior_hf_home is None:
            os.environ.pop("HF_HOME", None)
        else:
            os.environ["HF_HOME"] = prior_hf_home
        shutil.rmtree(cache_dir, ignore_errors=True)
    return asset_integrity(settings)


def main() -> int:
    parser = argparse.ArgumentParser(description="Download and verify local SecVerse Edge model assets")
    parser.add_argument("--verify-only", action="store_true", help="Only verify local model checksums")
    args = parser.parse_args()
    settings = Settings.local()
    if args.verify_only:
        result = asset_integrity(settings)
    else:
        result = provision_models(settings)
    print(json.dumps({"models_root": str(settings.models), **result}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
