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
