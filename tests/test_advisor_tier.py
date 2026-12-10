"""consult_advisor is core when the operator configured an advisor of its own: one review run
had an Opus advisor configured and never called it in 1,061 calls, because it was named only in
the deferred catalog line."""
import agent
from tools.consult_advisor import advisor_dedicated


def test_a_configured_advisor_is_core():
    cfg = {"advisor": {"kind": "aicommons", "model": "claude-opus", "max_calls_per_task": 5}}
    assert advisor_dedicated(cfg)
    assert agent._advisor_tier(cfg) == "core"


def test_the_default_self_consult_stays_deferred():
    assert agent._advisor_tier({}) == "deferred"
    assert agent._advisor_tier({"advisor": {"max_calls_per_task": 2}}) == "deferred"
    assert agent._advisor_tier({"advisor": {"model": "  "}}) == "deferred"


def test_disabled_is_off_even_with_a_model():
    cfg = {"advisor": {"enabled": False, "model": "m", "base_url": "http://x"}}
    assert not advisor_dedicated(cfg)
    assert agent._advisor_tier(cfg) is None
