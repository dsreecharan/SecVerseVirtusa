from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

from app.storage import Store

EXPORT_FILES = {"handover.pdf", "supplement.pdf", "encounter.json", "fhir-lite.json", "manifest.json"}


def expired_exports(store: Store, directory: Path, days: int, *, apply: bool = False,
                    now: datetime | None = None) -> list[dict]:
    """Preview or expire registered plaintext exports of closed encounters."""
    if days < 1:
        raise ValueError("Export retention must be at least one day")
    root = directory.absolute()
    if not root.is_dir():
        return []
    if root.resolve() != root:
        raise ValueError("Export retention requires a local export directory without a redirect")
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=days)
    results = []
    for record in store.records():
        if record["status"] != "closed":
            continue
        audit = store.audit(record["id"])
        for item in audit:
            if item["action"] != "report_exported" or datetime.fromisoformat(item["at"]) >= cutoff:
                continue
            identifier = item["details"]["report_id"]
            if str(UUID(identifier)) != identifier:
                raise ValueError("Export retention found an invalid report identifier")
            folder = root / identifier
            if not folder.exists():
                continue
            if not folder.is_dir() or folder.resolve() != folder:
                raise ValueError("Export retention found an invalid report directory")
            contents = list(folder.iterdir())
            if any(child.name not in EXPORT_FILES or not child.is_file() or child.resolve() != child for child in contents):
                raise ValueError("Export retention found an unexpected file in a report directory")
            if apply:
                snapshot = store.get(record["id"])
                snapshot = store.save(snapshot, "export_retention_requested", {"report_id": identifier})
                for child in contents:
                    child.unlink()
                folder.rmdir()
                store.save(snapshot, "export_expired", {"report_id": identifier})
            results.append({"report_id": identifier, "exported_at": item["at"], "removed": apply})
    return results
