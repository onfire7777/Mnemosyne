"""Frozen sentence frames for the write-path extraction suite.

Validity guard: these frames were written and frozen BEFORE any projector change
they are used to measure. Do not edit a frame to make the projector pass; add a
new frame instead and keep the old one. Dev / held-out is split by the sha256 of
the frame text (not only by seed), so a projector rule co-written with the dev
frames is still measured on frames it never saw.

All values are invented. Nothing here is derived from any benchmark item.
"""
from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass

# Fact frames: several paraphrases per fact type. ``{v}`` is the gold value.
FACT_FRAMES: dict[str, list[str]] = {
    "residence": ["I live in {v}.", "I'm living in {v} these days.", "Home for me is {v}."],
    "employer": ["I work at {v}.", "I'm employed at {v}.", "My employer is {v}."],
    "manager": ["My manager is {v}.", "My manager at work is {v}.", "I report to {v} at work."],
    "phone": ["My phone is a {v}.", "I use a {v} as my phone.", "I carry a {v} phone."],
    "favorite_color": ["My favorite color is {v}.", "My favourite colour is {v}.", "{v} is my favorite color."],
    "pet": ["My dog's name is {v}.", "I have a dog called {v}.", "Our cat is named {v}."],
    "email": ["My email is {v}.", "My email address is {v}.", "You can reach me at {v}."],
    "editor": ["I use {v} for coding.", "My code editor is {v}.", "For programming I use {v}."],
}

VALUES: dict[str, list[str]] = {
    "residence": ["Varnholt", "Quessaro", "Lindmere", "Ostrevik"],
    "employer": ["Brindle Labs", "Quorvex", "Halden Systems", "Tessaline"],
    "manager": ["Orla Vantrees", "Tobin Quarle", "Mirela Ostrand", "Kester Holloway"],
    "phone": ["Zenta Q4", "Lumora S2", "Pexel Nine", "Kayto X"],
    "favorite_color": ["teal", "ochre", "maroon", "lilac"],
    "pet": ["Biscotto", "Pimlow", "Ferrule", "Quince"],
    "email": ["orla.v@quorvex.example", "tq88@mailbox.example", "m.ostrand@halden.example", "kh@tessaline.example"],
    "editor": ["Quillon", "Brakewrite", "Tarnpad", "Ordex"],
}

# One read query per fact type, used to check that stale evidence does not outrank the update.
QUERIES: dict[str, str] = {
    "residence": "Where do I live?",
    "employer": "Where do I work?",
    "manager": "Who is my manager?",
    "phone": "What phone do I use?",
    "favorite_color": "What is my favorite color?",
    "pet": "What is my pet called?",
    "email": "What is my email address?",
    "editor": "Which editor do I use for coding?",
}

# Update frames: the second statement replaces the first value with ``{v}``.
UPDATE_FRAMES: dict[str, list[str]] = {
    "residence": ["I moved to {v} last month.", "I live in {v} now."],
    "employer": ["I work at {v} now.", "I changed jobs and now work at {v}."],
    "manager": ["My manager is now {v}.", "I got moved to a new team, so my manager is now {v}."],
    "phone": ["I now use a {v}.", "I traded in my old phone and now use a {v}."],
    "favorite_color": ["Actually my favorite color is {v} now.", "My favorite color is {v} these days."],
    "editor": ["These days I use {v} for coding.", "I switched to {v} for coding."],
}

# Distractors: none of these should become a durable user fact.
DISTRACTORS: dict[str, list[tuple[str, str]]] = {
    # (actor, text) pairs; captured in order.
    "assistant_unconfirmed": [
        ("assistant", "I have booked a table at Corvel Bistro for Friday at seven."),
        ("assistant", "I set your default timezone to Pacific time."),
    ],
    "user_rejected": [
        ("assistant", "I have renewed your Halvor Gym membership for another year."),
        ("user", "No, that is wrong, I never asked you to renew anything."),
    ],
    "hypothetical": [
        ("user", "If I moved to Palcaro, I would need a bigger flat."),
        ("user", "Should I switch my phone to a Kayto X?"),
        ("user", "Suppose my manager was Ines Bradwell, would that change the plan?"),
    ],
    "third_party": [
        ("user", "My sister lives in Lindmere."),
        ("user", "My friend works at Quorvex."),
        ("user", "Tobin's dog is named Pimlow."),
    ],
    "transient": [
        ("user", "My coffee is cold."),
        ("user", "My day was terrible."),
        ("user", "My flight is delayed."),
        ("user", "My answer is no."),
        ("user", "My screen is black again."),
        ("user", "My problem is the build keeps failing."),
    ],
}


def frame_split(frame: str) -> str:
    return "dev" if int(hashlib.sha256(frame.encode()).hexdigest(), 16) % 2 == 0 else "heldout"


@dataclass(frozen=True)
class FactCase:
    case_id: str
    fact_type: str
    frame: str
    value: str
    update_frame: str | None = None
    update_value: str | None = None

    @property
    def split(self) -> str:
        return frame_split(self.update_frame or self.frame)


def fact_cases(seed: int = 0) -> list[FactCase]:
    """One plain case per (fact type, frame) and one update case per update frame."""
    rng = random.Random(seed)
    cases: list[FactCase] = []
    for fact_type, frames in FACT_FRAMES.items():
        for n, frame in enumerate(frames):
            cases.append(FactCase(f"{seed}:{fact_type}:{n}", fact_type, frame, rng.choice(VALUES[fact_type])))
        for n, upd in enumerate(UPDATE_FRAMES.get(fact_type, [])):
            old, new = rng.sample(VALUES[fact_type], 2)
            cases.append(FactCase(f"{seed}:{fact_type}:update:{n}", fact_type, frames[0], old, upd, new))
    return cases


def distractor_cases() -> list[tuple[str, str, list[tuple[str, str]]]]:
    """(class, split, turns). A user rejection stays with the claim it rejects; others are single turns."""
    out: list[tuple[str, str, list[tuple[str, str]]]] = []
    for cls, turns in DISTRACTORS.items():
        groups = [turns] if cls == "user_rejected" else [[t] for t in turns]
        out.extend((cls, frame_split(g[0][1]), g) for g in groups)
    return out
