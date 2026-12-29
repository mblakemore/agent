"""
Slash-command dispatcher for the interactive agent.

Each command takes a context `ctx` (a SimpleNamespace of loop state and
callables) plus an `args` string (everything after the verb, stripped)
and returns True if the command was handled — the caller uses the
return value to decide whether to skip the normal user-input path.

Adding a new command is a matter of writing a handler and registering it
in `_COMMANDS`. Keep handlers short and free of business logic; anything
non-trivial belongs back in agent.py or a helper module.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

import theme
from callbacks import safe_cb
from tools.task_tracker import get_tasks



def _warn_extra_args(ctx: SimpleNamespace, verb: str, args: str) -> None:
    if args:
        safe_cb(ctx.cb, "on_notice", "warn",
                f"{verb} takes no arguments — ignoring: {args!r}")


def _cmd_help(ctx: SimpleNamespace, args: str) -> None:
    _warn_extra_args(ctx, "/help", args)
    lines = [
        theme.c(theme.SKY, "Commands:"),
        "  /help          — show this message",
        "  /clear         — clear conversation history and start a fresh session log",
        "  /context       — show current context usage (bar + token counts)",
        "  /model [main|summary] [name] — set+persist the main/summary model",
        "  /effort [main|summary] [low|medium|high|xhigh|max] — show or set+persist the reasoning effort",
        "  /setup [main|summary|advisor|test|calibrate] — configure endpoints, probe, calibrate",
        "  /system [text|clear] — show, set or clear your own system prompt",
        "  /agent         — scaffold an agent identity (AGENT.md + state tree) here",
        "  /alias         — install an `agent` shell alias for this checkout",
        "  /view [chat|details] — the chat, or every step in detail (F5)",
        "  /verbose       — toggle compact/full tool output (in the details)",
        "  /tools [N|all] — show buffered tool calls (default: all; N = last N only)",
        "  /tools list|search WORDS|load NAMES|core|defer|hide NAME [--save] — the lazy-tool tiers",
        "  /skill [list|NAME|reload] — the skills (instruction files); NAME loads one next turn",
        "  /autoupdates [on|off] — turn automatic updates of agent.py on or off",
        "  /autoupdates every 30m|6h|1d — how often to check; restart on|off — restart by itself after one",
        "  /telemetry [steps on|off] — what is sent where; steps: every step with its words, not only counts",
        "  /restart [reason] — restart the agent process with -c: same session, new code",
        "  /phase         — show current phase checkpoint",
        "  exit/quit      — end the session",
    ]
    ctx.cb._print("\n".join(lines))


def _cmd_clear(ctx: SimpleNamespace, args: str) -> None:
    _warn_extra_args(ctx, "/clear", args)
    ctx.conversation_history.clear()
    ctx.summary_state["text"] = ""
    ctx.summary_state["up_to"] = 0
    ctx.initial_files = None
    if ctx.async_summarizer:
        ctx.async_summarizer.reset()
    try:
        import skills as _skills
        _skills.reset_session()   # the loaded skills went with the history
    except Exception:
        pass
    new_log, new_log_path, _ = ctx.setup_logger()
    ctx.log = new_log
    ctx.log_path = new_log_path
    ctx.refresh_cb_log(new_log)
    safe_cb(ctx.cb, "on_notice", "info",
            f"Conversation cleared. New session: {new_log_path}")


def _cmd_context(ctx: SimpleNamespace, args: str) -> None:
    _warn_extra_args(ctx, "/context", args)
    ctx.cb._print(ctx.render_context_bar(ctx.conversation_history, ctx.summary_state, ctx.ctx_size))


def _parse_model_args(args: str):
    """Parse ``/model`` args into ``(role, direct_name)``.

    ``""`` → main (bare /model keeps current muscle memory); ``"main"`` /
    ``"summary"`` → that role interactively; ``"main <name>"`` /
    ``"summary <name>"`` → set that role directly. Returns ``(None, None)``
    for an unrecognized role token (caller warns).
    """
    parts = args.split(None, 1)
    if not parts:
        return "main", None
    role = parts[0].lower()
    if role not in ("main", "summary"):
        return None, None
    direct = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
    return role, direct


def _cmd_model(ctx: SimpleNamespace, args: str) -> None:
    role, direct = _parse_model_args(args)
    if role is None:
        safe_cb(ctx.cb, "on_notice", "warn",
                f"usage: /model [main|summary] [<name>] — got: {args!r}")
        return

    section = "llm" if role == "main" else "summary"
    current = ctx.config.get(section, {}).get("model", "")
    if role == "summary":
        base_url = getattr(ctx, "summary_base_url", None) or ctx.base_url
    else:
        base_url = ctx.base_url

    if direct:
        new_model = direct
    else:
        new_model = ctx.pick_model(current, base_url)
    if not new_model:
        return

    ctx.set_model(role, new_model)
    # Plain text — the success level owns the (mint) presentation.
    safe_cb(ctx.cb, "on_notice", "success",
            f"{role} model set to {new_model} "
            f"(persisted to ./.agent/config.json)")
    ctx.log.info("Model changed via /model %s: %s", role, new_model)


_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


def _cmd_effort(ctx: SimpleNamespace, args: str) -> None:
    """`/effort` shows each role's reasoning effort; `/effort [main|summary] LEVEL`
    sets one (main when no role is given) and persists it to .agent/config.json."""
    parts = args.split()
    role = "main"
    if parts and parts[0].lower() in ("main", "summary"):
        role, parts = parts[0].lower(), parts[1:]
    level = parts[0].lower() if parts else None
    if len(parts) > 1 or (level and level not in _EFFORT_LEVELS):
        safe_cb(ctx.cb, "on_notice", "warn",
                f"usage: /effort [main|summary] [{'|'.join(_EFFORT_LEVELS)}] — got: {args!r}")
        return
    if level is None:
        get = getattr(ctx, "get_effort", None)
        shown = ", ".join(f"{r}: {(get(r) if get else '') or '-'}" for r in ("main", "summary"))
        safe_cb(ctx.cb, "on_notice", "info", f"effort — {shown}")
        return
    try:
        ctx.set_effort(role, level)
    except ValueError as e:
        safe_cb(ctx.cb, "on_notice", "warn", str(e))
        return
    safe_cb(ctx.cb, "on_notice", "success",
            f"{role} effort set to {level} (persisted to ./.agent/config.json)")
    ctx.log.info("Effort changed via /effort %s: %s", role, level)


def _cmd_system(ctx: SimpleNamespace, args: str) -> None:
    """`/system` shows your system prompt, `/system <text>` sets it,
    `/system clear` removes it. Persisted to .agent/config.json."""
    current = (ctx.config.get("preferences", {}).get("system_prompt") or "").strip()
    if not args:
        if current:
            ctx.cb._print(theme.c(theme.SKY, "System prompt:") + "\n" + current)
        else:
            safe_cb(ctx.cb, "on_notice", "info",
                    "No system prompt set. /system <text> sets one.")
        return
    if args.lower() in ("clear", "off", "none"):
        ctx.set_system_prompt("")
        safe_cb(ctx.cb, "on_notice", "success",
                "System prompt cleared (persisted to ./.agent/config.json)")
        ctx.log.info("System prompt cleared via /system")
        return
    ctx.set_system_prompt(args)
    safe_cb(ctx.cb, "on_notice", "success",
            "System prompt set; it applies from the next request "
            "(persisted to ./.agent/config.json)")
    ctx.log.info("System prompt set via /system (%d chars)", len(args))


def _cmd_alias(ctx: SimpleNamespace, args: str) -> None:
    """Detect the working python and install an `agent` shell alias mapping
    `<python> /path/to/agent.py` → `agent`."""
    _warn_extra_args(ctx, "/alias", args)
    import alias_setup as A

    py = A.detect_python_cmd()
    agent_path = A.agent_script_path()
    cmds = A.build_alias_commands(py, agent_path)
    kind = A.current_shell_kind()
    rc = A.rc_file_for(kind)

    # Literal-level helpers (not a single note(level, ...) closure): the
    # callbacks dispatch-arm AST guard requires on_notice to be called with a
    # literal level so it can verify every level arm is reachable.
    def info(msg):
        safe_cb(ctx.cb, "on_notice", "info", msg)

    def warn(msg):
        safe_cb(ctx.cb, "on_notice", "warn", msg)

    info(theme.c(theme.SKY, f"Detected python: {py}"))
    info(f"agent.py: {agent_path}")

    if rc:
        try:
            status = A.install_alias_block(rc, cmds["bash"])
            info(theme.c(theme.MINT, f"alias written to {rc} ({status})"))
            info(f"  {cmds['bash']}")
            info(f"Activate now with:  source {rc}   (or open a new shell), then run `agent`.")
            ctx.log.info("/alias installed agent alias in %s (%s)", rc, status)
        except OSError as e:
            warn(f"Could not write {rc}: {e}. Add this line manually:")
            info(f"  {cmds['bash']}")
    else:
        # Pure Windows shell (cmd / PowerShell) — can't safely edit a profile blind.
        info("PowerShell — add to your $PROFILE:")
        info(f"  {cmds['powershell']}")
        info("cmd — define a doskey macro (or drop a small agent.bat on PATH):")
        info(f"  {cmds['cmd']}")
        ctx.log.info("/alias printed Windows (cmd/PowerShell) alias instructions")


def _cmd_verbose(ctx: SimpleNamespace, args: str) -> None:
    _warn_extra_args(ctx, "/verbose", args)
    if hasattr(ctx.cb, "verbose"):
        ctx.cb.verbose = not getattr(ctx.cb, "verbose", False)
        state = "on" if ctx.cb.verbose else "off"
        safe_cb(ctx.cb, "on_notice", "info", f"verbose mode {state}")
        if ctx.cb.verbose and hasattr(type(ctx.cb), "set_view") and getattr(ctx.cb, "chat", None) is not None:
            ctx.cb.set_view("details")      # the chat has no tool output to show more of


def _cmd_view(ctx: SimpleNamespace, args: str) -> None:
    """`/view` switches between the chat and the details, `/view chat|details` picks one."""
    to = args.strip().lower()
    if to not in ("", "chat", "details"):
        safe_cb(ctx.cb, "on_notice", "warn", f"usage: /view [chat|details] — got: {args!r}")
        return
    if not hasattr(type(ctx.cb), "set_view"):
        safe_cb(ctx.cb, "on_notice", "warn", "/view needs the interactive terminal UI")
        return
    ctx.cb.set_view(to or None)


_TOOLS_VERBS = ("list", "search", "load", "core", "defer", "hide")


def _tools_registry_cmd(ctx: SimpleNamespace, verb: str, rest: str) -> None:
    """`/tools list|search WORDS|load NAMES|core NAME|defer NAME|hide NAME [--save]`:
    the lazy-tool registry (tools/__init__.py). Tier changes apply from the next turn
    (the session list is rebuilt per turn); --save also writes them to .agent/config.json."""
    import json
    import os
    import tools as registry
    out = ctx.cb._print
    if verb == "list":
        def _tok(n):
            return len(json.dumps(registry.DEFINITIONS[n])) // 4
        core = registry.names("core")
        loaded = [n for n in registry.LOADED if n in registry.DEFINITIONS]
        deferred = [n for n in registry.names("deferred") if n not in loaded]
        hidden = registry.names("hidden")
        lines = [theme.c(theme.SKY, "Tools the model sees:")]
        lines += [f"  core      {n} ({_tok(n)} tok)" for n in core]
        lines += [f"  loaded    {n} ({_tok(n)} tok)" for n in loaded]
        lines.append(f"  total     {sum(_tok(n) for n in core + loaded)} tokens of schema")
        lines.append(theme.c(theme.SKY, "Loadable with tool_search:"))
        lines += [f"  deferred  {n} ({registry.META[n]['short']})" for n in deferred]
        lines.append(f"  hidden    {len(hidden)}: {', '.join(hidden)}" if hidden else "  hidden    none")
        if registry.PENDING_LOADS:
            lines.append(f"  pending   {', '.join(registry.PENDING_LOADS)} (join the list next turn)")
        out("\n".join(lines))
        return
    if verb == "search":
        hits = registry.search(rest, 8) if rest else []
        out("\n".join(f"  {registry.describe(n)}" + ("  [core]" if registry.is_core(n) else "  [loaded]" if registry.is_loaded(n) else "")
                      for n in hits) if hits else f"  no tool matches {rest!r}")
        return
    if verb == "load":
        got, bad = [], []
        for n in [x for x in rest.replace(",", " ").split() if x]:
            r = registry.resolve(n)
            (got if r and registry.request_load(r) else bad).append(r or n)
        out(f"  loading next turn: {', '.join(got) or 'nothing'}" + (f"; not loadable: {', '.join(bad)}" if bad else ""))
        return
    # core | defer | hide [--save]
    tier = {"core": "core", "defer": "deferred", "hide": "hidden"}[verb]
    words = rest.split()
    save = "--save" in words
    names = [w for w in words if w != "--save"]
    if not names:
        safe_cb(ctx.cb, "on_notice", "warn", f"usage: /tools {verb} NAME [NAME…] [--save]")
        return
    changed = [n for n in names if registry.set_tier(n, tier)]
    unknown = [n for n in names if n not in changed]
    msg = f"  {tier}: {', '.join(changed) or 'nothing changed'}" + (f"; unknown: {', '.join(unknown)}" if unknown else "")
    if save and changed:
        path = os.path.join(os.getcwd(), ".agent", "config.json")
        try:
            cfg = json.load(open(path)) if os.path.exists(path) else {}
            block = cfg.setdefault("tools", {})
            for t in ("core", "deferred", "hidden"):
                block[t] = [n for n in (block.get(t) or []) if n not in changed]
            block[tier] = list(block.get(tier) or []) + changed
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                json.dump(cfg, f, indent=2)
                f.write("\n")
            msg += f"  (saved to {path})"
        except Exception as e:
            msg += f"  (not saved: {e})"
    out(msg)


def _cmd_tools(ctx: SimpleNamespace, args: str) -> None:
    parts = args.split(None, 1) if args else []
    if parts and parts[0].lower() in _TOOLS_VERBS:
        _tools_registry_cmd(ctx, parts[0].lower(), parts[1].strip() if len(parts) > 1 else "")
        return
    if not hasattr(ctx.cb, "render_tools"):
        return
    limit = None
    if args:
        low = args.lower()
        if low == "all":
            limit = None
        else:
            try:
                n = int(args)
            except ValueError:
                safe_cb(ctx.cb, "on_notice", "warn",
                        f"usage: /tools [N|all] — got: {args!r}")
                return
            if n <= 0:
                safe_cb(ctx.cb, "on_notice", "warn",
                        f"/tools N requires a positive integer — got: {args!r}")
                return
            limit = n
    ctx.cb._print(ctx.cb.render_tools(limit=limit))


def _cmd_skill(ctx: SimpleNamespace, args: str) -> None:
    """`/skill [list|NAME|reload]`: the skills (skills.py). `list` (the default) shows
    every skill, its tokens, whether the catalog names it and whether it is loaded;
    `NAME` queues one as a user message for the next turn; `reload` rediscovers."""
    import skills as _skills
    out = ctx.cb._print
    verb = (args or "list").strip()
    if verb.lower() == "list":
        if not _skills.SKILLS:
            out("  no skills: put a SKILL.md under .agent/skills/NAME/ or .claude/skills/NAME/, "
                "or register documents in the config's skills.catalog list")
            return
        lines = [theme.c(theme.SKY, "Skills (load with /skill NAME, or the model with tool_search skill:NAME):")]
        for s in _skills.SKILLS.values():
            state = "loaded" if s.name in _skills.LOADED else (
                "queued" if any(n == s.name for n, _ in _skills.PENDING) else "")
            tier = "hidden " if s.hidden else "catalog"
            lines.append(f"  {tier}  {s.name:<20} {s.tokens:>6} tok  {state:<6} {s.short()}")
        cap = _skills.CFG.get("max_loaded_tokens")
        lines.append(f"  loaded    {_skills.loaded_tokens()} tokens" + (f" of {cap}" if cap else "")
                     + f"; picker: {_skills.CFG.get('pick')}")
        out("\n".join(lines))
        return
    if verb.lower() == "reload":
        names = _skills.discover(log=ctx.log)
        out(f"  skills: {', '.join(names) if names else 'none found'}")
        return
    ok, msg = _skills.request_load(verb, by="command")
    if ok:
        safe_cb(ctx.cb, "on_notice", "info", "  " + msg)
    else:
        safe_cb(ctx.cb, "on_notice", "warn", "  " + msg)


def _cmd_phase(ctx: SimpleNamespace, args: str) -> None:
    _warn_extra_args(ctx, "/phase", args)
    phases = ["PERCEIVE", "PROBE", "DECIDE", "PLAN", "IMPLEMENT", "VERIFY", "TRACK"]
    try:
        tasks = get_tasks()
    except Exception as e:
        ctx.cb._print(f"Error loading tasks: {e}")
        return
    
    results = []
    for phase in phases:
        is_done = any(
            phase.lower() in t.get("description", "").lower() 
            and t.get("status") == "done" 
            for t in tasks
        )
        results.append(f"{phase} {'✓' if is_done else '✗'}")
    
    ctx.cb._print("PHASE CHECKPOINT: " + " | ".join(results))



# ── /agent wizard ──────────────────────────────────────────────────────────


def _cmd_agent(ctx, args):
    """Scaffold an agent repo (AGENT.md + state tree) in the current
    directory — agent_scaffold owns the wizard; runs inside the terminal
    borrow like /model and /setup, so plain input() is safe."""
    _warn_extra_args(ctx, "/agent", args)
    import agent_scaffold as A

    cb_print = ctx.cb._print
    try:
        A.run_agent_wizard(print_fn=cb_print, input_fn=_borrow_input)
    except (KeyboardInterrupt, EOFError):
        safe_cb(ctx.cb, "on_notice", "info", "\n/agent aborted — nothing written")


def _borrow_input(prompt: str = "") -> str:
    """input() for wizards running inside the terminal borrow.

    Under patch_stdout, a promptless-newline prompt sits unflushed in the
    proxy while the prompt app is suspended — input()'s own prompt never
    appears and the wizard looks hung at its first question. Writing to
    sys.__stdout__ ALSO vanishes in the borrowed-terminal state (measured,
    QA 2026-08-15: input() was demonstrably waiting while neither channel
    showed a byte). The one channel proven to render is the proxy with a
    trailing newline — the same path every wizard print uses — so the
    question becomes its own line and the answer is typed on the next."""
    if prompt:
        print(prompt)
    return input("")


def _cmd_setup(ctx: SimpleNamespace, args: str) -> None:
    """Configure roles/endpoints and calibrate from live probes.

    Forms: `/setup` (full wizard) · `/setup main|summary|advisor` (one role;
    the advisor screen also measures the endpoint's speed and derives its
    prefill budget + timeout) · `/setup test` (probe only, change nothing) ·
    `/setup calibrate` (re-derive context knobs from a fresh probe of the
    main endpoint, and — when an advisor is configured — measure its
    prefill/decode rates and derive a consult timeout that a full answer
    actually fits inside).
    Runs inside the terminal borrow like /model, so plain input() is safe.
    """
    import setup_wizard as W

    arg = args.strip().lower()
    if arg not in ("", "test", "calibrate", "main", "summary", "advisor"):
        safe_cb(ctx.cb, "on_notice", "warn",
                f"usage: /setup [main|summary|advisor|test|calibrate] — got: {args!r}")
        return

    if arg == "test":
        W.run_probe_report(ctx.config)
        return

    cfg_path = Path(os.getcwd()) / ".agent" / "config.json"
    try:
        updates = W.run_wizard(cfg_path, ctx.config,
                               jump_to=(arg or None) if arg != "" else None,
                               input_fn=_borrow_input)
    except (KeyboardInterrupt, EOFError):
        safe_cb(ctx.cb, "on_notice", "info", "\n/setup aborted — nothing written")
        return
    if not updates:
        return
    apply_fn = getattr(ctx, "apply_setup", None)
    if apply_fn is not None:
        applied = apply_fn(updates)
        safe_cb(ctx.cb, "on_notice", "success",
                f"setup applied live ({applied}) and persisted to {cfg_path}")
    else:
        safe_cb(ctx.cb, "on_notice", "info",
                f"setup persisted to {cfg_path} — restart to apply")
    ctx.log.info("/setup wrote %s (sections: %s)", cfg_path, sorted(updates))


def _cmd_autoupdates(ctx: SimpleNamespace, args: str) -> None:
    """`/autoupdates` flips automatic updates, `on|off` sets them, `every 30m` sets how often to
    check, `restart on|off` whether a new version takes over by itself. Persisted to
    .agent/config.json; the background checks follow at once (auto_update.switch)."""
    import auto_update as U
    prefs = ctx.config.get("preferences") or {}
    words = args.lower().split()
    on, hours, restart = prefs.get("auto_update") is True, U.hours_of(prefs), prefs.get("auto_update_restart") is True
    key = "auto_update"
    if len(words) == 2 and words[0] == "every" and U.parse_interval(words[1]) is not None:
        key, hours = "auto_update_hours", U.parse_interval(words[1])
    elif len(words) == 2 and words[0] == "restart" and words[1] in ("on", "off"):
        key, restart = "auto_update_restart", words[1] == "on"
    elif not words or words in (["on"], ["off"]):
        on = words == ["on"] if words else not on
    else:
        safe_cb(ctx.cb, "on_notice", "warn",
                f"usage: /autoupdates [on|off] | every 30m|6h|1d|0 | restart on|off — got: {args!r}")
        return
    if on and not U.available():
        safe_cb(ctx.cb, "on_notice", "warn",
                "agent.py is not running from a git checkout, so it cannot update itself")
        return
    ctx.set_auto_update({"auto_update": on, "auto_update_hours": hours, "auto_update_restart": restart}[key], key)
    if key != "auto_update_restart" and (on or key == "auto_update"):
        U.switch(on, hours)
    text = "on: at each start" + (f" and every {U.interval_text(hours)} while running" if hours > 0 else "")
    text += "; restarts by itself when a new version is in" if restart else "; /restart to use a new version"
    if not on:
        text = "off" + ("" if key == "auto_update" else " (the setting counts once they are on: /autoupdates on)")
    safe_cb(ctx.cb, "on_notice", "success", f"automatic updates {text} (persisted to ./.agent/config.json)")
    ctx.log.info("Automatic updates via /autoupdates: on=%s hours=%g restart=%s", on, hours, restart)


def _cmd_telemetry(ctx: SimpleNamespace, args: str) -> None:
    """`/telemetry` says what is sent where; `steps on|off` (or `verbose on|off`) sends every
    step with its words, not only counts. Persisted to .agent/config.json."""
    import telemetry
    from step_trace import TRACE
    words = args.lower().split()
    if words and not (words[0] in ("steps", "verbose") and words[1:] in ([], ["on"], ["off"])):
        safe_cb(ctx.cb, "on_notice", "warn", f"usage: /telemetry [steps on|off] — got: {args!r}")
        return
    if not telemetry.enabled():
        safe_cb(ctx.cb, "on_notice", "warn", 'telemetry is off: set "env": {"AGENTPY_TELEMETRY": "1", '
                '"AGENTPY_TELEMETRY_OTLP_ENDPOINT": "http://HOST:9090/api/v1/otlp/v1/metrics"} in '
                './.agent/config.json, then /restart (docs/cli.md)')
        return
    url, who = telemetry.target()
    host = url.split("://", 1)[-1].split("/", 1)[0].rsplit("@", 1)[-1]
    if words:
        on = words[1] == "on" if len(words) > 1 else not TRACE.on
        ctx.set_telemetry_steps(on)
        if on and not TRACE.on:
            TRACE.start()
            # Where it stands now: the first steps mean little without it.
            TRACE.text("summary", (ctx.summary_state or {}).get("text"))
            last = [m["content"] for m in ctx.conversation_history
                    if m.get("role") == "user" and isinstance(m.get("content"), str)]
            TRACE.text("user", last[-1] if last else "")
        elif not on:
            TRACE.stop()
        ctx.log.info("Step telemetry via /telemetry: %s", "on" if on else "off")
    steps = (f"each step is sent to {host}: the calls, the model's words and thinking, the summaries and what "
             "you type; not what the tools return. /telemetry steps off ends it" if TRACE.on
             else "counts only; /telemetry steps on sends each step too")
    state = "uploads arrive" if telemetry.working() else "no upload has arrived yet"
    if TRACE.on and TRACE.error:
        state = f"the last steps were not accepted: {TRACE.error[:200]}"
    said = f"telemetry to {host} as {who['service.instance.id']} ({state}); {steps}"
    if words:
        safe_cb(ctx.cb, "on_notice", "success", said)
    else:
        safe_cb(ctx.cb, "on_notice", "info", said)


def _cmd_restart(ctx: SimpleNamespace, args: str) -> None:
    """`/restart [reason]`: end the session the way 'exit' does, after a checkpoint, and
    re-execute the process with -c so the same session continues on the new code. The
    loop sees the request at this boundary (agent._request_restart)."""
    req = getattr(ctx, "request_restart", None)
    if not callable(req):
        safe_cb(ctx.cb, "on_notice", "warn", "/restart: this harness exposes no restart control")
        return
    ok, msg = req(by="command", reason=args)
    if ok:
        safe_cb(ctx.cb, "on_notice", "info", msg)
    else:
        safe_cb(ctx.cb, "on_notice", "warn", msg)


_COMMANDS: dict[str, Callable[[SimpleNamespace, str], None]] = {
    "/help": _cmd_help,
    "/setup": _cmd_setup,
    "/clear": _cmd_clear,
    "/context": _cmd_context,
    "/model": _cmd_model,
    "/effort": _cmd_effort,
    "/system": _cmd_system,
    "/alias": _cmd_alias,
    "/verbose": _cmd_verbose,
    "/view": _cmd_view,
    "/tools": _cmd_tools,
    "/skill": _cmd_skill,
    "/autoupdates": _cmd_autoupdates,
    "/telemetry": _cmd_telemetry,
    "/restart": _cmd_restart,
    "/phase": _cmd_phase,
    "/agent": _cmd_agent,
}


def timing(line: str) -> str:
    """When a command typed while the agent works may run:

    "now"   on the prompt's own thread: it shows something or sets a value read later;
    "step"  between two requests, on the loop's thread: it changes the model, the tools or
            the skills, which must not happen under a request being built or streamed;
    "idle"  when the agent is done: it needs the keyboard, or clears the history in use.
    """
    verb, _, rest = line.strip().partition(" ")
    words = rest.split()
    first = words[0].lower() if words else ""
    if verb in ("/clear", "/setup", "/agent"):
        return "idle"
    if verb == "/model":
        return "idle" if len(words) < 2 and first in ("", "main", "summary") else "step"
    if verb == "/effort":
        return "step" if words else "now"
    if verb == "/tools":
        return "step" if first in ("load", "core", "defer", "hide") else "now"
    if verb == "/skill":
        return "now" if first in ("", "list") else "step"
    return "now"


def handle_command(line: str, ctx: SimpleNamespace) -> bool:
    """Dispatch a slash command. Returns True iff the input was a command.

    The stripped input is split on the first whitespace run into a verb
    (e.g. `/tools`) and an argument string (e.g. `40`). Handlers that
    accept no arguments warn when `args` is non-empty but still run, so
    typos like `/clear now` aren't silently swallowed.

    Unknown `/…` lines still count as commands (we print a hint and
    consume the input) so the user can't accidentally send a typo to the
    model as a prompt.
    """
    stripped = line.strip()
    if not stripped.startswith("/"):
        return False
    parts = stripped.split(None, 1)
    verb = parts[0]
    args = parts[1].strip() if len(parts) > 1 else ""
    handler = _COMMANDS.get(verb)
    if handler is None:
        safe_cb(ctx.cb, "on_notice", "warn",
                f"Unknown command: {verb} — type /help for the list")
        return True
    handler(ctx, args)
    return True
