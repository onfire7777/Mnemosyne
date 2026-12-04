"""Retry completed turns and advance the configured local memory host."""

import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

from runtime import ROOT, STATE, TENANT, USER, open_facade
from hook import adapter
from automatic_learning import advance
from mnemosyne.jobs import RuntimeJobHandlers
from mnemosyne.media import CommandMediaTextExtractor, EmbeddedMediaTextExtractor
from mnemosyne.mental_model_refresh import MentalModelRefreshWorker
from mnemosyne.mental_models import MentalModelService
from mnemosyne.queue import InProcessQueue, QueueWorker


def _checkpoint_wal(engine, tenant_id):
    """Best-effort WAL truncation at the end of a bounded worker tick."""
    if not hasattr(engine, "_connect"):
        return {"skipped": True}
    try:
        conn = engine._connect(tenant_id)
        lock = getattr(engine, "_lock", None)
        if lock is not None:
            with lock:
                row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        else:
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if row is None:
            return {"ok": True}
        return {"busy": int(row[0]), "log": int(row[1]), "checkpointed": int(row[2])}
    except Exception as error:
        return {"error": type(error).__name__}


def _prune_source_changes(engine, tenant_id):
    """Bound the source change log; no reader looks back more than 4096 revisions."""
    if not hasattr(engine, "prune_source_changes"):
        return {"skipped": True}
    try:
        return {"pruned": engine.prune_source_changes(tenant_id)}
    except Exception as error:
        return {"error": type(error).__name__}


def _store_pages(engine, tenant_id):
    """Report free pages; reclaiming them needs an exclusive VACUUM the user runs when idle."""
    if not hasattr(engine, "_tenant_db_path"):
        return {"skipped": True}
    try:
        with engine._lock:
            conn = engine._connect(tenant_id)
            page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
            free = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
        size = engine._tenant_db_path(tenant_id).stat().st_size
        report = {"page_count": page_count, "freelist_count": free, "bytes": size}
        if size > 1 << 30 and free * 2 > page_count:
            report["recommendation"] = "run `mnemosyne compact-local` once while clients are idle"
        return report
    except Exception as error:
        return {"error": type(error).__name__}


def main():
    report = {"checked_at": datetime.now(timezone.utc).isoformat(), "processed": []}
    try:
        report["stage"] = "completed_turns"
        report["completions"] = adapter().recover_completed(max_sessions=8)
        claude_hook = ROOT / "claude" / "hook.py"
        if claude_hook.exists():  # a subprocess: this worker already imports the Codex module named `hook`
            try:
                report["claude_completions"] = subprocess.run(
                    [sys.executable, str(claude_hook), "recover"], stdin=subprocess.DEVNULL, capture_output=True,
                    timeout=120, env={**os.environ, "MNEMOSYNE_AGENT_ID": "claude"}).returncode
            except subprocess.TimeoutExpired:
                report["claude_completions"] = "timeout"
        with open_facade() as facade:
            report["stage"] = "working_memory_expiry"
            if hasattr(facade.engine, "expire_working"):
                expired = facade.engine.expire_working(TENANT, expired_at=datetime.now(timezone.utc))
                report["working_memory_expired"] = len(expired)
            local_queue_state = (getattr(facade, "runtime_state", None)
                                 if isinstance(facade.queue, InProcessQueue) else None)
            if getattr(facade, "queue", None) is not None:
                report["stage"] = "consolidation_enqueue"
                from mnemosyne.consolidation import enqueue_host_consolidation

                runtime = facade.tools._learning_runtime() if hasattr(facade, "tools") else None
                report["consolidation_enqueue"] = enqueue_host_consolidation(
                    facade.engine,
                    facade.queue,
                    tenant_id=TENANT,
                    user_id=USER,
                    checkpoint_path=STATE / "consolidation-watermark.json",
                    runtime=runtime,
                    persist_queue=local_queue_state.save_queue if local_queue_state is not None else None,
                )
            report["stage"] = "queued_work"
            # multimodal.py is an operator-installed OCR wrapper, not shipped by install.py
            multimodal = ROOT / "codex" / "multimodal.py"
            handlers = RuntimeJobHandlers(
                facade.engine, facade.queue, metrics=facade.tools.metrics,
                object_store=facade.tools.ingestion.object_store,
                media_extractor=CommandMediaTextExtractor(
                    [sys.executable, str(multimodal)], timeout_seconds=300,
                ) if multimodal.is_file() else EmbeddedMediaTextExtractor(),
                learning=facade.tools.learning, user_model=facade.tools.user_model,
                gate_cases=facade.runtime_state.load_gate_cases(),
            )
            worker = QueueWorker(facade.queue, handlers.handlers())
            for _ in range(8):
                job = worker.run_once()
                if job is None:
                    break
                report["processed"].append({"id": job.id, "kind": job.kind, "status": job.status})
                if job.kind in {"consolidate_evidence", "consolidate_sleep"}:
                    break
            if local_queue_state is not None:
                local_queue_state.save_queue(facade.queue)
            report["queue"] = facade.queue.snapshot()
            report["stage"] = "project_memory"
            from mnemosyne.hosts.project_memory import advance_project_memory
            report["project_memory"] = advance_project_memory(
                facade.tools._learning_runtime(), TENANT, USER, STATE / "project-memory.json",
                provider_limit=8)
            report["stage"] = "automatic_learning"
            report["automatic_learning"] = advance(facade, TENANT, STATE / "automatic-learning.json")
            report["stage"] = "retrieval_index"
            from mnemosyne.retrieval_maintenance import maintain_retrieval_index
            report["retrieval_index"] = maintain_retrieval_index(facade.engine, TENANT, USER)
            next_canary = getattr(facade.engine, "next_embedding_canary", None)
            if next_canary is not None:
                try:
                    previous = json.loads((STATE / "worker-status.json").read_text())
                    cursor = int(previous.get("embedding_canary_cursor", 0))
                except (OSError, ValueError, TypeError, AttributeError):
                    cursor = 0
                selected = next_canary(TENANT, USER, cursor)
                if selected:
                    report["embedding_canary_cursor"], branch = selected
                    report["canary_retrieval_index"] = maintain_retrieval_index(
                        facade.engine, TENANT, USER, branch=branch,
                    )
        # Model generation runs outside the hook lock. Its own lease protects
        # concurrent refreshes while completion capture can continue.
        report["stage"] = "maintained_answers"
        with open_facade() as facade:
            from mnemosyne.knowledge_maintenance import KnowledgeMaintenanceWorker
            from mnemosyne.hosts.project_memory import maintenance_context
            knowledge_context = maintenance_context(facade.engine, TENANT, USER)
            report["knowledge"] = KnowledgeMaintenanceWorker(facade.engine, knowledge_context,
                checkpoint_path=STATE / "knowledge-maintenance.json").run_once()
            service = MentalModelService(facade.engine, provider_factory=facade.tools._grounded_provider_factory)
            context = maintenance_context(facade.engine, TENANT, USER)
            report["maintained_answers"] = MentalModelRefreshWorker(
                service, context, max_batch=1, check_changes=True,
            ).run_once()
        report["stage"] = "complete"
    except Exception as error:
        report["error"] = type(error).__name__
        raise
    finally:
        # Runs even when a stage raised, so pre-forget WAL frames never outlive a failed tick.
        try:
            with open_facade() as facade:
                report["source_changes"] = _prune_source_changes(facade.engine, TENANT)
                report["wal_checkpoint"] = _checkpoint_wal(facade.engine, TENANT)
                report["store_pages"] = _store_pages(facade.engine, TENANT)
        except Exception as error:
            report["wal_checkpoint"] = {"error": type(error).__name__}
        STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination = STATE / "worker-status.json"
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=destination.parent,
                prefix=f".{destination.stem}.{os.getpid()}.",
                suffix=".tmp",
                delete=False,
            ) as stream:
                tmp_path = stream.name
                os.chmod(tmp_path, 0o600)
                json.dump(report, stream, default=str)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_path, destination)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


if __name__ == "__main__":
    from mnemosyne.hosts.locking import bounded_lock
    try:
        with bounded_lock(STATE / "worker.lock", timeout=0):
            main()
    except TimeoutError:
        pass  # another worker owns this bounded batch; hooks remain independent
