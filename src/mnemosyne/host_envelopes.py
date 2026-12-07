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
    # Codex
    "environment_context",
    "user_instructions",
    "turn_aborted",
)

_TAGS = "|".join(re.escape(tag) for tag in HOST_ENVELOPE_TAGS)
_PAIRED = re.compile(rf"<(?P<tag>{_TAGS})\b[^>]*>.*?</(?P=tag)\s*>", re.I | re.S)
_SELF_CLOSING = re.compile(rf"<(?:{_TAGS})\b[^>]*/>", re.I)
# An envelope cut off by a host's truncation still starts with its open tag.
_UNTERMINATED = re.compile(rf"<(?:{_TAGS})\b[^>]*>.*\Z", re.I | re.S)
_NOTICE_BANNER = re.compile(
    r"^\s*\[(?:SYSTEM NOTIFICATION|SYSTEM NOTICE)[^\]]*\][^\n]*(?:\n|$)", re.I | re.M
)


def strip_host_envelopes(text: str | None) -> str:
    """Return ``text`` without host envelopes; empty when nothing human remains."""
    if not text:
        return ""
    cleaned = _PAIRED.sub("", text)
    cleaned = _SELF_CLOSING.sub("", cleaned)
    cleaned = _UNTERMINATED.sub("", cleaned)
    cleaned = _NOTICE_BANNER.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def is_host_envelope_only(text: str | None) -> bool:
    """True when ``text`` is non-empty but contains no human-authored content."""
    return bool(text and text.strip()) and not strip_host_envelopes(text)
