"""One bounded maintenance tick for a shared SQLite profile store."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def run_profile_tick(engine: Any, tenant_id: str, user_id: str, state_dir: Path | str) -> dict[str, Any]:
    """Refresh knowledge pages, expire working memory and checkpoint the WAL.

    Embedding maintenance is deliberately absent: the profile process only has the
    hashing provider, and filling empty vector slots with it would stop a real-model
    host on the same store from ever embedding those rows.
    """
    from mnemosyne.hosts.locking import bounded_lock
    from mnemosyne.hosts.project_memory import maintenance_context
    from mnemosyne.knowledge_maintenance import KnowledgeMaintenanceWorker

    report: dict[str, Any] = {"checked_at": datetime.now(UTC).isoformat()}
    try:
        # The lock lives with the store so every maintainer of it serialises.
        with bounded_lock(Path(engine.root_dir) / "maintenance.lock", timeout=0):
            report["knowledge"] = KnowledgeMaintenanceWorker(
                engine, maintenance_context(engine, tenant_id, user_id),
                checkpoint_path=Path(state_dir) / "knowledge-maintenance.json").run_once()
            report["working_memory_expired"] = len(engine.expire_working(tenant_id, expired_at=datetime.now(UTC)))
            try:
                with engine._lock:
                    engine._connect(tenant_id).execute("PRAGMA wal_checkpoint(TRUNCATE)")
                report["wal_checkpoint"] = "ok"
            except Exception as error:  # best effort, like the host worker's checkpoint
                report["wal_checkpoint"] = type(error).__name__
    except TimeoutError:
        return {**report, "busy": True}
    return report
