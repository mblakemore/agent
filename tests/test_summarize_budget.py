"""The summary prompt states the same budget, in the same unit, that condense_summary enforces."""
from unittest.mock import patch

import summarize


def test_prompt_states_the_character_budget():
    with patch.object(summarize, "SUMMARY_MAX_CHARS", 3000):
        p = summarize.build_summary_prompt("", [{"role": "user", "content": "hi"}])
    assert "at most 2400 characters" in p and "400 words" not in p


def test_budget_follows_the_config():
    with patch.object(summarize, "SUMMARY_MAX_CHARS", 10000):
        p = summarize.build_summary_prompt("old", [{"role": "user", "content": "hi"}])
    assert "at most 8000 characters" in p
