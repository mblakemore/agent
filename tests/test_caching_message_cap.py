"""On a prompt-caching backend with a large detected window, the shipped 30-message cap is scaled
like /setup calibrate does, so evictions follow the token budget rather than a message count."""
import agent


def test_default_cap_scales_with_a_large_window():
    assert agent._caching_message_cap(30, 200_000) == 416
    assert agent._caching_message_cap(30, 1_000_000) == 500


def test_a_configured_cap_is_kept():
    assert agent._caching_message_cap(60, 200_000) is None
    assert agent._caching_message_cap("x", 200_000) is None


def test_a_small_window_keeps_the_default():
    assert agent._caching_message_cap(30, 12_000) is None
    assert agent._caching_message_cap(30, 0) is None


def test_a_cap_the_config_file_sets_is_kept_even_at_the_default_value(tmp_path, monkeypatch):
    import json
    import agent_config
    assert agent._caching_message_cap(30, 200_000, explicit=True) is None
    (tmp_path / ".agent").mkdir()
    (tmp_path / ".agent" / "config.json").write_text(json.dumps({"context": {"max_context_messages": 30}}))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(agent_config, "USER_SET", set())
    agent_config.load()
    assert ("context", "max_context_messages") in agent_config.USER_SET
    assert ("context", "ctx_size") not in agent_config.USER_SET
