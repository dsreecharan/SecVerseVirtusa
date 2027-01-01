from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app.settings import Settings
from scripts.download_models import (
    HF_SNAPSHOTS,
    PIPER_FILES,
    RELEASE_FILES,
    _manifest_hashes,
    _safe_destination,
    provision_models,
)


def test_safe_destination_rejects_traversal(tmp_path):
    target = _safe_destination(tmp_path, "asr/whisper-large-v3-turbo")
    assert target.is_relative_to(tmp_path.resolve())
    with pytest.raises(ValueError, match="Unsafe model destination"):
        _safe_destination(tmp_path, "../escape")


def test_provision_models_downloads_missing_and_verifies_hashes(tmp_path, monkeypatch):
    import huggingface_hub
    import urllib.request
    import scripts.download_models as dm

    models_root = tmp_path / "models"
    manifest = json.loads((Path(__file__).resolve().parents[1] / "config" / "models.json").read_text(encoding="utf-8"))
    fake_contents = {rel: f"fake-bytes-{rel}".encode("utf-8") for entry in manifest for rel in entry["files"]}
    patched_manifest = [
        {**entry, "files": {rel: hashlib.sha256(fake_contents[rel]).hexdigest() for rel in entry["files"]}}
        for entry in manifest
    ]
    patched_path = tmp_path / "models.json"
    patched_path.write_text(json.dumps(patched_manifest), encoding="utf-8")
    monkeypatch.setattr(dm, "MANIFEST_PATH", patched_path)
    monkeypatch.setattr(
        dm,
        "asset_integrity",
        lambda settings: {"verified_weights_and_graphs": sum(
            1 for entry in patched_manifest for rel in entry["files"]
            if (settings.asset(rel).read_bytes() == fake_contents[rel])
        )},
    )

    def fake_snapshot_download(repo_id, revision, local_dir):
        for r_id, _, rel_dir in HF_SNAPSHOTS:
            if r_id == repo_id:
                for rel, payload in fake_contents.items():
                    if rel.startswith(rel_dir + "/"):
                        out = Path(local_dir) / Path(rel).relative_to(rel_dir)
                        out.parent.mkdir(parents=True, exist_ok=True)
                        out.write_bytes(payload)

    def fake_hf_hub_download(repo_id, filename, revision, local_dir):
        out = Path(local_dir) / filename
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(fake_contents.get(f"tts/{filename}", b"{}"))
        return str(out)

    def fake_urlretrieve(url, dest):
        fname = url.rsplit("/", 1)[-1]
        for rel_name, rel_dest in RELEASE_FILES:
            if rel_name == fname:
                Path(dest).write_bytes(fake_contents[rel_dest])

    monkeypatch.setattr(huggingface_hub, "snapshot_download", fake_snapshot_download)
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", fake_hf_hub_download)
    monkeypatch.setattr(urllib.request, "urlretrieve", fake_urlretrieve)
    bundled_root = tmp_path / "bundled"
    for rel_src, rel_dest in dm.BUNDLED_FILES:
        src_file = bundled_root / rel_src
        src_file.parent.mkdir(parents=True, exist_ok=True)
        src_file.write_bytes(fake_contents[rel_dest])
    monkeypatch.setattr(dm, "BUNDLED_ROOT", bundled_root)

    settings = Settings(models=models_root, data=tmp_path / "data")
    result = provision_models(settings)
    assert result["verified_weights_and_graphs"] == len(fake_contents)
    assert (models_root / "tts" / PIPER_FILES[1]).is_file()
    assert not (models_root / ".hf_cache").exists()


def test_only_two_root_batch_scripts_and_complete_setup_structure():
    root = Path(__file__).resolve().parents[1]
    bat_files = sorted(p.name for p in root.glob("*.bat"))
    assert bat_files == ["Run SecVerse.bat", "Setup SecVerse.bat"]

    setup_text = (root / "Setup SecVerse.bat").read_text(encoding="utf-8")
    assert "requirements.txt" in setup_text
    assert "py -3.11" in setup_text
    assert "sys.version_info[:2]==(3,11)" in setup_text
    assert "scripts.download_models" in setup_text
    assert "scripts.provision_cloud" in setup_text
    assert "app.diagnostics" in setup_text
    assert "Run SecVerse.bat" in setup_text
    assert len(_manifest_hashes()) == 10


def test_build_prod_zip_excludes_heavy_weights_and_has_two_scripts(tmp_path):
    from zipfile import ZipFile
    from scripts.build_prod_zip import build_prod_zip

    out_zip = tmp_path / "SecVerse-Edge-Prod-test.zip"
    path, count, raw_bytes = build_prod_zip(out_zip)
    assert path.is_file()
    assert count > 40 and raw_bytes > 0
    with ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        zip_bats = sorted(n for n in names if n.endswith(".bat"))
        assert zip_bats == [
            "SecVerse-Edge/Run SecVerse.bat",
            "SecVerse-Edge/Setup SecVerse.bat",
        ]
        assert "SecVerse-Edge/SETUP_AND_RUN.txt" in names
        assert "SecVerse-Edge/app/main.py" in names
        assert "SecVerse-Edge/assets/wakeword/hey_secverse_v0.1.onnx" in names
        assert "SecVerse-Edge/config/models.json" in names
        assert not any("/.venv/" in n or "/models/" in n or "/data/" in n or "/__pycache__/" in n or "/tests/" in n for n in names)
        assert not any(n.endswith((".pyc", ".sqlite3", ".log")) for n in names)
