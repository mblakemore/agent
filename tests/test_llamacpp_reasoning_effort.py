"""llama.cpp `reasoning_effort`: a role's effort is sent mapped to the nearest level the
server's chat template supports (/props chat_template_caps, cached), and nothing is sent
when no effort is set, thinking is off, the server does not report support, or /props fails."""

from unittest.mock import MagicMock, patch

import requests

from llm_backend import LlamacppBackend, nearest_reasoning_level

QWEN_CAPS = {
    "supports_reasoning_effort": True,
    "reasoning_effort_levels": ["low", "high", "xhigh"],
    "reasoning_effort_rejected": ["minimal", "medium", "max"],
}


def _props(caps):
    return MagicMock(status_code=200, json=MagicMock(return_value={"chat_template_caps": caps}))


def _backend(**cfg):
    return LlamacppBackend({"base_url": "http://x", "model": "m", **cfg})


def test_nearest_level_mapping_against_qwen_caps():
    levels = QWEN_CAPS["reasoning_effort_levels"]
    assert nearest_reasoning_level("low", levels) == "low"
    assert nearest_reasoning_level("medium", levels) == "high"   # tie low/high goes up
    assert nearest_reasoning_level("high", levels) == "high"
    assert nearest_reasoning_level("xhigh", levels) == "xhigh"
    assert nearest_reasoning_level("max", levels) == "xhigh"


def test_nearest_level_edge_cases():
    assert nearest_reasoning_level("max", ["low", "medium", "high"]) == "high"
    assert nearest_reasoning_level("low", ["none", "high"]) == "high"   # "none" never picked
    assert nearest_reasoning_level("low", []) is None
    assert nearest_reasoning_level("bogus", ["low"]) is None
    assert nearest_reasoning_level("high", ["weird"]) is None


def test_effort_read_from_backend_config():
    assert _backend(effort="High").effort == "high"
    assert _backend().effort == ""


def test_maps_and_caches_props():
    b = _backend()
    with patch("llm_backend.requests.get", return_value=_props(QWEN_CAPS)) as g:
        assert b.reasoning_extras("medium", thinking=True) == {"reasoning_effort": "high"}
        assert b.reasoning_extras("low", thinking=True) == {"reasoning_effort": "low"}
        assert b.reasoning_extras("max", thinking=True) == {"reasoning_effort": "xhigh"}
    assert g.call_count == 1
    assert g.call_args.args[0] == "http://x/props"


def test_no_effort_sends_nothing_and_skips_props():
    b = _backend()
    with patch("llm_backend.requests.get") as g:
        assert b.reasoning_extras("", thinking=True) == {}
        assert b.reasoning_extras(None, thinking=True) == {}
    g.assert_not_called()


def test_thinking_off_sends_nothing():
    b = _backend()
    with patch("llm_backend.requests.get", return_value=_props(QWEN_CAPS)) as g:
        assert b.reasoning_extras("high", thinking=False, budget=512) == {}
    g.assert_not_called()


def test_caps_missing_or_unsupported_sends_nothing():
    for caps in ({}, {"supports_tool_calls": True},
                 {"supports_reasoning_effort": False, "reasoning_effort_levels": ["low"]}):
        b = _backend()
        with patch("llm_backend.requests.get", return_value=_props(caps)):
            assert b.reasoning_extras("high", thinking=True) == {}


def test_props_failure_sends_nothing_and_backs_off():
    b = _backend()
    with patch("llm_backend.requests.get",
               side_effect=requests.ConnectionError("down")) as g:
        assert b.reasoning_extras("high", thinking=True) == {}
        assert b.reasoning_extras("high", thinking=True) == {}
    assert g.call_count == 1          # not re-probed on every request
    with patch("llm_backend.requests.get", return_value=MagicMock(status_code=404)):
        assert _backend().reasoning_extras("high", thinking=True) == {}


def test_thinking_budget_tokens():
    b = _backend()
    with patch("llm_backend.requests.get", return_value=_props(QWEN_CAPS)):
        assert b.reasoning_extras(None, thinking=True, budget=2048) == {"thinking_budget_tokens": 2048}
        assert b.reasoning_extras("low", thinking=True, budget=0) == {
            "reasoning_effort": "low", "thinking_budget_tokens": 0}
        assert b.reasoning_extras(None, thinking=True, budget=-1) == {}
        assert b.reasoning_extras(None, thinking=True, budget="9") == {}
        assert b.reasoning_extras(None, thinking=True, budget=True) == {}


# ── Through the main loop: the request body agent.py sends ──

import json  # noqa: E402
import logging  # noqa: E402

import agent  # noqa: E402


def _main_loop_body(effort, thinking, caps=QWEN_CAPS, **gen_keys):
    gen = {"temperature": 0.7, "top_p": 0.9, "top_k": 40, "presence_penalty": 0.0,
           "enable_thinking": thinking, **gen_keys}
    if thinking is None:
        del gen["enable_thinking"]
    cfg = {"llm": {"model": "test-model"}, "generation": gen,
           "context": {"max_tokens": 4096, "ctx_size": 32768}}
    resp = MagicMock(status_code=200)
    resp.iter_lines.return_value = [
        f"data: {json.dumps({'choices': [{'delta': {'content': 'ok'}}]})}".encode(),
        b"data: [DONE]"]
    backend = _backend()
    with patch("agent._emit"), patch("agent._llm_request", return_value=resp) as llm, \
            patch("agent._config") as mc, patch("agent._main_backend", backend), \
            patch("agent._get_effort_for_role", return_value=effort), \
            patch("llm_backend.requests.get", return_value=_props(caps)), \
            patch("llm_backend.maybe_fold_system", side_effect=lambda m, b, log: m):
        mc.get.side_effect = lambda k, d=None: d
        mc.__getitem__.side_effect = lambda k: cfg.get(k)
        agent.run_agent_single([{"role": "user", "content": "hi"}], {"text": "", "up_to": 0},
                               [], logging.getLogger("t"))
    call = llm.call_args_list[0]
    return call.kwargs.get("json") or call.args[-1]


def test_main_loop_sends_mapped_effort():
    body = _main_loop_body("medium", True)
    assert body["reasoning_effort"] == "high"
    assert body["chat_template_kwargs"] == {"enable_thinking": True}


def test_main_loop_body_unchanged_without_effort():
    plain = _main_loop_body("", True)
    assert "reasoning_effort" not in plain
    off = _main_loop_body("high", False)
    assert "reasoning_effort" not in off
    unsupported = _main_loop_body("high", True, caps={})
    assert "reasoning_effort" not in unsupported
    assert set(plain) == set(unsupported)


def test_thinking_is_on_by_default():
    import agent_config
    assert agent_config.DEFAULTS["generation"]["enable_thinking"] is True
    assert _main_loop_body("", None)["chat_template_kwargs"] == {"enable_thinking": True}
    off = _main_loop_body("", False)
    assert off["chat_template_kwargs"] == {"enable_thinking": False}
    assert "thinking_budget_tokens" not in off


def test_thinking_is_capped_at_half_the_reply_unless_set():
    """A think that fills max_tokens leaves an empty turn, so an unset cap is not no cap."""
    body = _main_loop_body("", True)
    assert body["thinking_budget_tokens"] == body["max_tokens"] // 2 > 0
    # beside enable_thinking, where a hand-written config puts it
    assert _main_loop_body("", True, thinking_budget_tokens=500)["thinking_budget_tokens"] == 500
    assert "thinking_budget_tokens" not in _main_loop_body("", True, thinking_budget_tokens=-1)


def test_llamacpp_block_wins_over_generation():
    import agent_config
    cfg = {"generation": {"thinking_budget_tokens": 1},
           "llamacpp": {"generation": {"thinking_budget_tokens": 2}}}
    with patch.dict(agent_config.DEPS, {"config": lambda: cfg}):
        assert agent_config.thinking_budget(100) == 2
