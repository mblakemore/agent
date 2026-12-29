"""pytest configuration for the test suite.

bedrock proactive quota check (#864): BedrockBackend.__init__ calls
_log_token_usage(), which hits the real gateway.  When quota is over 100%
(as it currently is), the new proactive check in complete()/stream_chat()
raises BedrockBudgetExceeded before the test's own mock can run.  The
``mock_bedrock_token_usage`` fixture below patches get_token_usage() to
return safe data for all bedrock backend/tool_loop/cost_cap test files,
keeping the real quota state out of tests that don't test quota behavior.

file_tool write/append path confinement (#847): the file tool now rejects writes to
paths outside the working directory.  All tests in test_file_tool.py that write to
tempfile.TemporaryDirectory() paths need to run with a cwd that is an ancestor of
those temp paths (or equal to the temp dir itself).

find_symbol path confinement (#856): find_symbol now refuses to search paths outside
cwd.  Most test_find_symbol.py tests use tempfile.mkdtemp() which lives under /tmp,
so we set cwd=/tmp for those tests.  TestFindSymbolPathConfinement tests the
confinement boundary itself and needs cwd=<repo root> so relative happy-path
lookups (path='.', path='tools/find_symbol.py') work correctly.  Classes that search
real repo files (AC1–AC4, etc.) chdir to the resolved repo root so their absolute
_REPO_ROOT / _AGENT_PY lookups satisfy path confinement when pytest is invoked from
a linked worktree (#1013, where CICD builders run pytest from
WORKTREE_ROOT/NNN-slug, a sibling of _REPO_ROOT rather than an ancestor).

search_files path confinement (#863): search_files now refuses to search paths outside
cwd.  Most test_search_files.py tests use tempfile.TemporaryDirectory() which lives
under /tmp, so we set cwd=/tmp for those tests.  TestSearchFilesPathConfinement tests
the confinement boundary itself and needs cwd=<repo root> so that relative
happy-path lookups (path='.', path='tools/') resolve inside cwd, while absolute
outside paths (/etc, /home, ../other) are correctly rejected.

The ``tmp_cwd`` fixture sets cwd=/tmp for test_file_tool.py (except
TestFileNoConfinement).  The ``find_symbol_cwd`` fixture handles the
test_find_symbol.py cwd routing.  The ``search_files_cwd`` fixture handles the
test_search_files.py cwd routing.
"""

import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch
import pytest

# Derived, not hardcoded: this was an absolute path to one machine's checkout, and the two
# os.chdir(_AGENT_REPO) calls below would raise FileNotFoundError anywhere else — so the
# suite only passed for a clone that happened to live at that path. Nothing announced it,
# because on the machine it was written on the two were the same directory.
_AGENT_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# ── F8b: no test reaches a live model endpoint unless it says so ─────────────────────────
# The suite blocked live escapes by convention (patch a wrapper symbol); a refactor moved a
# path off the patched symbol and tests silently hit a live server. This is the structural
# guard: any socket connect to a MODEL port fails loudly unless the test is marked @live.
# Model ports: 8080 (main llama.cpp), 8000 (advisor), 8788 (Claude Code gateway default).
_MODEL_PORTS = {8080, 8000, 8788}


class LiveEndpointGuardError(ConnectionRefusedError, AssertionError):
    """Raised INSTEAD of connecting. It is a ConnectionRefusedError too, so library paths that
    handle 'server down' gracefully (the startup health probe, retry ladders) keep behaving as
    they would against a dead port — the socket is simply never opened — while a code path
    that lets it propagate fails the test loudly with the marker hint."""


def pytest_configure(config):
    config.addinivalue_line("markers", "live: the test intentionally connects to a live model endpoint")
    config.addinivalue_line("markers", "slow: spawns real agent.py subprocess runs (seconds each)")


@pytest.fixture(autouse=True)
def _fresh_cache_lifetimes(monkeypatch, tmp_path_factory):
    """The prompt-cache lifetime record lives in .agent/state and learns from every
    request: tests start from an empty one and write a throwaway file (an absolute
    file name wins over the state directory in _state_path)."""
    import agent as _agent
    monkeypatch.setattr(_agent, "_CACHE_LIFETIMES", {})
    monkeypatch.setattr(_agent, "_CACHE_LIFETIME_FILE",
                        str(tmp_path_factory.mktemp("lifetimes") / "cache_lifetimes.json"))


@pytest.fixture(autouse=True)
def _no_lead_extra(monkeypatch):
    """The kept task and pinned instructions are process globals set by a session's first
    prompt; they lead every trimmed window, so one test's prompt must not reach another's."""
    import agent as _agent
    monkeypatch.setattr(_agent, "_kept_task", "")
    monkeypatch.setattr(_agent, "_pinned_instructions", "")


@pytest.fixture(autouse=True)
def _no_facts_room(monkeypatch):
    """The FACTS room comes on top of `SUMMARY_MAX_CHARS`: tests that set a limit mean the whole
    of it. The tests of the facts set their own."""
    import summarize
    monkeypatch.setattr(summarize, "SUMMARY_FACTS_CHARS", 0)


@pytest.fixture(autouse=True)
def _no_remembered_probes():
    """Roles on one server share a boot probe for two minutes; a test's backend must
    not inherit another test's answer for the same URL and key. Also leaves the boot
    window closed, as it is outside boot."""
    import llm_backend
    llm_backend.forget_probes()
    yield
    llm_backend.forget_probes()


@pytest.fixture(autouse=True)
def _empty_event_bus():
    """A background exec session from an earlier test queues its exit on the event bus
    when it finishes; a test that compares request sequences must not inherit it."""
    import monitor_bus
    monitor_bus.drain()
    yield


@pytest.fixture(autouse=True)
def _no_cache_keepalive(monkeypatch):
    """A run on a caching backend arms a keepalive thread that re-sends the last request
    a minute or more later, into whatever test is running by then. Off by default; the
    keepalive tests turn it on themselves, and any thread left is stopped."""
    import agent as _agent
    monkeypatch.setitem(_agent._config["context"], "cache_keepalive", False)
    yield
    _agent._cache_keepalive_disarm()


@pytest.fixture(autouse=True)
def _no_live_model_connect(request):
    """Fail any unmarked test that opens a socket to a model port. Marked @live → untouched."""
    if request.node.get_closest_marker("live"):
        yield
        return
    import socket
    _orig_connect = socket.socket.connect
    _orig_connect_ex = socket.socket.connect_ex

    def _port_of(address):
        try:
            return int(address[1]) if isinstance(address, (tuple, list)) and len(address) >= 2 else None
        except (TypeError, ValueError):
            return None

    def _guarded(self, address):
        if _port_of(address) in _MODEL_PORTS:
            raise LiveEndpointGuardError(
                f"test tried to connect to a live model port {address!r} without @pytest.mark.live — "
                f"use AGENT_FAKE_BACKEND=1 / kind 'fake', patch the transport, or mark the test @live")
        return _orig_connect(self, address)

    def _guarded_ex(self, address):
        if _port_of(address) in _MODEL_PORTS:
            raise LiveEndpointGuardError(
                f"test tried connect_ex to a live model port {address!r} without @pytest.mark.live")
        return _orig_connect_ex(self, address)

    socket.socket.connect = _guarded
    socket.socket.connect_ex = _guarded_ex
    try:
        yield
    finally:
        socket.socket.connect = _orig_connect
        socket.socket.connect_ex = _orig_connect_ex


def _resolve_repo_root() -> str:
    """Return the absolute path of the main repo root.

    Computed via ``git rev-parse --path-format=absolute --git-common-dir`` so
    it resolves to the **main** repo path even when pytest is invoked from a
    linked worktree (where ``--show-toplevel`` would return the worktree path
    instead). Matches the resolution used by ``tests/test_find_symbol.py``'s
    ``_REPO_ROOT``, so chdir'ing here makes the test file's absolute
    ``_REPO_ROOT`` / ``_AGENT_PY`` paths satisfy ``find_symbol``'s
    path-confinement check (#856).
    """
    common = subprocess.check_output(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=Path(__file__).parent,
        text=True,
    ).strip()
    return str(Path(common).parent)


_REPO_ROOT = _resolve_repo_root()

# test_find_symbol classes that search real repo paths (agent.py, etc.) — these
# must run with cwd = repo root so their _REPO_ROOT / _AGENT_PY paths are inside cwd.
_FIND_SYMBOL_REPO_PATH_CLASSES = {
    "TestFindSymbolAC1",
    "TestFindSymbolAC2",
    "TestFindSymbolAC3",
    "TestFindSymbolAC4",
    "TestFindSymbolInvalidMode",
    "TestFindSymbolInvalidKind",
    "TestFindSymbolEmptyName",
    "TestFindSymbolRegistered",
    "TestFindSymbolNonStringGuards",
}


@pytest.fixture(autouse=True)
def tmp_cwd(request):
    """Set cwd=/tmp for test_file_tool.py tests (except TestFileNoConfinement).

    This makes absolute /tmp/... paths used in existing tests resolve as *inside* cwd,
    because /tmp is an ancestor of all tempfile.mkdtemp() paths.

    TestFileNoConfinement manages its own cwd explicitly and is excluded.
    Only applies to test_file_tool.py.
    """
    if "test_file_tool" not in request.fspath.basename:
        yield
        return

    cls = request.node.cls
    if cls is not None and cls.__name__ == "TestFileNoConfinement":
        yield
        return

    orig = os.getcwd()
    # Use /tmp as cwd so that any /tmp/... path is inside cwd
    os.chdir("/tmp")
    try:
        yield
    finally:
        os.chdir(orig)


@pytest.fixture(autouse=True)
def find_symbol_cwd(request):
    """Set an appropriate cwd for each test class in test_find_symbol.py.

    find_symbol now enforces path confinement (#856), so each test needs a cwd
    that contains all paths it passes to find_symbol.

    - TestFindSymbolPathConfinement: cwd = <repo root>, so that relative
      happy-path lookups (path='.', path='tools/find_symbol.py') resolve inside
      cwd, while absolute outside paths (/etc, /tmp) are correctly rejected.

    - Classes that search real repo files (_REPO_ROOT / _AGENT_PY): no cwd change —
      the default pytest cwd (the repo root) already contains those paths.

    - All other classes (which use tempfile.mkdtemp() -> /tmp/...): cwd = /tmp so
      that absolute temp-dir paths are inside cwd and the confinement check passes.

    Only applies to test_find_symbol.py.
    """
    if "test_find_symbol" not in request.fspath.basename:
        yield
        return

    cls = request.node.cls
    cls_name = cls.__name__ if cls is not None else None

    if cls_name == "TestFindSymbolPathConfinement":
        orig = os.getcwd()
        os.chdir(_AGENT_REPO)
        try:
            yield
        finally:
            os.chdir(orig)
    elif cls_name in _FIND_SYMBOL_REPO_PATH_CLASSES or cls_name is None:
        # cwd = main repo root, so the test's absolute _REPO_ROOT / _AGENT_PY
        # paths satisfy find_symbol's path-confinement check (#856). Without
        # this chdir, pytest invoked from a linked worktree (CICD's typical
        # invocation) has cwd that is a *sibling* of _REPO_ROOT, not an
        # ancestor — every AC2/AC3/AC4 lookup is rejected before _is_excluded
        # (#1013) is reached.
        orig = os.getcwd()
        os.chdir(_REPO_ROOT)
        try:
            yield
        finally:
            os.chdir(orig)
    else:
        # tempdir-using tests: set cwd=/tmp so /tmp/... paths are inside cwd.
        orig = os.getcwd()
        os.chdir("/tmp")
        try:
            yield
        finally:
            os.chdir(orig)


# test_search_files classes that need the default (repo-root) cwd rather than /tmp.
# Currently empty: TestSearchFilesPathIsFile manages its own cwd in the one method
# that uses a real repo path (test_issue_567_reproduction); all other methods use
# tempfile.TemporaryDirectory() which lives under /tmp.
_SEARCH_FILES_REPO_PATH_CLASSES: set[str] = set()


@pytest.fixture(autouse=True)
def search_files_cwd(request):
    """Set an appropriate cwd for each test class in test_search_files.py.

    search_files now enforces path confinement (#863), so each test needs a cwd
    that contains all paths it passes to search_files.

    - TestSearchFilesPathConfinement: cwd = <repo root>, so that relative
      happy-path lookups (path='.', path='tools/') resolve inside cwd, while
      absolute outside paths (/etc, /home, ../other) are correctly rejected.

    - Classes in _SEARCH_FILES_REPO_PATH_CLASSES: no cwd change — the default
      pytest cwd already contains their paths.

    - All other classes (which use tempfile.TemporaryDirectory() -> /tmp/...):
      cwd = /tmp so that absolute temp-dir paths are inside cwd and the
      confinement check passes.

    Only applies to test_search_files.py.
    """
    if "test_search_files" not in request.fspath.basename:
        yield
        return

    cls = request.node.cls
    cls_name = cls.__name__ if cls is not None else None

    if cls_name == "TestSearchFilesPathConfinement":
        orig = os.getcwd()
        os.chdir(_AGENT_REPO)
        try:
            yield
        finally:
            os.chdir(orig)
    elif cls_name in _SEARCH_FILES_REPO_PATH_CLASSES or cls_name is None:
        # No cwd change — default cwd contains the repo paths used in these tests.
        yield
    else:
        # tempdir-using tests: set cwd=/tmp so /tmp/... paths are inside cwd.
        orig = os.getcwd()
        os.chdir("/tmp")
        try:
            yield
        finally:
            os.chdir(orig)


# Bedrock test files that need the safe-quota stub.  Tests within these files
# that specifically test quota behaviour set _cached_usage_pct directly on the
# BedrockBackend instance after construction.
_BEDROCK_TEST_FILES = {
    "test_bedrock_backend",
    "test_bedrock_backend_tool_loop",
    "test_bedrock_cost_cap",
    "test_bedrock_quota_check",
    "test_bedrock_spend_logging",
    "test_bedrock_dev_mode_roundtrip",
    "test_bedrock_security",
}

_SAFE_TOKEN_USAGE = {"total_tokens": 100_000, "token_limit": 1_000_000}


@pytest.fixture(autouse=True)
def mock_bedrock_token_usage(request):
    """Patch BedrockChatAPI.get_token_usage to return safe (10%) quota data.

    BedrockBackend.__init__ calls _log_token_usage() which hits the real gateway.
    When the account quota is over 100% the new proactive check (#864) raises
    BedrockBudgetExceeded before the test's own mock can run.  This fixture
    keeps the real quota state out of tests that don't exercise quota behaviour.

    Only applies to the test files listed in _BEDROCK_TEST_FILES.
    Tests that need a >100% scenario should set b._cached_usage_pct directly.
    """
    stem = request.fspath.basename.replace(".py", "")
    if stem not in _BEDROCK_TEST_FILES:
        yield
        return

    # Exclude tests that directly exercise _log_token_usage or get_token_usage
    # — they use their own mocks and need the real implementation accessible.
    test_name = request.node.name
    _USAGE_TEST_PREFIXES = (
        "test_token_usage_",     # _log_token_usage behaviour tests
        "test_get_token_usage_", # BedrockChatAPI.get_token_usage unit tests
    )
    if any(test_name.startswith(p) for p in _USAGE_TEST_PREFIXES):
        yield
        return

    # Patch BedrockBackend._log_token_usage as a no-op.  This prevents the
    # startup probe in __init__ from hitting the real gateway (which is
    # currently >100%) and leaving _cached_usage_pct ≥ 100, which would cause
    # the new proactive quota check to raise BedrockBudgetExceeded in every
    # test that calls complete() or stream_chat().
    # _cached_usage_pct stays at 0.0 (the default), so the proactive check
    # is satisfied and the test's own send_and_wait mock runs normally.
    with patch("llm_backend.BedrockBackend._log_token_usage"):
        yield


@pytest.fixture
def agent_loop_mocks(monkeypatch):
    """WS8.5 — the CANONICAL 4-patch pattern for run_agent_single tests.

    Beewatcher runs 109/110: tests hang unless ALL FOUR of _llm_request,
    _NUDGE_ENABLED, _emit, and the MAP_FN tool dispatch are patched.  Runs
    104/106 burned 20-50 turns each re-deriving the mock shapes.  Use this
    fixture instead of hand-rolling the patches.

    Usage:
        def test_something(agent_loop_mocks):
            agent_loop_mocks.script([
                {"choices": [{"delta": {"content": "done"}}]},
            ])
            agent_loop_mocks.stub_tool("exec_command", "exit=0")
            result = agent.run_agent_single(...)

    Notes on shapes (see agent._llm_request TESTING NOTES):
      - the request body is kwargs['json']; messages at kwargs['json']['messages']
      - _llm_request may return a plain iterable of OpenAI-shape delta dicts
        (what .script() uses) — no need to fake iter_lines()/SSE framing.
    """
    import agent as _agent
    from tools import MAP_FN as _map_fn

    class _LoopMocks:
        def __init__(self):
            self._responses = []

        def script(self, *turns):
            """Queue one iterable of delta dicts per LLM turn."""
            self._responses = [list(t) for t in turns]

        def _fake_llm_request(self, log, **kwargs):
            if self._responses:
                return iter(self._responses.pop(0))
            # Default: a bare text turn so completion detection can end the run.
            return iter([{"choices": [{"delta": {"content": "cycle complete"}}]}])

        def stub_tool(self, name, result="ok"):
            monkeypatch.setitem(_map_fn, name, lambda **kw: result)

    mocks = _LoopMocks()
    monkeypatch.setattr(_agent, "_llm_request", mocks._fake_llm_request)
    monkeypatch.setattr(_agent, "_NUDGE_ENABLED", False)
    monkeypatch.setattr(_agent, "_emit", lambda *a, **kw: None)
    # cache-miss attribution state lives for the process; each test starts fresh
    monkeypatch.setattr(_agent, "_CACHE_REQ", {"n": 0, "prev_sig": None, "last_at": 0.0})
    return mocks


@pytest.fixture(autouse=True)
def _reset_tool_registry_session():
    """Lazy tools: what one test loaded (tools.LOADED, PENDING_LOADS, RESUME_LOADED) must
    not be in the next test's session list."""
    import tools as _registry
    import skills as _skills
    import agent as _agent
    _registry.reset_session()
    _skills.reset_session()
    _agent._LEAD["refs"] = []      # the lead files of one test's session are not the next's
    yield
    _registry.reset_session()
    _skills.reset_session()
    _skills.SKILLS.clear()         # skills one test discovered are not the next's
    _agent._LEAD["refs"] = []


@pytest.fixture(autouse=True)
def _restore_agent_logger():
    """A session started in a test attaches the agent's console and file handlers to the
    process-wide "agent" logger, and its callbacks (often a mock, so "verbose") to agent._cb.
    Left behind, together they print INFO lines to the stdout of every later test:
    test_cli_list_json read one ahead of its JSON, only when both files ran before it."""
    import logging
    import agent as _agent
    logger = logging.getLogger("agent")
    handlers, level = list(logger.handlers), logger.level
    cb = _agent._cb
    yield
    for h in [h for h in logger.handlers if h not in handlers]:
        h.close()
    logger.handlers[:] = handlers
    logger.setLevel(level)
    _agent._cb = cb


@pytest.fixture(autouse=True)
def _clear_agent_exported_env():
    """agent.py exports its command-line backend choices into os.environ for in-process
    tools and subagents (AGENT_BACKEND_OVERRIDES, AGENT_SUBAGENT_ARGS). Tests that drive
    those paths would otherwise leak them into every later test."""
    yield
    for name in ("AGENT_BACKEND_OVERRIDES", "AGENT_SUBAGENT_ARGS"):
        os.environ.pop(name, None)


@pytest.fixture(autouse=True)
def _fresh_reply_facts(monkeypatch):
    """What one test's session learned about the server's context is not the next one's."""
    import agent as _agent
    monkeypatch.setattr(_agent, "_REPLY", {"url": None, "n_ctx": 0, "raised": 0})


@pytest.fixture(autouse=True)
def _search_results_unlimited(request, monkeypatch):
    """The search tool's own tests see its plain output, also when an earlier test loaded
    agent.py, which tells the tool how much fits (tests/test_search_files_fit.py)."""
    name = request.node.path.name
    if name.startswith("test_search_files") and name != "test_search_files_fit.py":
        import tools
        monkeypatch.delitem(tools.RUNTIME, "result_max_chars", raising=False)
    yield
