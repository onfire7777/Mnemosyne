"""Separate host-injected envelopes from what a person actually typed.

Agent hosts deliver their own messages through the user channel: Claude Code
sends background-task notifications, system reminders and slash-command
transcripts that way, and Codex wraps environment and instruction context in
tags. None of that text was written by the user, so none of it may become a
first-person memory. Every host that calls ``observe_turn`` gets the same
treatment because the stripping happens there, not in any single adapter.
"""
from __future__ import annotations

import re

# Tags whose whole element is host-generated. Matching is case-insensitive and
# tolerant of attributes. Keep this list to envelopes a host emits on its own;
# ordinary prose that happens to contain angle brackets is left untouched.
HOST_ENVELOPE_TAGS: tuple[str, ...] = (
    # Claude Code
    "task-notification",
    "system-reminder",
    "local-command-stdout",
    "local-command-stderr",
    "local-command-caveat",
    "command-name",
    "command-message",
    "command-args",
    "command-contents",
    "user-prompt-submit-hook",
    "bash-input",
    "bash-stdout",
    "bash-stderr",
    # Claude desktop app: pull-request monitor reports and reports from sessions it started
    "ci-monitor-event",
    "side-sessions-event",
    # Codex
    "environment_context",
    "user_instructions",
    "turn_aborted",
    "in-app-browser-context",
    # Multi-session coordinators speak for themselves, not for the user.
    "relay",
)

# Hosts also run internal model requests through the user channel without any
# tag (composer suggestions, memory summarisation). A message that opens with
# one of these is host-generated in full. Extend with
# MNEMOSYNE_HOST_PROMPT_PREFIXES (newline-separated) without a release.
HOST_PROMPT_PREFIXES: tuple[str, ...] = (
    "This is an app-generated request for a suggested next user message",
    "Consolidate the supplied rollout summaries into `memory_summary.md`",
    "## Memory Writing Agent:",
)

_TAGS = "|".join(re.escape(tag) for tag in HOST_ENVELOPE_TAGS)
_PAIRED = re.compile(rf"<(?P<tag>{_TAGS})\b[^>]*>.*?</(?P=tag)\s*>", re.I | re.S)
_SELF_CLOSING = re.compile(rf"<(?:{_TAGS})\b[^>]*/>", re.I)
# An envelope cut off by a host's truncation still starts with its open tag.
_UNTERMINATED = re.compile(rf"<(?:{_TAGS})\b[^>]*>.*\Z", re.I | re.S)
_NOTICE_BANNER = re.compile(
    r"^\s*\[(?:SYSTEM NOTIFICATION|SYSTEM NOTICE)[^\]]*\][^\n]*(?:\n|$)", re.I | re.M
)


# The Claude desktop app wraps pasted text; its closing tag repeats the id
# attribute, and a host's truncation can cut the closing tag off.
_PASTED = re.compile(r"<pasted_content\b[^>]*>(?P<body>.*?)(?:</pasted_content\b[^>]*>|\Z)", re.I | re.S)

_REALTIME = re.compile(r"<realtime_delegation\b[^>]*>(?P<body>.*?)</realtime_delegation\s*>", re.I | re.S)
_TRANSCRIPT = re.compile(r"<transcript_delta\b[^>]*>(?P<body>.*?)</transcript_delta\s*>", re.I | re.S)
_SPEAKER = re.compile(r"(?im)^\s*(user|assistant|system)\s*:\s*")


def _host_prompt_prefixes() -> tuple[str, ...]:
    import os

    extra = tuple(
        line.strip() for line in os.environ.get("MNEMOSYNE_HOST_PROMPT_PREFIXES", "").splitlines() if line.strip()
    )
    return HOST_PROMPT_PREFIXES + extra


def _spoken_user_lines(match: re.Match[str]) -> str:
    """Keep only what the person said inside a realtime voice handoff."""
    kept: list[str] = []
    for transcript in _TRANSCRIPT.finditer(match.group("body")):
        body = transcript.group("body")
        marks = list(_SPEAKER.finditer(body))
        for index, mark in enumerate(marks):
            end = marks[index + 1].start() if index + 1 < len(marks) else len(body)
            if mark.group(1).lower() == "user":
                spoken = body[mark.end() : end].strip()
                if spoken:
                    kept.append(spoken)
    return "\n".join(kept)


def strip_host_envelopes(text: str | None) -> str:
    """Return ``text`` without host envelopes; empty when nothing human remains."""
    if not text:
        return ""
    if text.lstrip().startswith(_host_prompt_prefixes()):
        return ""
    cleaned = _REALTIME.sub(_spoken_user_lines, text)
    cleaned = _PAIRED.sub("", cleaned)
    cleaned = _SELF_CLOSING.sub("", cleaned)
    cleaned = _UNTERMINATED.sub("", cleaned)
    cleaned = _NOTICE_BANNER.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def is_host_envelope_only(text: str | None) -> bool:
    """True when ``text`` is non-empty but contains no human-authored content."""
    return bool(text and text.strip()) and not strip_host_envelopes(text)


def has_host_envelope(text: str | None) -> bool:
    """True when ``text`` carries a host envelope, with or without human text around it."""
    if not text:
        return False
    return text.lstrip().startswith(_host_prompt_prefixes()) or any(
        pattern.search(text) for pattern in (_REALTIME, _PAIRED, _SELF_CLOSING, _UNTERMINATED, _NOTICE_BANNER)
    )


def split_pasted_content(text: str | None) -> tuple[str, list[str]]:
    """Return the person's own words and the blocks they pasted, in order.

    A paste is something the person chose to show, not a statement about
    themselves: "My manager is ..." inside a pasted report is the report's
    author speaking. Callers keep the blocks as lower-trust evidence that never
    forms a first-person memory.
    """
    if not text:
        return "", []
    blocks = [body for match in _PASTED.finditer(text) if (body := match.group("body").strip())]
    return re.sub(r"\n{3,}", "\n\n", _PASTED.sub("", text)).strip(), blocks


def mask_pasted_content(text: str) -> str:
    """Hide paste bodies while preserving character offsets into the original turn."""
    return _PASTED.sub(lambda match: " " * (match.end() - match.start()), text)


def has_pasted_content(text: str | None) -> bool:
    return bool(text) and bool(_PASTED.search(text))


def pasted_evidence(tenant_id: str, user_id: str, session_id: str | None, block: str, *,
                    message_cid: str | None = None, metadata: dict | None = None,
                    access_policy: dict | None = None, trust_tier: int = 0, **fields):
    """A pasted block as evidence that can be searched but never speaks for the person.

    Tier LOW (or the carrying turn's tier, when that is lower trust still) and the
    "external" actor keep it out of every first-person path: assertions need a
    tier 0-1 user source, observations a tier <= 3 one.
    Naming the message that carried it makes forgetting that message erase the paste too;
    the message is also part of the block's identity, so the same text pasted into two
    messages is two rows and forgetting one message leaves the other's paste alone.
    """
    from mnemosyne.experience.receipts import source_segment_id
    from mnemosyne.models import Evidence
    from mnemosyne.security import TrustTier

    return Evidence(
        tenant_id=tenant_id, user_id=user_id, actor="external", source_type="pasted_content", content=block,
        document_segment_id=source_segment_id(tenant_id, user_id, session_id or "", "pasted:" + (message_cid or "")),
        session_id=session_id, trust_tier=max(int(TrustTier.LOW), int(trust_tier)),
        metadata={"reality_class": "externally_suggested",
                  **({"source_evidence_cid": message_cid} if message_cid else {}), **(metadata or {})},
        access_policy=access_policy or {"tenant": tenant_id, "allow_principals": [user_id]}, **fields,
    )


_OPENER = re.compile(rf"<(?P<tag>pasted_content|{_TAGS})\b[^>]*?(?P<self>/)?>", re.I)


def split_turn(text: str | None) -> tuple[str, list[str]]:
    """Return what the person typed and the blocks they pasted, without host envelopes.

    Whichever element opens first owns the text up to its own closing tag. A paste is
    opaque, so a host tag quoted inside one cannot swallow the words after it, and a
    pasted_content tag mentioned inside a host envelope is host text, not a paste.
    """
    if not text:
        return "", []
    kept: list[str] = []
    blocks: list[str] = []
    position = 0
    while (opener := _OPENER.search(text, position)) is not None:
        tag = opener.group("tag").lower()
        if opener.group("self"):
            end = opener.end()
            kept.append(text[position:end])
        else:
            close = re.compile(rf"</{re.escape(tag)}\b[^>]*>", re.I).search(text, opener.end())
            end = close.end() if close else len(text)
            if tag == "pasted_content":
                kept.append(text[position:opener.start()] + "\n")
                if body := text[opener.end():close.start() if close else len(text)].strip():
                    blocks.append(body)
            else:
                kept.append(text[position:end])  # removed with everything in it by strip_host_envelopes
        position = end
    kept.append(text[position:])
    return strip_host_envelopes("".join(kept)), blocks


def own_words(text: str | None) -> str:
    """What the person typed: ``text`` without host envelopes or pasted blocks."""
    return split_turn(text)[0]
