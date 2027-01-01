from __future__ import annotations

import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]

INCLUDED_DIRS = (
    "app",
    "assets",
    "config",
    "deploy",
    "docs",
    "scripts",
    "tests",
)

INCLUDED_ROOT_FILES = (
    "Complete Setup.bat",
    "Setup SecVerse.bat",
    "Run SecVerse.bat",
    "Run Diagnostics.bat",
    "Run Tests.bat",
    "Package SecVerse.bat",
    "Export Prod Zip.bat",
    "SecVerse.spec",
    "requirements.txt",
    "requirements-handover-relay.txt",
    "pytest.ini",
    "README.md",
    "SETUP_AND_RUN.txt",
)

EXCLUDED_PARTS = frozenset({
    "__pycache__",
    ".pytest_cache",
    ".git",
    ".venv",
    "models",
    "data",
    "dist",
    "build",
    "submission",
    "runtime",
    "recordings",
    "reports",
    "exports",
    ".hf_cache",
})

EXCLUDED_SUFFIXES = (".pyc", ".pyo", ".sqlite", ".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".log", ".zip")


def _should_include(rel_path: Path) -> bool:
    if any(part in EXCLUDED_PARTS for part in rel_path.parts):
        return False
    if rel_path.name.endswith(EXCLUDED_SUFFIXES):
        return False
    if rel_path.name.startswith(".env") and rel_path.name != ".env.example":
        return False
    return True


def build_prod_zip(output_path: Path, *, source_root: Path = ROOT, top_folder: str = "SecVerse-Edge-Prod") -> tuple[Path, int, int]:
    """Package clean source-only production build zip with turnkey setup scripts."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    files: list[tuple[Path, str]] = []

    for fname in INCLUDED_ROOT_FILES:
        src = (source_root / fname).resolve()
        if src.is_file():
            files.append((src, f"{top_folder}/{fname}"))

    for folder in INCLUDED_DIRS:
        base = (source_root / folder).resolve()
        if not base.is_dir():
            continue
        for item in sorted(base.rglob("*")):
            if not item.is_file():
                continue
            rel = item.relative_to(source_root)
            if _should_include(rel):
                files.append((item, f"{top_folder}/{rel.as_posix()}"))

    raw_bytes = 0
    with ZipFile(output_path, "w", compression=ZIP_DEFLATED, compresslevel=6) as zf:
        for src, arcname in files:
            raw_bytes += src.stat().st_size
            zf.write(src, arcname=arcname)

    return output_path, len(files), raw_bytes


def main() -> int:
    parser = argparse.ArgumentParser(description="Build clean source-only SecVerse Edge Production Zip")
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "dist" / "SecVerse-Edge-Prod-v1.0.zip",
        help="Destination zip path",
    )
    args = parser.parse_args()
    out, count, raw_bytes = build_prod_zip(args.output)
    zip_mb = out.stat().st_size / (1024 * 1024)
    raw_mb = raw_bytes / (1024 * 1024)
    print(f"Created production source zip: {out}")
    print(f"  Files packed : {count}")
    print(f"  Uncompressed : {raw_mb:.2f} MB")
    print(f"  Zip size     : {zip_mb:.2f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
