"""Model-visible advisor text must not hard-code a model (it named GLM-5.2 744B,
so a self-consulting Qwen was told it was asking GLM and got itself)."""
import re
from unittest import mock

import tools.consult_advisor as ca

_HARDCODED = re.compile(r"glm|744b|colibri", re.I)


def test_description_and_system_prompt_are_generic():
    assert not _HARDCODED.search(ca.definition["function"]["description"])
    assert not _HARDCODED.search(ca._ADVISOR_SYSTEM)
    assert "30-50x" not in ca.definition["function"]["description"]


def test_label_self_consult_says_same_model():
    with mock.patch.object(ca, "_load_cfg", return_value={"llm": {"model": "qwen-4"}}):
        assert "same model as you" in ca._advisor_label({"model": "qwen-4"})


def test_label_names_configured_advisor():
    cfg = {"advisor": {"base_url": "http://127.0.0.1:9000", "model": "big-model"}}
    with mock.patch.object(ca, "_load_cfg", return_value=cfg):
        assert ca._advisor_label({"model": "big-model"}) == "the advisor model (big-model)"


def test_disabled_and_unreachable_results_are_generic():
    with mock.patch.object(ca, "_read_role", return_value={"enabled": False}):
        assert not _HARDCODED.search(ca.consult_advisor("q?"))
    a = {"enabled": True, "base_url": "http://127.0.0.1:1", "model": "m",
         "max_calls_per_task": 3, "max_tokens": 8, "prefill_token_budget": 100}
    with mock.patch.object(ca, "_read_role", return_value=a), \
         mock.patch.object(ca, "_chat_full", side_effect=ConnectionError("x")), \
         mock.patch.object(ca, "_output", lambda *_: None), \
         mock.patch.object(ca, "_session_call_count", 0):
        out = ca.consult_advisor("q?")
    assert "unreachable" in out and not _HARDCODED.search(out)


def test_label_does_not_claim_the_default_model_id():
    cfg = {"advisor": {"base_url": "http://127.0.0.1:9000"}}
    with mock.patch.object(ca, "_load_cfg", return_value=cfg):
        assert ca._advisor_label({"model": "glm-5.2"}) == "the advisor model"
