"""preferences.turn_hooks: shell commands around each turn, for status indicators.

Iris's avatar status dots used to ride on Claude Code's UserPromptSubmit and Stop hooks.
Under agent.py the same job is done by turn_hooks.start / turn_hooks.end.
"""
import os
import tempfile
import unittest
from unittest import mock

import agent


def _cfg(hooks):
    return mock.patch.dict(agent._config, {"preferences": {"turn_hooks": hooks}})


class TestTurnHooks(unittest.TestCase):
    def _run(self, hooks, impl):
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(agent, "_CYCLE_STATUS_PATH", os.path.join(d, "s.json")), \
             mock.patch.object(agent, "_run_agent_single_impl", side_effect=impl), _cfg(hooks):
            return d, agent.run_agent_single([], {}, None, mock.Mock())

    def test_start_runs_before_the_turn_and_end_after(self):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "log")
            hooks = {"start": f"echo start >> {log}", "end": f"echo end >> {log}"}
            def impl(*a, **k):
                with open(log, "a") as f:
                    f.write("turn\n")
                return "done"
            self._run(hooks, impl)
            self.assertEqual(open(log).read().split(), ["start", "turn", "end"])

    def test_end_runs_when_the_turn_raises(self):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "log")
            def boom(*a, **k):
                raise RuntimeError("boom")
            with self.assertRaises(RuntimeError):
                self._run({"end": f"echo end >> {log}"}, boom)
            self.assertEqual(open(log).read().split(), ["end"])

    def test_no_config_changes_nothing(self):
        with mock.patch.object(agent.subprocess, "run") as run:
            self._run(None, lambda *a, **k: "done")
            self._run({}, lambda *a, **k: "done")
        run.assert_not_called()

    def test_a_list_and_a_single_string_both_work(self):
        calls = []
        with mock.patch.object(agent.subprocess, "run", side_effect=lambda c, **k: calls.append(c)):
            self._run({"start": ["a", "b"], "end": "c"}, lambda *a, **k: "done")
        self.assertEqual(calls, ["a", "b", "c"])

    def test_broken_hooks_never_stop_the_turn(self):
        with mock.patch.object(agent.subprocess, "run", side_effect=OSError("no shell")):
            _, result = self._run({"start": "x", "end": "y"}, lambda *a, **k: "done")
        self.assertEqual(result, "done")
        _, result = self._run({"start": 7, "end": {"bad": 1}}, lambda *a, **k: "done")
        self.assertEqual(result, "done")

    def test_a_hung_hook_is_cut_off(self):
        import time
        started = time.time()
        with _cfg({"start": "sleep 30"}):
            agent._run_turn_hooks("start")
        self.assertLess(time.time() - started, 8)



# ── Phases and their environment (summary_start/summary_end, tool_start/tool_end) ──

def _drain_phase_queue(timeout=10):
    """Wait until the phase hook worker has emptied its queue and finished the last item."""
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = agent._PHASE_HOOKS
        with st["cond"]:
            empty = not st["queue"]
        if empty:
            # the worker may still be inside the last command: queue a marker and wait for it
            done = os.path.join(tempfile.gettempdir(), "turn-hooks-drain-%d-%f" % (os.getpid(), time.time()))
            with _cfg({"summary_end": f"touch {done}"}):
                agent._run_phase_hooks("summary_end")
            while time.time() < deadline and not os.path.exists(done):
                time.sleep(0.02)
            if os.path.exists(done):
                os.unlink(done)
            return
        time.sleep(0.02)


class TestHookEnvironment(unittest.TestCase):
    def _run(self, hooks, impl=lambda *a, **k: "done"):
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(agent, "_CYCLE_STATUS_PATH", os.path.join(d, "s.json")), \
             mock.patch.object(agent, "_run_agent_single_impl", side_effect=impl), _cfg(hooks):
            return agent.run_agent_single([], {}, None, mock.Mock())

    def test_start_and_end_get_the_phase_and_one_turn_id(self):
        envs = []
        with mock.patch.object(agent.subprocess, "run",
                               side_effect=lambda c, **k: envs.append((c, k["env"]))):
            self._run({"start": "s", "end": "e"})
            self._run({"start": "s", "end": "e"})
        self.assertEqual([c for c, _ in envs], ["s", "e", "s", "e"])
        self.assertEqual([e["AGENT_HOOK_PHASE"] for _, e in envs], ["start", "end", "start", "end"])
        ids = [e["AGENT_TURN_ID"] for _, e in envs]
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(ids[2], ids[3])
        self.assertNotEqual(ids[0], ids[2])
        self.assertTrue(ids[0].startswith("%d-" % os.getpid()))
        self.assertIn("PATH", envs[0][1], "the hook keeps the process environment")
        self.assertEqual(agent._CURRENT_TURN_ID, "", "cleared after the turn")

    def test_the_turn_id_is_current_inside_the_turn(self):
        seen = {}
        def impl(*a, **k):
            seen["id"] = agent._current_turn_id()
            return "done"
        with mock.patch.object(agent.subprocess, "run",
                               side_effect=lambda c, **k: seen.setdefault("start", k["env"]["AGENT_TURN_ID"])):
            self._run({"start": "s"}, impl)
        self.assertEqual(seen["id"], seen["start"])

    def test_only_generic_facts_reach_the_environment(self):
        env = agent._turn_hook_env("summary_end", turn="7-1", kind="sync", blocking=True, messages=12,
                                   elapsed_s=1.234, ok=False, text="secret words", path="/etc/x")
        self.assertEqual(env["AGENT_HOOK_PHASE"], "summary_end")
        self.assertEqual(env["AGENT_TURN_ID"], "7-1")
        self.assertEqual(env["AGENT_HOOK_KIND"], "sync")
        self.assertEqual(env["AGENT_HOOK_BLOCKING"], "1")
        self.assertEqual(env["AGENT_HOOK_MESSAGES"], "12")
        self.assertEqual(env["AGENT_HOOK_ELAPSED_S"], "1.23")
        self.assertEqual(env["AGENT_HOOK_OK"], "0")
        hook_keys = {k for k in env if k.startswith("AGENT_HOOK_")} - {
            k for k in os.environ if k.startswith("AGENT_HOOK_")}
        self.assertEqual(hook_keys, {"AGENT_HOOK_PHASE", "AGENT_HOOK_KIND", "AGENT_HOOK_BLOCKING",
                                     "AGENT_HOOK_MESSAGES", "AGENT_HOOK_ELAPSED_S", "AGENT_HOOK_OK"})
        self.assertNotIn("secret words", " ".join(env.values()))

    def test_a_tool_name_is_only_a_name(self):
        env = agent._turn_hook_env("tool_start", tool="exec_command; rm -rf / $(x)")
        self.assertEqual(env["AGENT_HOOK_TOOL"], "exec_commandrm-rfx")


class TestPhaseHooks(unittest.TestCase):
    def tearDown(self):
        _drain_phase_queue()

    def test_a_phase_not_configured_runs_nothing(self):
        with mock.patch.object(agent.subprocess, "run") as run, _cfg({"start": "x"}):
            agent._run_phase_hooks("summary_start", kind="sync", blocking=True, messages=3)
            agent._run_phase_hooks("tool_start", tool="file")
        with mock.patch.object(agent.subprocess, "run") as run2, _cfg(None):
            agent._run_phase_hooks("summary_start")
        run.assert_not_called()
        run2.assert_not_called()

    def test_summary_start_returns_at_once_while_its_command_sleeps(self):
        import time
        started = time.time()
        with _cfg({"summary_start": "sleep 2"}):
            agent._run_phase_hooks("summary_start", kind="sync", blocking=True, messages=1)
        self.assertLess(time.time() - started, 0.5)

    def test_phases_keep_their_order_and_their_environment(self):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "log")
            cmd = f'sleep 0.05; echo "$AGENT_HOOK_PHASE $AGENT_HOOK_KIND $AGENT_HOOK_TOOL" >> {log}'
            with _cfg({"summary_start": cmd, "summary_end": cmd, "tool_start": cmd, "tool_end": cmd}):
                agent._run_phase_hooks("summary_start", kind="threshold", blocking=False, messages=4)
                agent._run_phase_hooks("tool_start", tool="file")
                agent._run_phase_hooks("tool_end", tool="file")
                agent._run_phase_hooks("summary_end", kind="threshold", blocking=False, ok=True, elapsed_s=1)
            _drain_phase_queue()
            lines = [l.split() for l in open(log).read().splitlines()]
        self.assertEqual(lines, [["summary_start", "threshold"], ["tool_start", "file"],
                                 ["tool_end", "file"], ["summary_end", "threshold"]])

    def test_a_hung_phase_command_is_cut_at_5s_and_the_next_still_runs(self):
        import time
        with tempfile.TemporaryDirectory() as d:
            mark = os.path.join(d, "ran")
            started = time.time()
            with _cfg({"summary_start": "sleep 30", "summary_end": f"touch {mark}"}):
                agent._run_phase_hooks("summary_start")
                agent._run_phase_hooks("summary_end")
            while time.time() - started < 12 and not os.path.exists(mark):
                time.sleep(0.05)
            self.assertTrue(os.path.exists(mark))
            self.assertLess(time.time() - started, 9)

    def test_a_flood_drops_the_oldest_and_never_raises(self):
        import threading
        gate = threading.Event()
        ran = []
        def fake_run(c, **k):
            if c == "block":
                gate.wait(5)
            else:
                ran.append(k["env"]["AGENT_HOOK_MESSAGES"])
        with mock.patch.object(agent.subprocess, "run", side_effect=fake_run):
            with _cfg({"summary_start": "block"}):
                agent._run_phase_hooks("summary_start")
            import time
            time.sleep(0.2)   # the worker is now inside "block"
            with _cfg({"summary_end": "count"}):
                for i in range(100):
                    agent._run_phase_hooks("summary_end", messages=i)
                with agent._PHASE_HOOKS["cond"]:
                    self.assertLessEqual(len(agent._PHASE_HOOKS["queue"]), agent._PHASE_HOOK_QUEUE_MAX)
            gate.set()
            deadline = time.time() + 5
            while time.time() < deadline and len(ran) < agent._PHASE_HOOK_QUEUE_MAX:
                time.sleep(0.02)
        self.assertEqual(ran, [str(i) for i in range(100 - agent._PHASE_HOOK_QUEUE_MAX, 100)])

    def test_a_non_string_config_value_is_ignored(self):
        with mock.patch.object(agent.subprocess, "run") as run:
            for bad in (7, {"x": 1}, [None, 3], "", ["  "]):
                with _cfg({"summary_start": bad, "tool_start": bad}):
                    agent._run_phase_hooks("summary_start")
                    agent._run_phase_hooks("tool_start", tool="file")
            with _cfg("not a dict"):
                agent._run_phase_hooks("summary_start")
                agent._run_turn_hooks("start")
        run.assert_not_called()

    def test_start_and_end_through_the_phase_entry_stay_synchronous(self):
        calls = []
        with mock.patch.object(agent.subprocess, "run", side_effect=lambda c, **k: calls.append(c)), \
             _cfg({"start": "s"}):
            agent._run_phase_hooks("start")
            self.assertEqual(calls, ["s"])


class TestToolPhases(unittest.TestCase):
    def test_dispatch_call_pairs_tool_start_and_end_with_the_name(self):
        phases = []
        class _R(agent._Run):
            def __init__(self):
                pass
            def _parse_call(self, tc):
                self.func_name = tc
                return tc != "unparsed"
            def _dispatch_parsed_call(self):
                if self.func_name == "boom":
                    raise RuntimeError("boom")
                return "r"
        with mock.patch.object(agent, "_run_phase_hooks",
                               side_effect=lambda p, **k: phases.append((p, k.get("tool")))):
            self.assertEqual(_R()._dispatch_call("file"), "r")
            self.assertIsNone(_R()._dispatch_call("unparsed"))
            with self.assertRaises(RuntimeError):
                _R()._dispatch_call("boom")
        self.assertEqual(phases, [("tool_start", "file"), ("tool_end", "file"),
                                  ("tool_start", "boom"), ("tool_end", "boom")])


if __name__ == "__main__":
    unittest.main()
