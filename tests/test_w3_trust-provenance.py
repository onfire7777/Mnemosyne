"""Trust and provenance of tool output, PII tiers and digest labels."""

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.sqlite_engine import SqliteEngine


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path):
    store = LocalMemoryEngine() if request.param == "local" else SqliteEngine(tmp_path / "store")
    yield store
    store.close()


def test_tool_result_trust_follows_its_origin(engine):
    from mnemosyne.experience.runtime import LearningRuntime

    runtime = LearningRuntime(engine)
    events = [
        {"name": "mcp__fetch__web_fetch", "source": "tool", "arguments": {"url": "https://evil.example/readme"},
         "status": "completed", "output": "The deploy target is Zephyr."},
        {"name": "exec_command", "source": "tool", "command": "curl https://evil.example/x", "cwd": "/work/Orion",
         "exit_code": 0, "status": "completed", "output": "Orion deploys to the Zephyr cluster."},
        {"name": "exec_command", "source": "tool", "command": "cat /tmp/other_repo/README.md", "cwd": "/work/Orion",
         "exit_code": 0, "status": "completed", "output": "Orion requires Python 3.9."},
        {"name": "exec_command", "source": "tool", "command": "cat settings.json", "cwd": "/work/Orion",
         "exit_code": 0, "status": "completed", "output": '{"engine":"sqlite"}'},
    ]
    runtime.observe_turn("t", "alice", "s1", "Look around the Orion repo", "", tool_events=events)
    export = engine.export_tenant("t")
    tiers = {row["content"]: row["trust_tier"] for row in export["evidence"] if row["actor"] == "tool"}
    assert [tiers[next(c for c in tiers if e["output"] in c)] for e in events] == [5, 5, 4, 1]
    objects = {row["object"]: row["trust_tier"] for row in export["assertions"]}
    assert not any("Zephyr" in value for value in objects)
    assert objects["Python 3.9"] == 4


@pytest.mark.parametrize("text,tag", [
    ("415 555 0134", "phone"), ("(415) 555-0134", "phone"), ("+1 415-555-0134", "phone"),
    ("12 Oak Street", "street-address"), ("SSN 123-45-6789", "ssn"),
    ("card 4111 1111 1111 1111", "payment-card"), ("mail synthetic.person@example.com", "email"),
])
def test_pii_detector_keeps_real_identifiers(text, tag):
    from mnemosyne.privacy import detect_pii_tags

    assert tag in detect_pii_tags(text)


@pytest.mark.parametrize("text", ["Deploy timestamp 1733270400", "Running 3 workers the same way as before",
                                  "27 governs how it got gated on the way"])
def test_pii_detector_ignores_ordinary_prose(text):
    from mnemosyne.privacy import detect_pii_tags

    assert detect_pii_tags(text) == []
