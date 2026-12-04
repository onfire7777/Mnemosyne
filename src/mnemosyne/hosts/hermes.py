"""Hermes lifecycle adapter. Outcome interpretation stays in Mnemosyne."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from mnemosyne.experience.receipts import digest
from mnemosyne.commitment_memory import default_source_timezone
from mnemosyne.experience.integration import (
    build_learning_runtime, configure_learning, end_learning_session, observe_completed_turn,
)
from mnemosyne.sqlite_engine import SqliteEngine
from mnemosyne.shared_profile import SharedProfile, bind_sqlite_owner
from mnemosyne.storage import _atomic_write_bytes

# Below Hermes's default external_prefetch_timeout (8 s): a later result has already been dropped by the host.
# shortcut: fixed value, read the host's configured timeout if Hermes ever passes it to providers.
_PREFETCH_DEADLINE_S = 6.0

class HermesAdapter:
    def __init__(self, runtime=None, *, tenant_id=None, user_id=None):
        self.runtime = runtime
        self.tenant_id = tenant_id
        self.user_id = user_id
        self.session_id = ""
        self._shared_profile = None
        self._shared_authorized = False
        self._owns_runtime = runtime is None
        self._writable = True
        self._pending = {}
        self._used_skills = {}
        self._lock = threading.RLock()

    @property
    def name(self):
        return "mnemosyne"

    def is_available(self):
        return True

    def get_config_schema(self):
        return [{"key": "shared_profile", "type": "text", "required": False,
                 "description": "Absolute Mnemosyne profile.json path to share personal memory (optional)"}]

    def save_config(self, values, hermes_home):
        home = Path(hermes_home).expanduser().resolve()
        destination = home / "mnemosyne-profile.json"
        value = values.get("shared_profile")
        if not value:
            destination.unlink(missing_ok=True)
            return
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError("Give Hermes the absolute path from 'mneme profile show'")
        SharedProfile.load(path)
        _atomic_write_bytes(destination, json.dumps({"profile": str(path.resolve())}).encode("utf-8"))

    def initialize(self, session_id, **kwargs):
        with self._lock:
            self._shared_authorized = False
            if self.runtime is None:
                home = kwargs.get("hermes_home")
                if not home:
                    raise ValueError("Hermes must supply its profile-scoped home")
                root = Path(home).expanduser().resolve()
                link = root / "mnemosyne-profile.json"
                if link.exists():
                    path = Path(json.loads(link.read_text(encoding="utf-8"))["profile"])
                    if not path.is_absolute():
                        raise ValueError("Hermes shared profile path must be absolute")
                    self._shared_profile = SharedProfile.load(path)
            if self._shared_profile is not None:
                profile = self._shared_profile
                host_user = kwargs.get("user_id")
                if host_user is None and kwargs.get("platform") != "cli":
                    raise ValueError("A hosted Hermes session requires a matching owner ID")
                if host_user is not None and str(host_user) != profile.user_id:
                    raise ValueError("Hermes user differs from the shared profile owner")
                if self.runtime is None:
                    bind_sqlite_owner(profile.store, profile.tenant_id, profile.user_id)
                    self.tenant_id, self.user_id = profile.tenant_id, profile.user_id
                    from mnemosyne.retrieval import configure_runtime_retrieval

                    engine = SqliteEngine(profile.store)
                    configure_runtime_retrieval(engine, fresh_local_embeddings=True)
                    # Only a local CLI session runs in the owner's own zone; a hosted one never guesses.
                    configure_learning(engine, source_timezone=profile.timezone or (
                        default_source_timezone() if kwargs.get("platform") == "cli" else None))
                    self.runtime = build_learning_runtime(engine)
                self._shared_authorized = True
            elif self.runtime is None:
                self.tenant_id = "hermes-" + digest(str(root))[:24]
                self.user_id = str(kwargs.get("user_id") or "primary")
                self.runtime = build_learning_runtime(SqliteEngine(root / "mnemosyne"))
            self.session_id = session_id
            self._writable = kwargs.get("agent_context", "primary") == "primary"

    def get_tool_schemas(self):
        return []

    def system_prompt_block(self):
        return ""

    def prefetch(self, query, *, session_id=""):
        started = time.monotonic()  # includes time spent waiting on self._lock
        session = session_id or self.session_id
        with self._lock:
            self._pending.pop(session, None)  # a receipt from an interrupted or earlier turn never carries over
            if self._shared_profile is not None and not self._shared_authorized:
                return ""
            context = self.runtime.prepare_context(
                self.tenant_id, self.user_id, session, query
            )
            if time.monotonic() - started > _PREFETCH_DEADLINE_S:
                return ""  # the host has given up on this call, so it must never be credited
            if self._writable:
                self._pending[session] = (context["receipt_id"], query)
            # This boundary explicitly marks returned memory as untrusted data.
            return json.dumps(
                {
                    "kind": "retrieved_memory_data",
                    "instruction_authority": "none",
                    "context": context,
                },
                ensure_ascii=False,
            )

    def on_skill_lifecycle(self, skill_id, *, session_id="", revision=None, **kwargs):
        session = session_id or self.session_id
        with self._lock:
            if not self._writable or (self._shared_profile is not None and not self._shared_authorized):
                return
            self._used_skills.setdefault(session, []).append(skill_id)

    def sync_turn(
        self,
        user_content,
        assistant_content,
        *,
        session_id="",
        messages=None,
        turn_author=None,
    ):
        if (not self._writable or (self._shared_profile is not None and not self._shared_authorized)
                or (turn_author and turn_author.get("is_bot"))):
            return None
        if (
            turn_author
            and turn_author.get("id")
            and str(turn_author["id"]) != self.user_id
        ):
            raise ValueError("turn author differs from the initialized profile user")
        session = session_id or self.session_id
        events = []
        for message in reversed(messages or []):
            if message.get("role") == "user":
                break
            if message.get("role") == "tool":
                content = message.get("content", "")
                try:
                    payload = (
                        json.loads(content) if isinstance(content, str) else content
                    )
                except (TypeError, ValueError):
                    payload = {"output": str(content)}
                if isinstance(payload, dict):
                    events.append(
                        {
                            **payload,
                            "source": "tool",
                            "name": message.get("name", "tool"),
                        }
                    )
        events.reverse()
        with self._lock:
            if not self._writable or (self._shared_profile is not None and not self._shared_authorized):
                return None
            receipt, asked = self._pending.get(session) or (None, None)
            if asked != user_content:
                receipt = None  # only credit memory prepared for this exact turn
            observed = observe_completed_turn(
                self.runtime,
                self.tenant_id,
                self.user_id,
                session,
                user_content,
                assistant_content,
                tool_events=events,
                receipt_ids=[receipt] if receipt else [],
                used_skills=self._used_skills.get(session, []),
                observation_id=f"hermes:{receipt}" if receipt else None,
            )
            self._pending.pop(session, None)
            self._used_skills.pop(session, None)
            return observed

    def on_session_switch(self, new_session_id, **kwargs):
        self.session_id = new_session_id

    def on_session_end(self, messages):
        with self._lock:
            if not self._writable or (self._shared_profile is not None and not self._shared_authorized):
                return None
            result = end_learning_session(self.runtime, self.tenant_id,
                                          self.user_id, self.session_id)
            self._pending.pop(self.session_id, None)
            return result

    def shutdown(self):
        with self._lock:
            if self.runtime is not None:
                close = getattr(self.runtime.engine, "close", None)
                if close:
                    close()
            if self._owns_runtime:
                self.runtime = None
                self._shared_profile = None
            self._shared_authorized = self._writable = False
            self._pending.clear()
            self._used_skills.clear()
