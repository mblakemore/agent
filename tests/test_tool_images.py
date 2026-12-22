"""Images from tools: read_file attaches an image as an ImageResult, agent.py stores
it on the tool message as `_images` (content stays a string), anthropic_wire sends it
as image blocks inside the tool_result, token_utils counts it, the request signature
hashes it, and LlamacppBackend leaves it off the wire."""

import base64
import io
import logging
import os
import struct
import sys
import zlib

import pytest

import agent
import anthropic_wire as w
import llm_backend
import token_utils
from tools import file as file_tool
from tools import read_file as read_file_tool

log = logging.getLogger("test_tool_images")


def _png_bytes(width=4, height=3):
    """A valid RGB PNG built without Pillow."""
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    raw = b"".join(b"\x00" + b"\x80\x40\x20" * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


# ── read_file ───────────────────────────────────────────────────────────


def test_small_png_without_pillow_is_attached_as_is(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)   # import PIL raises ImportError
    p = tmp_path / "dot.png"
    p.write_bytes(_png_bytes(4, 3))
    out = read_file_tool.fn(str(p))
    assert isinstance(out, str) and isinstance(out, file_tool.ImageResult)
    assert out.startswith("[image dot.png 4x3 PNG") and "attached" in out
    assert len(out) < 200
    [im] = out.images
    assert im["media_type"] == "image/png" and (im["width"], im["height"]) == (4, 3)
    assert base64.b64decode(im["data"]) == p.read_bytes()


def test_oversized_image_without_pillow_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)
    monkeypatch.setattr(file_tool, "IMAGE_MAX_BYTES", 10)
    p = tmp_path / "big.png"
    p.write_bytes(_png_bytes(4, 3))
    out = read_file_tool.fn(str(p))
    assert out.startswith("Error:") and "Pillow" in out
    assert not hasattr(out, "images")


def test_small_png_with_pillow(tmp_path):
    pytest.importorskip("PIL")
    p = tmp_path / "dot.png"
    p.write_bytes(_png_bytes(5, 2))
    out = file_tool.fn(action="read", path=str(p))
    [im] = out.images
    assert im["media_type"] == "image/png" and (im["width"], im["height"]) == (5, 2)


def test_large_jpeg_is_downscaled_under_the_caps(tmp_path):
    Image = pytest.importorskip("PIL.Image")
    p = tmp_path / "big.jpg"
    noise = Image.frombytes("RGB", (4000, 3000), os.urandom(4000 * 3000 * 3))
    noise.save(p, format="JPEG", quality=95)
    assert p.stat().st_size > file_tool.IMAGE_MAX_BYTES   # the cap is really exercised
    out = read_file_tool.fn(str(p))
    [im] = out.images
    data = base64.b64decode(im["data"])
    assert len(data) <= file_tool.IMAGE_MAX_BYTES
    with Image.open(io.BytesIO(data)) as back:
        assert max(back.size) <= file_tool.IMAGE_MAX_SIDE
        assert back.size == (im["width"], im["height"]) == (1568, 1176)
    assert "scaled from 4000x3000" in out


def test_undecodable_image_is_an_error(tmp_path):
    pytest.importorskip("PIL")
    p = tmp_path / "broken.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"junk" * 10)
    out = read_file_tool.fn(str(p))
    assert out.startswith("Error:") and "image" in out


# ── wire ────────────────────────────────────────────────────────────────

_IMG = {"media_type": "image/png", "data": "QUFBQQ==", "width": 4, "height": 3}


def _history(tool_msg):
    return [{"role": "user", "content": "look"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
            tool_msg]


def test_tool_message_with_images_becomes_text_then_image_blocks():
    msg = {"role": "tool", "tool_call_id": "t1", "name": "read_file",
           "content": "[image a.png 4x3 PNG]", w.IMAGES_KEY: [_IMG]}
    _, msgs, _ = w.openai_to_anthropic(_history(msg))
    [block] = msgs[-1]["content"]
    assert block["type"] == "tool_result" and block["tool_use_id"] == "t1"
    assert block["content"] == [
        {"type": "text", "text": "[image a.png 4x3 PNG]"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUFBQQ=="}},
    ]
    assert "is_error" not in block


def test_tool_message_without_images_is_unchanged():
    msg = {"role": "tool", "tool_call_id": "t1", "name": "read_file", "content": "contents"}
    _, msgs, _ = w.openai_to_anthropic(_history(msg))
    assert msgs[-1]["content"] == [{"type": "tool_result", "tool_use_id": "t1", "content": "contents"}]


# ── token count, request signature, llama.cpp ───────────────────────────


def test_token_count_includes_images():
    base = token_utils.count_tokens_from_message({"role": "tool", "content": "x" * 300})
    with_img = token_utils.count_tokens_from_message(
        {"role": "tool", "content": "x" * 300, "_images": [{**_IMG, "width": 1500, "height": 750}]})
    assert with_img - base == 1500
    assert token_utils.count_image_tokens({"media_type": "image/png", "data": "x"}) == 1600


def test_request_signature_hashes_images():
    m = {"role": "tool", "tool_call_id": "t1", "content": "[image]"}
    a = agent._request_signature([{**m, "_images": [_IMG]}], [])
    b = agent._request_signature([m], [])
    c = agent._request_signature([{**m, "_tokens": 5}], [])
    assert a[1] != b[1] and b[1] == c[1]


def test_llamacpp_body_drops_images_and_keeps_others():
    body = {"model": "m", "messages": [{"role": "user", "content": "u"},
                                       {"role": "tool", "content": "[image]", "_images": [_IMG]}]}
    out = llm_backend._drop_tool_images(body)
    assert out["messages"][1] == {"role": "tool", "content": "[image]"}
    assert body["messages"][1]["_images"] == [_IMG]          # the history is not mutated
    plain = {"messages": [{"role": "user", "content": "u"}]}
    assert llm_backend._drop_tool_images(plain) is plain


def test_llamacpp_stream_chat_sends_no_images(monkeypatch):
    sent = {}

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            pass

    def _post(url, json=None, **kw):
        sent["body"] = json
        return _Resp()
    monkeypatch.setattr(llm_backend.requests, "post", _post)
    be = llm_backend.LlamacppBackend({"base_url": "http://127.0.0.1:1"})
    be.stream_chat(log, json={"messages": [{"role": "tool", "content": "t", "_images": [_IMG]}]})
    assert "_images" not in sent["body"]["messages"][0]


# ── agent dispatch ──────────────────────────────────────────────────────


def _tool_delta(idx, tid, name, args):
    return {"choices": [{"index": 0, "delta": {"tool_calls": [
        {"index": idx, "id": tid, "type": "function", "function": {"name": name, "arguments": args}}]}}]}


def _final(finish):
    return {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5}}


def test_image_result_is_stored_beside_string_content(agent_loop_mocks, monkeypatch):
    spilled = []
    monkeypatch.setattr(agent, "_spill_tool_result", lambda *a, **k: spilled.append(a) or "spilled")
    big = {**_IMG, "data": "A" * 400_000}           # far over any text cap: must not spill
    calls = []

    def _shot(**kw):
        calls.append(kw)
        return file_tool.ImageResult("[image s.png 4x3 PNG, attached]", [big])
    monkeypatch.setitem(agent.MAP_FN, "read_file", _shot)
    monkeypatch.setitem(agent.MAP_FN, "exec_command", lambda **kw: "plain")
    agent_loop_mocks.script(
        [_tool_delta(0, "t1", "read_file", '{"path": "s.png"}'), _final("tool_calls")],
        [_tool_delta(0, "t2", "exec_command", '{"command": "ls"}'), _final("tool_calls")],
    )
    history = [{"role": "user", "content": "look at s.png"}]
    agent.run_agent_single(history, {"text": "", "up_to": 0}, [], log)
    assert calls
    tool_msgs = [m for m in history if m["role"] == "tool"]
    img_msg = next(m for m in tool_msgs if m["tool_call_id"] == "t1")
    assert type(img_msg["content"]) is str
    assert img_msg["content"] == "[image s.png 4x3 PNG, attached]"
    assert img_msg[w.IMAGES_KEY] == [big]
    plain = next(m for m in tool_msgs if m["tool_call_id"] == "t2")
    assert w.IMAGES_KEY not in plain                  # images do not leak to the next call
    assert spilled == []


# ── Overflow: images go before messages ─────────────────────────────────


def _shot_msg(i, image=_IMG):
    return {"role": "tool", "tool_call_id": f"s{i}", "name": "read_file",
            "content": f"[image {i}]", "_tokens": 9, w.IMAGES_KEY: [dict(image)]}


def test_detach_images_keeps_the_newest_then_takes_it_and_respects_the_window():
    import memory_pressure as mp
    h = [_shot_msg(0), _shot_msg(1), {"role": "user", "content": "x"}, _shot_msg(2), _shot_msg(3)]
    assert mp.detach_images(h, 1) == 2
    assert w.IMAGES_KEY in h[0] and w.IMAGES_KEY in h[4]     # outside the window; the newest
    for m in (h[1], h[3]):
        assert w.IMAGES_KEY not in m and "_tokens" not in m and "detached" in m["content"]
    assert mp.detach_images(h, 1) == 1 and w.IMAGES_KEY not in h[4]
    assert mp.detach_images(h, 1) == 0


def test_an_overflow_from_recent_images_recovers_without_dropping_messages(agent_loop_mocks, monkeypatch):
    """Two 3.7 MB images in the last messages passed the gateway's 5.5 MB limit; ten
    rounds of dropping the oldest messages never reached them (2026-12-22)."""
    big = {**_IMG, "data": "A" * 3_700_000}
    history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"} for i in range(40)]
    for i in (1, 2):
        history += [{"role": "assistant", "content": None, "tool_calls": [
            {"id": f"s{i}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
            _shot_msg(i, big)]
    history.append({"role": "user", "content": "go on"})
    sent = []

    def _gateway(*a, **kw):
        msgs = kw["json"]["messages"]
        images = [im for m in msgs for im in m.get(w.IMAGES_KEY) or []]
        sent.append((len(msgs), len(images)))
        if sum(len(im["data"]) for im in images) > 5_500_000:
            raise agent.ContextOverflowError("over the payload limit")
        return iter([{"choices": [{"index": 0, "delta": {"content": "done"}}]}, _final("stop")])
    monkeypatch.setattr(agent, "_llm_request", _gateway)
    result = agent.run_agent_single(history, {"text": "", "up_to": 0}, [], log)
    assert result == "done"
    assert [n for _, n in sent[:2]] == [2, 1] and sent[0][0] == sent[1][0]   # no message dropped
