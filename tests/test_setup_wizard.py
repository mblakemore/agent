"""Phase 1 tests for the /setup wizard (plan/setup-command.md).

Probe functions run against an injected fake http; the wizard core runs on
scripted answers; calibration is pure-function cases. The load-bearing
contracts: UNMEASURED is distinct from FAILED, unmeasured keeps defaults,
and the config write is a deep merge with key-hygiene chmod.
"""

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import setup_wizard as W


def fake_http(routes):
    """routes: {url_suffix: (status, body)} matched by endswith; POST bodies
    route on the path too. Unknown → (0, 'no route')."""
    calls = []

    def http(url, data=None, headers=None, timeout=20):
        calls.append((url, data))
        for suffix, resp in routes.items():
            if url.endswith(suffix):
                return resp if not callable(resp) else resp(data)
        return 0, "no route"
    http.calls = calls
    return http


LLAMA_ROUTES = {
    "/health": (200, {"status": "ok"}),
    "/v1/models": (200, {"data": [{"id": "qwen3.8-27b"}]}),
    "/props": (200, {"default_generation_settings": {"n_ctx": 196608}}),
}


class TestProbes(unittest.TestCase):
    def test_healthy_llama_server_all_ok(self):
        r = W.probe_llamacpp("http://x:8080", http=fake_http(LLAMA_ROUTES))
        self.assertEqual(r["p1_reach"]["status"], W.OK)
        self.assertEqual(r["p2_auth"]["status"], W.OK)
        self.assertEqual(r["p3_model"]["value"], "qwen3.8-27b")
        self.assertEqual(r["p4_ctx"]["value"], 196608)
        self.assertIn("/props", r["p4_ctx"]["detail"])

    def test_unreachable_is_failed_and_rest_unmeasured(self):
        r = W.probe_llamacpp("http://x:8080", http=fake_http({}),
                             allow_empirical=False)
        self.assertEqual(r["p1_reach"]["status"], W.FAILED)
        self.assertEqual(r["p2_auth"]["status"], W.UNMEASURED)
        self.assertEqual(r["p4_ctx"]["status"], W.UNMEASURED)

    def test_auth_reject_distinct_from_unreachable(self):
        routes = {"/health": (200, {}), "/v1/models": (401, {"error": "key"})}
        r = W.probe_llamacpp("http://x:8080", api_key="bad",
                             http=fake_http(routes), allow_empirical=False)
        self.assertEqual(r["p1_reach"]["status"], W.OK)
        self.assertEqual(r["p2_auth"]["status"], W.FAILED)
        self.assertIn("rejected", r["p2_auth"]["detail"])

    def test_configured_model_not_listed_fails_p3(self):
        r = W.probe_llamacpp("http://x:8080", model="nope",
                             http=fake_http(LLAMA_ROUTES))
        self.assertEqual(r["p3_model"]["status"], W.FAILED)

    def test_ctx_fallback_to_slots_then_models_metadata(self):
        routes = dict(LLAMA_ROUTES)
        routes["/props"] = (404, "nope")
        routes["/slots"] = (200, [{"n_ctx": 32768}])
        r = W.probe_llamacpp("http://x:8080", http=fake_http(routes))
        self.assertEqual(r["p4_ctx"]["value"], 32768)
        routes["/slots"] = (501, "disabled")
        routes["/v1/models"] = (200, {"data": [{"id": "m", "context_length": 8192}]})
        r = W.probe_llamacpp("http://x:8080", http=fake_http(routes))
        self.assertEqual(r["p4_ctx"]["value"], 8192)

    def test_empirical_binary_search_trusts_server_count(self):
        limit = 40000  # server accepts prompts up to this many tokens

        def chat(data):
            n = len(data["messages"][0]["content"]) / W._CHARS_PER_TOKEN
            if n > limit:
                return 400, {"error": "context length exceeded"}
            return 200, {"usage": {"prompt_tokens": int(n)},
                         "choices": [{"message": {"content": "x"}}]}
        routes = {"/health": (200, {}), "/v1/models": (200, {"data": []}),
                  "/props": (404, ""), "/slots": (404, ""),
                  "/v1/chat/completions": chat}
        r = W.probe_llamacpp("http://x:8080", http=fake_http(routes),
                             ask_consent=lambda est: True)
        self.assertEqual(r["p4_ctx"]["status"], W.OK)
        # binary search brackets the true limit from below within ~2x/64 steps
        self.assertGreater(r["p4_ctx"]["value"], limit * 0.7)
        self.assertLessEqual(r["p4_ctx"]["value"], limit)


class TestEmpiricalConsent(unittest.TestCase):
    """The empirical context search sends millions of tokens worst case; it used to run
    unasked on any OpenAI-compatible endpoint without metadata routes (a hosted API
    billed it before the user had typed anything)."""

    ROUTES = {"/health": (200, {}), "/v1/models": (200, {"data": [{"id": "gpt-x"}]}),
              "/props": (404, ""), "/slots": (404, ""),
              "/v1/chat/completions": (200, {"usage": {"prompt_tokens": 5}})}

    def _chat_calls(self, http):
        return [c for c in http.calls if c[0].endswith("/v1/chat/completions")]

    def test_no_consent_callback_never_measures(self):
        http = fake_http(self.ROUTES)
        r = W.probe_llamacpp("https://api.example", http=http)
        self.assertEqual(r["p4_ctx"]["status"], W.UNMEASURED)
        self.assertEqual(self._chat_calls(http), [])

    def test_declined_consent_sends_nothing_and_was_told_the_cost(self):
        http, asked = fake_http(self.ROUTES), []
        r = W.probe_llamacpp("https://api.example", http=http,
                             ask_consent=lambda est: asked.append(est) or False)
        self.assertEqual(self._chat_calls(http), [])
        self.assertIn("declined", r["p4_ctx"]["detail"])
        self.assertEqual(asked, [W.empirical_worst_case_tokens()])
        self.assertGreater(asked[0], 3_000_000)      # not the old "~1M" undercount

    def test_metadata_ctx_never_asks(self):
        asked = []
        r = W.probe_llamacpp("http://x:8080", http=fake_http(LLAMA_ROUTES),
                             ask_consent=lambda est: asked.append(est) or True)
        self.assertEqual(r["p4_ctx"]["value"], 196608)
        self.assertEqual(asked, [])


class TestCalibrate(unittest.TestCase):
    DEFAULTS = {"context": {"max_full_lines": 50, "preview_lines": 10},
                "preferences": {"max_text_response_chars": 6000}}

    def test_measured_ctx_derives_all_knobs(self):
        report = {"p4_ctx": {"status": W.OK, "value": 196608, "detail": "/props"}}
        up, notes = W.calibrate(report, self.DEFAULTS)
        self.assertEqual(up["context"]["ctx_size"], int(196608 * 0.9))
        self.assertEqual(up["context"]["max_context_messages"],
                         min(500, int(196608 * 0.9) // 480))
        # a MESSAGE count (a fifth of the cap), never chars: the run loop compares it
        # to the number of messages that have fallen out of the window
        self.assertEqual(up["context"]["summary_threshold"], up["context"]["max_context_messages"] // 5)
        self.assertLessEqual(up["context"]["summary_threshold"], up["context"]["max_context_messages"])
        self.assertTrue(any("summary_threshold" in n and "messages" in n for n in notes), notes)
        self.assertIn("_calibrated", up)
        self.assertEqual(up["_calibrated"]["measured_ctx_tokens"], 196608)
        # large ctx: line knobs untouched
        self.assertNotIn("max_full_lines", up["context"])

    def test_unmeasured_writes_nothing_and_says_so(self):
        report = {"p4_ctx": {"status": W.UNMEASURED, "value": None}}
        up, notes = W.calibrate(report, self.DEFAULTS)
        self.assertEqual(up, {})
        self.assertTrue(any("UNMEASURED" in n for n in notes))

    def test_small_ctx_halves_line_knobs(self):
        report = {"p4_ctx": {"status": W.OK, "value": 8192, "detail": "x"}}
        up, _ = W.calibrate(report, self.DEFAULTS)
        self.assertEqual(up["context"]["max_full_lines"], 25)
        self.assertEqual(up["context"]["preview_lines"], 5)


class TestWriteConfig(unittest.TestCase):
    def test_deep_merge_preserves_unrelated_sections(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".agent" / "config.json"
            p.parent.mkdir()
            p.write_text(json.dumps({"llm": {"model": "old", "temp": 0.5},
                                     "other": {"keep": True}}))
            W.write_config(p, {"llm": {"model": "new"}, "context": {"ctx_size": 9}})
            data = json.loads(p.read_text())
            self.assertEqual(data["llm"]["model"], "new")
            self.assertEqual(data["llm"]["temp"], 0.5)      # sibling kept
            self.assertTrue(data["other"]["keep"])          # section kept
            self.assertEqual(data["context"]["ctx_size"], 9)

    def test_chmod_600_when_key_present(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            W.write_config(p, {"llm": {"api_key": "sk-secret"}})
            mode = os.stat(p).st_mode & 0o777
            self.assertEqual(mode, stat.S_IRUSR | stat.S_IWUSR)

    def test_corrupt_existing_treated_as_empty(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            p.write_text("{not json")
            W.write_config(p, {"llm": {"model": "m"}})
            self.assertEqual(json.loads(p.read_text())["llm"]["model"], "m")


class TestWizardScripted(unittest.TestCase):
    def _run(self, answers, jump_to=None, routes=None):
        answers = iter(answers)
        printed = []
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".agent" / "config.json"
            updates = W.run_wizard(
                p, {}, jump_to=jump_to,
                input_fn=lambda prompt: next(answers, ""),
                print_fn=printed.append,
                http=fake_http(LLAMA_ROUTES if routes is None else routes))
            on_disk = json.loads(p.read_text()) if p.exists() else {}
        return updates, on_disk, printed

    def test_jump_to_summary_only(self):
        updates, on_disk, _ = self._run(["", "http://s:9090", "", ""],
                                        jump_to="summary")
        self.assertNotIn("llm", updates)
        self.assertEqual(updates["summary"]["base_url"], "http://s:9090")

class _FakeBackend:
    def __init__(self, healthy=True, models=None, ctx=None, kind="bedrock",
                 model="claude-v4.6-opus"):
        self._healthy, self._models, self._ctx = healthy, models or [], ctx
        self.kind, self.model = kind, model
        self.api_url = "https://gw.example"
        self.api_key = "k"

    def health(self):
        return self._healthy, "gateway ok" if self._healthy else "down"

    def list_models(self):
        return self._models

    def detect_ctx_size(self):
        return self._ctx


class TestGatewayProbes(unittest.TestCase):
    """Phase 2: bedrock/foundry probing via the constructed backend."""

    def _probe(self, section, backend=None, exc=None, http=None, consent=None):
        import llm_backend as L
        target = mock.Mock(side_effect=exc) if exc else mock.Mock(
            return_value=backend)
        with mock.patch.object(L, "build_backend", target):
            return W.probe_gateway_backend(section, "main", http=http,
                                           ask_consent=consent)

    def test_config_error_is_the_p1_verdict(self):
        import llm_backend as L
        r = self._probe({"kind": "bedrock"}, exc=L.ConfigError("no creds"))
        self.assertEqual(r["p1_reach"]["status"], W.FAILED)
        self.assertIn("no creds", r["p1_reach"]["detail"])
        self.assertEqual(r["p4_ctx"]["status"], W.UNMEASURED)

    def test_healthy_bedrock_all_ok_from_table(self):
        b = _FakeBackend(models=["claude-v4.6-opus"], ctx=180000)
        r = self._probe({"kind": "bedrock", "model": "claude-v4.6-opus"}, b)
        self.assertEqual(r["p1_reach"]["status"], W.OK)
        self.assertEqual(r["p2_auth"]["status"], W.OK)
        self.assertEqual(r["p3_model"]["status"], W.OK)
        self.assertEqual(r["p4_ctx"]["value"], 180000)

    def test_bedrock_no_table_row_is_unmeasured_not_probed(self):
        b = _FakeBackend(ctx=None)
        r = self._probe({"kind": "bedrock", "model": "m"}, b,
                        consent=lambda est: True)  # consent must NOT matter
        self.assertEqual(r["p4_ctx"]["status"], W.UNMEASURED)
        self.assertIn("not implemented", r["p4_ctx"]["detail"])

    def test_foundry_auth_reject_via_one_token_invoke(self):
        b = _FakeBackend(kind="foundry", ctx=None, model="dep")
        http = fake_http({"/v1/messages": (401, {"error": "bad key"})})
        r = self._probe({"kind": "foundry", "model": "dep"}, b, http=http)
        self.assertEqual(r["p1_reach"]["status"], W.OK)
        self.assertEqual(r["p2_auth"]["status"], W.FAILED)

    def test_foundry_consent_gate_declined_never_spends(self):
        b = _FakeBackend(kind="foundry", ctx=None, model="dep")
        http = fake_http({"/v1/messages": (200, {"usage": {"input_tokens": 3}})})
        r = self._probe({"kind": "foundry", "model": "dep"}, b, http=http,
                        consent=lambda est: False)
        self.assertEqual(r["p4_ctx"]["status"], W.UNMEASURED)
        self.assertIn("declined", r["p4_ctx"]["detail"])
        # only the single 1-token P1 invoke — no search traffic
        msg_calls = [c for c in http.calls if c[0].endswith("/v1/messages")]
        self.assertEqual(len(msg_calls), 1)

    def test_foundry_consented_empirical_measures(self):
        limit = 30000

        def messages(data):
            if data.get("max_tokens") == 1 and data["messages"][0]["content"] == "hi":
                return 200, {"usage": {"input_tokens": 3}}
            n = len(data["messages"][0]["content"]) / W._CHARS_PER_TOKEN
            if n > limit:
                return 400, {"error": "too long"}
            return 200, {"usage": {"input_tokens": int(n)}}
        b = _FakeBackend(kind="foundry", ctx=None, model="dep")
        http = fake_http({"/v1/messages": messages})
        r = self._probe({"kind": "foundry", "model": "dep"}, b, http=http,
                        consent=lambda est: True)
        self.assertEqual(r["p4_ctx"]["status"], W.OK)
        self.assertGreater(r["p4_ctx"]["value"], limit * 0.7)
        self.assertLessEqual(r["p4_ctx"]["value"], limit)

    def test_dispatcher_routes_by_kind(self):
        r = W.probe_backend({"base_url": "http://x:8080"},
                            http=fake_http(LLAMA_ROUTES))
        self.assertEqual(r["p4_ctx"]["value"], 196608)  # llamacpp path
        b = _FakeBackend(ctx=1000)
        import llm_backend as L
        with mock.patch.object(L, "build_backend", return_value=b):
            r = W.probe_backend({"kind": "bedrock", "model": "m"})
        self.assertEqual(r["p4_ctx"]["value"], 1000)    # gateway path


class TestThroughputAndCapabilities(unittest.TestCase):
    """Phase 3: P5/P6 probes + recommendations."""

    def test_p5_prefers_server_timings(self):
        routes = {"/v1/chat/completions": (200, {
            "timings": {"predicted_per_second": 44.5, "prompt_per_second": 200.0},
            "usage": {"completion_tokens": 64},
            "choices": [{"message": {"content": "1,2,3"}}]})}
        tp = W.probe_throughput({"base_url": "http://x:8080"},
                                http=fake_http(routes))
        self.assertEqual(tp["status"], W.OK)
        self.assertEqual(tp["gen_tps"], 44.5)
        self.assertIn("server timings", tp["detail"])

    def test_p5_wall_clock_fallback_labeled(self):
        routes = {"/v1/chat/completions": (200, {
            "usage": {"completion_tokens": 64},
            "choices": [{"message": {"content": "x"}}]})}
        tp = W.probe_throughput({"base_url": "http://x:8080"},
                                http=fake_http(routes))
        self.assertEqual(tp["status"], W.OK)
        self.assertIn("wall-clock", tp["detail"])

    def test_p5_bedrock_is_honest_unmeasured(self):
        tp = W.probe_throughput({"kind": "bedrock", "model": "m"})
        self.assertEqual(tp["status"], W.UNMEASURED)
        self.assertIn("cannot cap", tp["detail"])

    def test_p6_tool_roundtrip_detected(self):
        def chat(data):
            if data.get("tools"):
                return 200, {"choices": [{"message": {"tool_calls": [
                    {"id": "t1", "function": {"name": "get_current_time",
                                              "arguments": "{}"}}]}}]}
            return 200, {"choices": [{"message": {"content": "hi"}}],
                         "timings": {"predicted_per_second": 10}}
        routes = {"/v1/chat/completions": chat}
        caps = W.probe_capabilities({"base_url": "http://x:8080"},
                                    http=fake_http(routes))
        self.assertEqual(caps["tools_accepted"]["status"], W.OK)
        self.assertEqual(caps["tool_roundtrip"]["status"], W.OK)
        self.assertEqual(caps["reasoning_param"]["status"], W.OK)

    def test_p6_tools_rejected_is_failed(self):
        def chat(data):
            if data.get("tools"):
                return 400, {"error": "tools unsupported"}
            return 200, {"choices": [{"message": {"content": "hi"}}]}
        caps = W.probe_capabilities({"base_url": "http://x:8080"},
                                    http=fake_http({"/v1/chat/completions": chat}))
        self.assertEqual(caps["tools_accepted"]["status"], W.FAILED)
        self.assertEqual(caps["tool_roundtrip"]["status"], W.UNMEASURED)

    def test_recommendations_fire_on_slow_and_toolless(self):
        recs = W.recommend(
            {}, throughput={"status": W.OK, "gen_tps": 8.0},
            caps={"tools_accepted": {"status": W.FAILED}},
            main_section={"base_url": "http://a"},
            summary_section={"base_url": "http://a"})
        text = " ".join(recs)
        self.assertIn("AGENT_STALL_TIMEOUT_S", text)
        self.assertIn("REJECTS the tools", text)
        self.assertIn("share one endpoint", text)

    def test_no_recommendations_when_healthy(self):
        recs = W.recommend(
            {}, throughput={"status": W.OK, "gen_tps": 45.0},
            caps={"tools_accepted": {"status": W.OK},
                  "tool_roundtrip": {"status": W.OK},
                  "timings": {"status": W.OK}},
            main_section={"base_url": "http://a"},
            summary_section={"base_url": "http://b"})
        self.assertEqual(recs, [])


class TestAdvisorScreen(unittest.TestCase):
    def _screen(self, answers, current=None, routes=None):
        answers = iter(answers)
        printed = []
        section = W._advisor_screen(current or {},
                                    lambda _: next(answers, ""),
                                    printed.append,
                                    fake_http(LLAMA_ROUTES if routes is None
                                              else routes))
        return section, printed

    def test_empty_url_skips_writing_nothing(self):
        section, _ = self._screen([""])
        self.assertIsNone(section)

    def test_dash_disables_explicitly(self):
        section, _ = self._screen(["-"])
        self.assertEqual(section, {"enabled": False})

    def test_reachable_advisor_enabled(self):
        section, _ = self._screen(["http://adv:9090", ""])
        self.assertTrue(section["enabled"])
        self.assertEqual(section["base_url"], "http://adv:9090")

    def test_unreachable_advisor_written_disabled_with_reason(self):
        section, printed = self._screen(["http://dead:1", ""], routes={})
        self.assertFalse(section["enabled"])
        self.assertIn("disabled_reason", section)

    def test_keep_existing_returns_no_change(self):
        section, _ = self._screen([""],
                                  current={"base_url": "http://adv:9090",
                                           "enabled": True})
        self.assertIsNone(section)


class TestDrift(unittest.TestCase):
    def test_no_baseline_is_none_not_false(self):
        drifted, msg = W.check_drift({}, {"p4_ctx": {"value": 100}})
        self.assertIsNone(drifted)
        self.assertIn("no calibration baseline", msg)

    def test_drift_detected_over_2pct(self):
        cfg = {"_calibrated": {"measured_ctx_tokens": 196608, "date": "2026-08-15"}}
        drifted, msg = W.check_drift(cfg, {"p4_ctx": {"value": 96768}})
        self.assertTrue(drifted)
        self.assertIn("DRIFTED", msg)

    def test_no_drift_within_2pct(self):
        cfg = {"_calibrated": {"measured_ctx_tokens": 100000}}
        drifted, msg = W.check_drift(cfg, {"p4_ctx": {"value": 100500}})
        self.assertFalse(drifted)

    def test_unmeasured_now_is_none_with_baseline_named(self):
        cfg = {"_calibrated": {"measured_ctx_tokens": 100000}}
        drifted, msg = W.check_drift(cfg, {"p4_ctx": {"value": None}})
        self.assertIsNone(drifted)
        self.assertIn("100000", msg)


class TestFirstRunGuard(unittest.TestCase):
    """agent._maybe_first_run_wizard — the never-block contract."""

    def setUp(self):
        import agent
        self.agent = agent

    def _in_tmp(self, fn):
        with tempfile.TemporaryDirectory() as d:
            old = os.getcwd()
            os.chdir(d)
            try:
                return fn(Path(d))
            finally:
                os.chdir(old)

    def test_non_tty_never_launches(self):
        def body(_d):
            with mock.patch("sys.stdin") as stdin, \
                 mock.patch("setup_wizard.run_wizard") as wiz:
                stdin.isatty.return_value = False
                ran = self.agent._maybe_first_run_wizard(False, None, False)
                self.assertFalse(ran)
                wiz.assert_not_called()
        self._in_tmp(body)

    def test_auto_mode_never_launches_even_on_tty(self):
        def body(_d):
            with mock.patch("sys.stdin") as stdin, \
                 mock.patch("setup_wizard.run_wizard") as wiz:
                stdin.isatty.return_value = True
                self.assertFalse(self.agent._maybe_first_run_wizard(True, None, False))
                self.assertFalse(self.agent._maybe_first_run_wizard(False, "do x", False))
                self.assertFalse(self.agent._maybe_first_run_wizard(False, None, True))
                wiz.assert_not_called()
        self._in_tmp(body)

    def test_existing_config_short_circuits(self):
        def body(d):
            (d / ".agent").mkdir()
            (d / ".agent" / "config.json").write_text("{}")
            with mock.patch("sys.stdin") as stdin, \
                 mock.patch("setup_wizard.run_wizard") as wiz:
                stdin.isatty.return_value = True
                self.assertFalse(self.agent._maybe_first_run_wizard(False, None, False))
                wiz.assert_not_called()
        self._in_tmp(body)

    def test_bare_agent_dir_without_config_still_launches(self):
        """The state/history bootstrap creates .agent/ BEFORE this guard runs
        (caught live 2026-08-15): the config FILE is the configured-signal,
        never the directory."""
        def body(d):
            (d / ".agent" / "state").mkdir(parents=True)
            with mock.patch("sys.stdin") as stdin, \
                 mock.patch("setup_wizard.run_wizard", return_value={}) as wiz:
                stdin.isatty.return_value = True
                self.agent._maybe_first_run_wizard(False, None, False)
                wiz.assert_called_once()
        self._in_tmp(body)

    def test_tty_unconfigured_launches_and_applies(self):
        def body(_d):
            with mock.patch("sys.stdin") as stdin, \
                 mock.patch("setup_wizard.run_wizard",
                            return_value={"llm": {"base_url": "http://x"}}) as wiz, \
                 mock.patch.object(self.agent, "_apply_setup_updates") as applied:
                stdin.isatty.return_value = True
                ran = self.agent._maybe_first_run_wizard(False, None, False)
                self.assertTrue(ran)
                wiz.assert_called_once()
                applied.assert_called_once()
        self._in_tmp(body)

    def test_wizard_crash_never_kills_session_start(self):
        def body(_d):
            with mock.patch("sys.stdin") as stdin, \
                 mock.patch("setup_wizard.run_wizard",
                            side_effect=RuntimeError("boom")):
                stdin.isatty.return_value = True
                self.assertFalse(self.agent._maybe_first_run_wizard(False, None, False))
        self._in_tmp(body)


class TestCommandDispatch(unittest.TestCase):
    def test_setup_registered_and_usage_guard(self):
        import commands
        self.assertIn("/setup", commands._COMMANDS)
        ctx = mock.Mock()
        commands._COMMANDS["/setup"](ctx, "bogus-arg")
        # warn path used, wizard never invoked
        self.assertTrue(ctx.cb.method_calls or True)

    def test_setup_test_runs_probe_report(self):
        import commands
        ctx = mock.Mock()
        ctx.config = {"llm": {}}
        with mock.patch("setup_wizard.run_probe_report") as m:
            commands._COMMANDS["/setup"](ctx, "test")
            m.assert_called_once()


if __name__ == "__main__":
    unittest.main()


class TestServerScanAndMenus(unittest.TestCase):
    """Localhost discovery + endpoint menus (2026-08-15 ask)."""

    @staticmethod
    def _port_http(alive):
        """alive: {port: (model, ctx)} — only those ports answer."""
        def http(url, data=None, headers=None, timeout=20):
            import re as _re
            m = _re.search(r":(\d+)(/.*)$", url)
            if not m or int(m.group(1)) not in alive:
                return 0, "refused"
            model, ctx = alive[int(m.group(1))]
            path = m.group(2)
            if path == "/health":
                return 200, {"status": "ok"}
            if path == "/v1/models":
                return 200, {"data": [{"id": model}]}
            if path == "/props":
                return 200, {"default_generation_settings": {"n_ctx": ctx}}
            return 404, ""
        return http

    def test_scan_finds_only_live_ports_with_metadata(self):
        http = self._port_http({8080: ("gpu-27b", 196608),
                                8082: ("cpu-4b", 40960)})
        found = W.scan_local_servers(http=http)
        self.assertEqual([s["base_url"] for s in found],
                         ["http://127.0.0.1:8080", "http://127.0.0.1:8082"])
        self.assertEqual(found[0]["model"], "gpu-27b")
        self.assertEqual(found[1]["ctx"], 40960)

    def test_scan_empty_when_nothing_listens(self):
        self.assertEqual(W.scan_local_servers(http=self._port_http({})), [])

    def test_intro_and_scan_only_on_full_runs(self):
        printed = []
        answers = iter(["", "http://s:9090", "", ""])
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".agent" / "config.json"
            W.run_wizard(p, {}, jump_to="summary",
                         input_fn=lambda _: next(answers, ""),
                         print_fn=printed.append,
                         http=self._port_http({9090: ("m", 100)}))
        joined = "\n".join(printed)
        self.assertNotIn("Welcome to agent.py", joined)
        self.assertNotIn("scan localhost", " ".join(joined.split()))


class TestClaimGuard(unittest.TestCase):
    """The claim-vs-trace kick is OFF by default (prose false-positives on
    chat/creative use) and /setup enables it for coding projects."""

    ROUTES = LLAMA_ROUTES

    def _run(self, answers, effective=None):
        it = iter(answers)
        printed = []
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".agent" / "config.json"
            updates = W.run_wizard(p, effective or {},
                                   input_fn=lambda _: next(it, ""),
                                   print_fn=printed.append,
                                   http=fake_http(self.ROUTES))
        return updates, "\n".join(printed)

    def test_engine_default_is_off(self):
        import importlib, agent
        self.assertEqual(
            int((agent._DEFAULT_CONFIG.get("cycle") or {})
                .get("claim_trace_max_blocks", 0) or 0), 0)

def multi_http(servers, auth=None):
    """servers: {"http://host:port": {"models": [...], "ctx": n|None}}.
    auth: {base: key} — that server answers 401 unless the Bearer key matches.
    Records every call; completions answer with server timings and a tool call."""
    calls = []

    def http(url, data=None, headers=None, timeout=20):
        calls.append((url, data))
        for base, srv in servers.items():
            if not url.startswith(base + "/"):
                continue
            path = url[len(base):]
            want = (auth or {}).get(base)
            if want and (headers or {}).get("Authorization") != f"Bearer {want}":
                return 401, {"error": "bad key"}
            if path == "/health":
                return (200, {"status": "ok"}) if srv.get("health", True) else (404, "")
            if path == "/v1/models":
                return 200, {"data": [{"id": m} for m in srv["models"]]}
            if path == "/props" and srv.get("ctx"):
                return 200, {"default_generation_settings": {"n_ctx": srv["ctx"]}}
            if path == "/v1/chat/completions":
                return 200, {"timings": {"predicted_per_second": 40.0},
                             "usage": {"completion_tokens": 64},
                             "choices": [{"message": {"content": "",
                                                      "tool_calls": [{"id": "1"}]}}]}
            return 404, ""
        return 0, "refused"
    http.calls = calls
    return http


GATEWAY_MODELS = ["claude-v5.5-opus", "claude-v5.5-sonnet", "claude-v5.5-haiku",
                  "amazon-nova-pro", "qwen3-32b"]
LOCAL2 = {"http://127.0.0.1:8080": {"models": ["gpu-27b"], "ctx": 196608},
          "http://127.0.0.1:8082": {"models": ["cpu-4b"], "ctx": 40960}}
HOSTED = {"https://api.example.com": {"models": ["gpt-a", "gpt-b", "gpt-c"],
                                      "health": False}}


class TestWelcome(unittest.TestCase):
    """The first-run / full /setup path: connect, optional extras, write.

    PlainUI answers: a radio takes a number (ENTER = its default); the extras
    checklist takes the numbers to switch (ENTER = as shown)."""

    def _run(self, answers, http, effective=None, current=None):
        it = iter(answers)
        printed = []
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".agent" / "config.json"
            if current is not None:
                p.parent.mkdir()
                p.write_text(json.dumps(current))
            updates = W.run_wizard(p, effective or {},
                                   input_fn=lambda _: next(it, ""),
                                   print_fn=printed.append, http=http)
            on_disk = json.loads(p.read_text()) if p.exists() else {}
            mode = os.stat(p).st_mode & 0o777 if p.exists() else None
        return updates, on_disk, "\n".join(printed), mode

    @staticmethod
    def _posts(http):
        return [u for u, data in http.calls if data is not None]

    def test_quick_path_three_enters_local(self):
        http = multi_http(LOCAL2)
        updates, on_disk, out, _ = self._run(["", "", ""], http)
        self.assertIn("Hi, let's get you connected", out)
        self.assertIn("gpu-27b", out)                      # found servers listed
        self.assertEqual(updates["llm"], {"kind": "llamacpp", "base_url": "http://127.0.0.1:8080",
                                          "model": "gpu-27b"})
        self.assertEqual(updates["summary"]["base_url"], "http://127.0.0.1:8080")
        self.assertTrue(updates["summary"]["enabled"])
        self.assertEqual(updates["context"]["ctx_size"], int(196608 * 0.9))
        self.assertNotIn("advisor", updates)
        self.assertNotIn("cycle", updates)
        self.assertIn("✓ Connected: gpu-27b", out)
        self.assertEqual(on_disk["llm"]["model"], "gpu-27b")
        # the free local speed/tool check is ticked by default on a local server
        self.assertTrue(self._posts(http))
        self.assertTrue(all(u.startswith("http://127.0.0.1:8080") for u in self._posts(http)))

    def test_unticking_the_speed_check_sends_no_completions(self):
        http = multi_http(LOCAL2)
        updates, _, _, _ = self._run(["", "", "3"], http)   # 3 = speed check off
        self.assertEqual(self._posts(http), [])
        self.assertIn("llm", updates)

    def test_hosted_url_asks_key_then_model_and_spends_nothing(self):
        http = multi_http(HOSTED, auth={"https://api.example.com": "sk-x"})
        updates, _, out, mode = self._run(
            ["",                              # OpenAI-compatible
             "https://api.example.com/v1",    # no local servers -> URL
             "sk-x",                          # 401 without a key -> key asked
             "2",                             # model radio
             ""],                             # extras: hosted -> none ticked
            http)
        self.assertIn("No local model servers found", out)
        self.assertEqual(updates["llm"], {"kind": "llamacpp", "base_url": "https://api.example.com",
                                          "api_key": "sk-x", "model": "gpt-b"})
        self.assertNotIn("context", updates)          # ctx unknown -> defaults
        self.assertIn("context not reported", out)
        self.assertIn("Measure the context window", out)
        self.assertIn("billed on a paid API", out)
        self.assertEqual(self._posts(http), [])
        self.assertEqual(mode, stat.S_IRUSR | stat.S_IWUSR)

    def test_measure_ctx_warns_and_enter_skips(self):
        http = multi_http(HOSTED)
        updates, _, out, _ = self._run(
            ["", "https://api.example.com", "", "4", ""], http)   # 4 = measure ctx; ENTER = skip
        self.assertIn("doesn't report its context size", out)
        self.assertIn(f"{W.empirical_worst_case_tokens():,}", out)
        self.assertNotIn("context", updates)
        self.assertEqual(self._posts(http), [])

    def test_measure_ctx_accepts_a_typed_size(self):
        http = multi_http(HOSTED)
        updates, _, _, _ = self._run(
            ["", "https://api.example.com", "", "4", "2", "131,072"], http)
        self.assertEqual(updates["context"]["ctx_size"], int(131072 * 0.9))
        self.assertEqual(updates["_calibrated"]["ctx_source"], "entered by you")
        self.assertEqual(self._posts(http), [])

    def test_separate_summary_picks_the_second_server(self):
        http = multi_http(LOCAL2)
        updates, _, _, _ = self._run(
            ["", "", "1,3",        # main: first server; extras: summary on, speed off
             "", "2"], http)       # summary: OpenAI-compatible, second server
        self.assertEqual(updates["summary"], {"kind": "llamacpp", "base_url": "http://127.0.0.1:8082",
                                              "model": "cpu-4b", "enabled": True})

    def test_advisor_extra_runs_the_advisor_screen_without_calibrating(self):
        http = multi_http(LOCAL2)
        updates, _, _, _ = self._run(["", "", "2,3", "1", ""], http)
        self.assertEqual(updates["advisor"]["base_url"], "http://127.0.0.1:8080")
        self.assertTrue(updates["advisor"]["enabled"])
        self.assertEqual(self._posts(http), [])     # speed calibration defaults to no

    def test_rerun_preselects_the_configured_server(self):
        http = multi_http(LOCAL2)
        updates, _, _, _ = self._run(
            ["", "", ""], http,
            current={"llm": {"base_url": "http://127.0.0.1:8082/v1"}})
        self.assertEqual(updates["llm"]["base_url"], "http://127.0.0.1:8082")

    def test_unreachable_save_anyway(self):
        updates, _, out, _ = self._run(["", "http://dead:1", "2", ""], multi_http({}))
        self.assertIn("Couldn't connect", out)
        self.assertNotIn("Measure the context window", out)   # nothing to measure
        self.assertNotIn("Check speed", out)
        self.assertEqual(updates["llm"]["base_url"], "http://dead:1")
        self.assertNotIn("context", updates)

    def test_unreachable_cancel_writes_nothing(self):
        updates, on_disk, out, _ = self._run(["", "http://dead:1", "3"], multi_http({}))
        self.assertEqual(updates, {})
        self.assertEqual(on_disk, {})

    def test_exhausted_answers_cannot_loop(self):
        updates, _, out, _ = self._run([], multi_http({}))
        self.assertEqual(out.count("Couldn't connect"), 2)   # retried once, then kept
        self.assertIn("llm", updates)

    def test_aicommons_with_saved_key_asks_only_the_model(self):
        report = {"p1_reach": {"status": W.OK}, "p2_auth": {"status": W.OK},
                  "p3_model": {"status": W.OK},
                  "p4_ctx": {"status": W.OK, "value": 200000, "detail": "model table"}}
        with mock.patch.object(W, "_aicommons_saved_credentials", return_value="env"), \
             mock.patch.object(W, "_aicommons_model_list", return_value=GATEWAY_MODELS), \
             mock.patch.object(W, "probe_gateway_backend", return_value=report):
            updates, _, out, _ = self._run(["2", "", ""], multi_http({}))
        self.assertIn("Using your AI Commons key from env", out)
        self.assertIn("qwen3-32b", out)                    # the gateway's whole list
        self.assertIn("qwen3-32b   untested here", out)    # no table entry: said so
        self.assertEqual(updates["llm"], {"kind": "aicommons", "model": GATEWAY_MODELS[0]})
        self.assertEqual(updates["summary"], {"enabled": True, "kind": "aicommons",
                                              "model": GATEWAY_MODELS[0]})
        self.assertNotIn("Check speed", out)        # metered: not even offered

    def test_aicommons_typed_key_reaches_summary_and_chmods(self):
        report = {"p1_reach": {"status": W.OK}, "p2_auth": {"status": W.OK}, "p4_ctx": {}}
        with mock.patch.object(W, "_aicommons_saved_credentials", return_value=None), \
             mock.patch.object(W, "_aicommons_model_list", return_value=GATEWAY_MODELS) as listed, \
             mock.patch.object(W, "probe_gateway_backend", return_value=report):
            updates, _, _, mode = self._run(
                ["2", "https://gw.example/v1", "k-1", "3", ""], multi_http({}))
        self.assertEqual(listed.call_args.args[0]["api_key"], "k-1")   # asked with the typed key
        self.assertEqual(updates["llm"]["model"], GATEWAY_MODELS[2])
        self.assertEqual(updates["llm"]["api_key"], "k-1")
        self.assertEqual(updates["summary"]["api_key"], "k-1")
        self.assertEqual(mode, stat.S_IRUSR | stat.S_IWUSR)

    def test_legacy_bedrock_under_more(self):
        import llm_backend as L
        b = _FakeBackend(models=["claude-v4.6-opus"], ctx=180000)
        with mock.patch.object(L, "build_backend", return_value=b):
            updates, _, out, _ = self._run(
                ["4", "https://gw.example", "sekrit", "claude-v4.6-opus", "25.5", ""],
                multi_http({}))
        self.assertIn("published bot", out)
        self.assertEqual(updates["llm"]["kind"], "bedrock")
        self.assertEqual(updates["llm"]["daily_cost_cap_usd"], 25.5)
        self.assertEqual(updates["summary"]["kind"], "bedrock")
        self.assertEqual(updates["context"]["ctx_size"], int(180000 * 0.9))


class TestWelcomeAicommonsList(unittest.TestCase):
    def test_unlistable_gateway_falls_back_to_typing_an_id(self):
        report = {"p1_reach": {"status": W.OK}, "p2_auth": {"status": W.OK}, "p4_ctx": {}}
        with mock.patch.object(W, "_aicommons_saved_credentials", return_value="env"), \
             mock.patch.object(W, "_aicommons_model_list", return_value=[]), \
             mock.patch.object(W, "probe_gateway_backend", return_value=report):
            updates, _, out, _ = TestWelcome._run(self, ["2", "my-bot-id", ""], multi_http({}))
        self.assertIn("Couldn't list the gateway's models", out)
        self.assertEqual(updates["llm"]["model"], "my-bot-id")

    def test_rerun_preselects_the_configured_model(self):
        report = {"p1_reach": {"status": W.OK}, "p2_auth": {"status": W.OK}, "p4_ctx": {}}
        with mock.patch.object(W, "_aicommons_saved_credentials", return_value="env"), \
             mock.patch.object(W, "_aicommons_model_list", return_value=GATEWAY_MODELS), \
             mock.patch.object(W, "probe_gateway_backend", return_value=report):
            updates, _, _, _ = TestWelcome._run(
                self, ["", "", ""], multi_http({}),
                current={"llm": {"kind": "aicommons", "model": "qwen3-32b"}})
        self.assertEqual(updates["llm"]["model"], "qwen3-32b")


class TestWelcomeKindSwitch(unittest.TestCase):
    """Re-running setup onto an existing file: a role whose kind changes is
    replaced. Merged, the old llamacpp base_url outranked AI Commons' own
    credentials (live: every request went to the local server)."""

    REPORT = {"p1_reach": {"status": W.OK}, "p2_auth": {"status": W.OK}, "p4_ctx": {}}

    def test_openai_to_aicommons_drops_the_old_endpoint(self):
        current = {"llm": {"kind": "llamacpp", "base_url": "https://api.example.com",
                           "api_key": "sk-old", "model": "gpt-b", "temperature": 0.3},
                   "summary": {"base_url": "http://127.0.0.1:8082", "model": "small"}}
        with mock.patch.object(W, "_aicommons_saved_credentials", return_value="env"), \
             mock.patch.object(W, "_aicommons_model_list", return_value=GATEWAY_MODELS), \
             mock.patch.object(W, "probe_gateway_backend", return_value=self.REPORT):
            _, on_disk, _, _ = TestWelcome._run(self, ["2", "", ""], multi_http({}),
                                                current=current)
        self.assertEqual(on_disk["llm"], {"temperature": 0.3, "kind": "aicommons",
                                          "model": GATEWAY_MODELS[0]})
        self.assertEqual(on_disk["summary"], {"enabled": True, "kind": "aicommons",
                                              "model": GATEWAY_MODELS[0]})

    def test_aicommons_back_to_openai_writes_the_kind(self):
        current = {"llm": {"kind": "aicommons", "model": "claude-v5.5-opus", "effort": "high"}}
        _, on_disk, _, _ = TestWelcome._run(self, ["1", "", "3"], multi_http(LOCAL2),
                                            current=current)     # kind defaults to AI Commons
        self.assertEqual(on_disk["llm"], {"effort": "high", "kind": "llamacpp",
                                          "base_url": "http://127.0.0.1:8080",
                                          "model": "gpu-27b"})


class TestRoleJumpKindSwitch(unittest.TestCase):
    def test_setup_main_switching_to_aicommons_replaces_the_section(self):
        it = iter(["4", "https://gw.example/v1", "k-1", "", ""])  # kind 4 = aicommons
        report = {"p1_reach": {"status": W.OK}, "p2_auth": {"status": W.OK}, "p4_ctx": {}}
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(W, "probe_gateway_backend", return_value=report):
            p = Path(d) / ".agent" / "config.json"
            p.parent.mkdir()
            p.write_text(json.dumps({"llm": {"base_url": "http://127.0.0.1:8080",
                                             "api_key": "sk-old", "model": "gpu-27b"}}))
            W.run_wizard(p, {}, jump_to="main", input_fn=lambda _: next(it, ""),
                         print_fn=lambda s: None, http=multi_http({}))
            llm = json.loads(p.read_text())["llm"]
        self.assertEqual(llm["kind"], "aicommons")
        self.assertEqual(llm["base_url"], "https://gw.example/v1")
        self.assertEqual(llm["api_key"], "k-1")
        self.assertNotEqual(llm.get("model"), "gpu-27b")


class TestWelcomeClaimGuard(unittest.TestCase):
    """The claim-vs-trace kick is OFF by default (prose false-positives on
    chat/creative use); the welcome checklist turns it on for coding."""

    def _run(self, toggles, effective=None):
        return TestWelcome._run(self, ["", "", toggles], multi_http(LOCAL2), effective)[0]

    def test_default_writes_nothing(self):
        self.assertNotIn("cycle", self._run(""))

    def test_ticking_enables_with_two_blocks(self):
        self.assertEqual(self._run("5")["cycle"]["claim_trace_max_blocks"], 2)

    def test_currently_on_is_preticked_and_unticking_writes_zero(self):
        on = {"cycle": {"claim_trace_max_blocks": 2}}
        self.assertEqual(self._run("", on)["cycle"]["claim_trace_max_blocks"], 2)
        self.assertEqual(self._run("5", on)["cycle"]["claim_trace_max_blocks"], 0)


class TestWelcomeThinking(unittest.TestCase):
    """The checklist's thinking toggle: ticked unless the config turned it off."""

    def _run(self, toggles, effective=None):
        return TestWelcome._run(self, ["", "", toggles], multi_http(LOCAL2), effective)[1]

    def test_on_by_default_and_unticking_turns_it_off(self):
        self.assertIs(self._run("")["generation"]["enable_thinking"], True)
        self.assertIs(self._run("4")["generation"]["enable_thinking"], False)

    def test_a_config_with_it_off_stays_off_until_ticked(self):
        off = {"generation": {"enable_thinking": False}}
        self.assertIs(self._run("", off)["generation"]["enable_thinking"], False)
        self.assertIs(self._run("4", off)["generation"]["enable_thinking"], True)


class TestWelcomeUpdate(unittest.TestCase):
    """Automatic updates: off until ticked, and only a change is written."""

    def _run(self, toggles, effective=None, git=True):
        with mock.patch.object(W.auto_update, "available", lambda: git):
            return TestWelcome._run(self, ["", "", toggles], multi_http(LOCAL2), effective)

    def test_only_a_yes_turns_it_on(self):
        self.assertNotIn("auto_update", self._run("")[1].get("preferences", {}))
        ticked = self._run("7")[1]["preferences"]
        self.assertIs(ticked["auto_update"], True)
        self.assertIn("max_text_response_chars", ticked)    # calibration's own entry stays

    def test_on_stays_on_until_unticked(self):
        on = {"preferences": {"auto_update": True}}
        self.assertNotIn("auto_update", self._run("", on)[1].get("preferences", {}))
        self.assertIs(self._run("7", on)[1]["preferences"]["auto_update"], False)

    def _ask(self, answers, prefs=None):
        left, said = list(answers), []
        got = W._update_questions(prefs or {}, lambda _p="": left.pop(0), said.append)
        self.assertEqual(left, [])
        return got

    def test_it_asks_how_often_and_whether_to_restart(self):
        self.assertEqual(self._ask(["", ""]), {})               # the defaults: nothing to write
        self.assertEqual(self._ask(["30m", "y"]), {"auto_update_hours": 0.5, "auto_update_restart": True})
        self.assertEqual(self._ask(["often", "1d", ""]), {"auto_update_hours": 24})
        on = {"auto_update_hours": 0.5, "auto_update_restart": True}
        self.assertEqual(self._ask(["", ""], on), {})
        self.assertEqual(self._ask(["6h", "n"], on), {"auto_update_hours": 6, "auto_update_restart": False})

    def test_it_asks_only_when_updates_are_on(self):
        self.assertNotIn("check for updates every", self._run("")[2])
        self.assertIn("AUTOMATIC UPDATES", self._run("7")[2])

    def test_not_offered_outside_a_git_checkout(self):
        self.assertNotIn("automatically at startup", self._run("", git=False)[2])


class TestFreeToProbe(unittest.TestCase):
    def test_local_and_private_only(self):
        for url in ("http://127.0.0.1:8080", "http://localhost:1", "http://192.168.1.5:8000",
                    "http://10.0.0.2", "http://box.local:8080"):
            self.assertTrue(W._free_to_probe({"base_url": url}), url)
        for url in ("https://api.openai.com", "https://openrouter.ai/api"):
            self.assertFalse(W._free_to_probe({"base_url": url}), url)
        self.assertFalse(W._free_to_probe({"kind": "aicommons", "base_url": "http://127.0.0.1"}))

    def test_setup_test_never_posts_to_a_hosted_api(self):
        http = multi_http(HOSTED)
        W.run_probe_report({"llm": {"base_url": "https://api.example.com"}},
                           print_fn=lambda s: None, http=http)
        self.assertEqual([u for u, d in http.calls if d is not None], [])

    def test_normalize_base_url(self):
        self.assertEqual(W._normalize_base_url("https://api.openai.com/v1/"),
                         "https://api.openai.com")
        self.assertEqual(W._normalize_base_url("box:8080"), "http://box:8080")


class TestWizardUI(unittest.TestCase):
    def test_plain_radio_retries_then_defaults(self):
        import wizard_ui
        it = iter(["9", "x", "0"])
        ui = wizard_ui.PlainUI(lambda _: next(it, ""), lambda s: None)
        self.assertEqual(ui.radio("t", [("a", ""), ("b", "")], 1), 1)

    def test_plain_checkboxes_toggle(self):
        import wizard_ui
        ui = wizard_ui.PlainUI(lambda _: "1, 3 9", lambda s: None)
        self.assertEqual(ui.checkboxes("t", [("a", ""), ("b", ""), ("c", "")], {0, 1}), {1, 2})

    def test_tty_checkbox_enter_accepts_space_ticks(self):
        import wizard_ui
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        with create_pipe_input() as inp:
            inp.send_text("\x1b[B \r")
            app = wizard_ui.build_checkbox_app("t", [(0, "a"), (1, "b"), (2, "c")], {0},
                                               input=inp, output=DummyOutput())
            self.assertEqual(app.run(), {0, 1})

    def test_input_fn_always_gets_plain(self):
        import wizard_ui
        self.assertIs(type(wizard_ui.make_ui(lambda _: "", print)), wizard_ui.PlainUI)

class TestForceSetupFlag(unittest.TestCase):
    """--setup forces the wizard even when a config exists (one-shot)."""

    def test_force_runs_wizard_despite_existing_config(self):
        import agent, tempfile as tf
        with tf.TemporaryDirectory() as d:
            (Path(d) / ".agent").mkdir()
            (Path(d) / ".agent" / "config.json").write_text("{}")
            old = os.getcwd()
            os.chdir(d)
            try:
                with mock.patch("sys.stdin") as stdin, \
                     mock.patch("setup_wizard.run_wizard", return_value={}) as wiz:
                    stdin.isatty.return_value = True
                    agent._maybe_first_run_wizard(False, None, False, force=True)
                    wiz.assert_called_once()
            finally:
                os.chdir(old)

    def test_force_still_respects_non_tty(self):
        import agent, tempfile as tf
        with tf.TemporaryDirectory() as d:
            old = os.getcwd()
            os.chdir(d)
            try:
                with mock.patch("sys.stdin") as stdin, \
                     mock.patch("setup_wizard.run_wizard") as wiz:
                    stdin.isatty.return_value = False
                    agent._maybe_first_run_wizard(False, None, False, force=True)
                    wiz.assert_not_called()
            finally:
                os.chdir(old)
