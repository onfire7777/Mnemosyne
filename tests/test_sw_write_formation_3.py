"""Write-path follow-ups: directive chains, transition verbs, sentiment antonyms, role tails."""

import pytest

from mnemosyne.memory_formation import direct_user_clauses


@pytest.mark.parametrize("text,expected", [
    ("Never commit directly to main; always open a branch first.",
     ["Never commit directly to main", "always open a branch first."]),
    ("Never commit to main. Always open a branch first.", ["Never commit to main.", "Always open a branch first."]),
    ("Always use uv; never pip.", ["Always use uv", "never pip."]),
    ("Never mind.", []),
    ("Never commit to main. Never mind.", ["Never commit to main."]),
])
def test_rule_following_an_owned_directive_is_kept(text, expected):
    assert direct_user_clauses(text, include_directives=True) == expected
    assert direct_user_clauses(text) == []
