"""A 32k llama.cpp server (measured 2026-12-26): the window kept 2,701 of 27,852 tokens
for the conversation, and the summary gate, a share of ctx_size, could never open, so what
left the window was simply gone."""
import logging
from unittest.mock import MagicMock, patch

import pytest

import agent
import context_window as cw
import summarize

log = logging.getLogger("t")
CTX, TOOLS = 27852, 4262


@pytest.fixture(autouse=True)
def _echo(monkeypatch):
    monkeypatch.setattr(cw, "TOOLS_TOKENS", TOOLS)
    monkeypatch.setattr(cw, "TOKEN_CAL", {"ratio": 1.0, "n": 0, "last_logged": 1.0})
    monkeypatch.setattr(cw, "estimate_tokens", lambda m: m.get("n", 1))


def _msgs(count, n):
    return [{"role": "user" if i == 0 else "assistant", "content": f"m{i}", "n": n} for i in range(count)]


def test_reply_reserve_is_at_most_a_quarter():
    assert cw.context_budget(CTX, 16384) == CTX - TOOLS - 2 * (CTX // 4)
    assert cw.context_budget(CTX, 4096) == 12531


@pytest.mark.parametrize("ctx,mt", [(74854, 16384), (85000, 16384), (100000, 4096)])
def test_larger_contexts_keep_their_budget(ctx, mt):
    assert cw.context_budget(ctx, mt) == ctx - TOOLS - mt - ctx // 4


def test_warning_only_for_a_small_window():
    assert "small context" in cw.small_window_warning(16000, 16384)
    assert cw.small_window_warning(CTX, 4096) is None
    assert cw.small_window_warning(85000, 16384) is None


def test_pressure_counts_what_left_the_window():
    assert cw.summary_pressure(_msgs(1, 10), _msgs(9, 100), 1000) == (0.91, 0.9)
    assert cw.summary_pressure(_msgs(2, 100), [], 1000) == (0.2, 0.0)
    assert cw.summary_pressure([], _msgs(1, 1), 0) == (1.0, 1.0)


def _kicked(history, monkeypatch, threshold=12):
    summarizer = MagicMock(is_running=False)
    summarizer.pending_up_to.return_value = None
    resp = MagicMock()
    resp.iter_lines.return_value = [b"data: [DONE]"]
    monkeypatch.delenv("AGENT_SUMMARY_UTIL_THRESHOLD", raising=False)
    monkeypatch.setattr(cw, "MAX_CONTEXT_MESSAGES", 61)
    monkeypatch.setattr(agent, "_main_backend",
                        MagicMock(kind="llamacpp", model="m", honours_system=True, base_url="http://x"))
    with patch("agent._llm_request", return_value=resp), patch("agent._emit"), \
         patch("agent._save_checkpoint"), patch("agent._NUDGE_ENABLED", False), \
         patch("summarize.SUMMARY_THRESHOLD", threshold):
        agent.run_agent_single(history, {"text": "", "up_to": 0}, [], log, max_tokens=4096, ctx_size=CTX,
                               async_summarizer=summarizer)
    return summarizer.kick.call_args


def test_an_overfull_small_window_is_summarized_at_the_default_gate(monkeypatch):
    call = _kicked(_msgs(40, 600), monkeypatch)       # 24k tokens, 12.5k fit
    assert call is not None and call[0][2] >= 12


def test_a_few_large_messages_leaving_are_summarized_below_the_message_count(monkeypatch):
    call = _kicked(_msgs(6, 5000), monkeypatch)       # 2 fit; 4 of 5,000 tokens left
    assert call is not None and call[0][2] < 12


def test_a_quarter_of_the_window_leaving_is_enough(monkeypatch):
    call = _kicked(_msgs(4, 3500), monkeypatch)       # 3 fit; one of 3,500 left (28%)
    assert call is not None and call[0][2] == 1


def test_a_window_with_room_is_not_summarized(monkeypatch):
    assert _kicked(_msgs(10, 100), monkeypatch) is None
