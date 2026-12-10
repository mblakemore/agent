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
