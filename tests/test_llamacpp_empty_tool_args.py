"""llama.cpp refuses a replayed tool call whose ``arguments`` is empty (HTTP 500 "Failed to
parse tool call arguments as JSON"): the request sent to a llamacpp backend says ``{}`` instead."""

from unittest.mock import MagicMock, patch

from llm_backend import LlamacppBackend, _empty_tool_args_to_object


def _body(args):
    return {"messages": [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": "1", "type": "function", "function": {"name": "wait", "arguments": args}}]},
        {"role": "tool", "tool_call_id": "1", "content": "ok"},
    ]}


def test_empty_and_blank_arguments_become_object():
    for a in ("", "  ", None):
        out = _empty_tool_args_to_object(_body(a))
        assert out["messages"][1]["tool_calls"][0]["function"]["arguments"] == "{}"


def test_input_is_not_mutated_and_real_arguments_are_kept():
    b = _body("")
    _empty_tool_args_to_object(b)
    assert b["messages"][1]["tool_calls"][0]["function"]["arguments"] == ""
    good = _body('{"a": 1}')
    assert _empty_tool_args_to_object(good) is good


def test_stream_chat_sends_the_fixed_body():
    be = LlamacppBackend({"base_url": "http://x", "model": "m"})
    resp = MagicMock(status_code=200)
    with patch("llm_backend.requests.post", return_value=resp) as post:
        be.stream_chat(MagicMock(), json=_body(""))
    sent = post.call_args.kwargs["json"]
    assert sent["messages"][1]["tool_calls"][0]["function"]["arguments"] == "{}"
