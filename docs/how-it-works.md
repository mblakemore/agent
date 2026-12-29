# How it works

## The turn loop

Each cycle is a turn loop:

1. Build a context window from recent history plus an async summary of older history.
2. Stream a response from the LLM.
3. Execute any tool calls.
4. Feed results back in and repeat until the model stops calling tools, a turn limit is hit, or the user cancels.

In the code the loop is the `_Run` class in `agent.py`: the run's state as attributes, the exit gates as methods, and one method per step of a turn (`_begin_turn`, `_request`, `_stream`, `_record_response`, `_text_only`, `_tool_guard`, `_dispatch`, `_end_turn`), called in that order by `run()` until one of them ends the turn or the run. The interactive session around the loop is the `_Session` class, also steps in order (`_boot`, `_backends`, `_announce`, `_summarizer`, `_resume`, `_front_end`, `_first_prompt`, `_live_loop`, `_blocking_loop`, `_shutdown`); `run_agent_interactive` is a thin wrapper over it. The dispatch step runs each tool call through `_dispatch_call`, itself a sequence of named phases: parse, dedup, gate and execute, finish the result, the write-loop check, record, the exec_command follow-ups, the result-loop checks, and the repeated-error handling.

## Guardrails

- **Checkpointing**: history and summary state are written to `.agent/state/conversation_checkpoint.json` every turn. `--continue` resumes from there. The lead files of the trimmed window (the `@file` references of the first message, typically the identity file) are stored by name and re-read from disk on resume, so an identity file edited during the session is current after `-c`; if a file is gone, the checkpoint's copy is used. During a session, `@file` in a later message keeps the lead as it is unless it names a lead file, which re-reads them all. An identity file carries a working-directory preamble and a sentence saying it is the model's own; `context.model_guards` false drops both (and the `/home/user` clause of the system prompt) for models that need no steering. The lead files have one place in the history, the message that first attached them: a re-read, on `-c` or by a later `@CLAUDE.md`, replaces the text in that place, and the later message keeps a one-line note (plus any other files it named). Before this, every re-reference added a second whole copy, and an untrimmed window sent both, one of them stale, for the rest of the session. The refresh costs one prompt-cache miss over the history when the file has actually changed.
- **Async summarization** (`summarize.py`): a background thread condenses older messages while the main model keeps working, and shortens its own result when it is over the cap. On a caching backend the window head moves in chunks (an eviction, a collapse after an idle gap), and the summary of what left belongs in that request: `summary.ahead` makes it before the move (what the next eviction is certain to drop is summarized once the window is that full, the collapse summary once the idle gap reaches half the cache's lifetime) and the move aligns the new head to where the ready summary ends; `summary.wait_s` says what to do when none is ready (block for it, as before, or wait that long and go on with the last one). A finished summary whose edge is past the head is held until the head gets there, since applying it earlier would rewrite the cached prefix for nothing.
- **Cycle limits**: after `cycle.max_turns` turns (default 250) the agent is asked to wrap up; after `cycle.wind_down_turns` more it is forced to stop.
- **Text-loop detection**: three identical text responses in a row end the cycle.
- **Tool-loop detection**: the same call three times in a row, or the same result three times among the latest ones, draws a correction, and a second time a forced reflection (`cycle.tool_loop_threshold`). Checking on a background job that is still running is exempt: its output is expected to look the same. Repeated checks that do not wait get a line in the result suggesting `wait` instead, after 3, 6, 12, … of them.
- **The success check**: `cycle.success_check` names a command (a test suite, a build) that must exit 0 before the model may end a cycle. The model sees it in the system prompt; when it stops, the harness runs it, and a failure turns the stop back with a correction, three times at most. It is also the signal the escalation policy below reads. Off unless set; see the [config reference](config-reference.md#verification-gates).
- **The claim guard**: with `cycle.claim_trace_max_blocks` above 0, a final message that says the tests were run or a commit was made is checked against the session's tool trace, and an unsupported claim is turned back. `/setup` offers it for coding projects.
- **Hallucination guards**: fabricated file-read messages are stripped and a correction injected. Malformed tool-call JSON (a truncated string, an unbalanced brace or quote, a trailing comma, single quotes) is repaired with `json-repair` first, then salvaged heuristically for the token-leakage shapes a generic repairer does not know; a repair is logged at WARNING with the head of the raw arguments.
- **Tool recovery**: recoverable tool errors (e.g. bad line numbers) are retried with corrected parameters via a lightweight LLM call.
- **Replies that hit the limit**: `context.max_tokens` is where a reply starts. On a llama.cpp or OpenAI-compatible server each request asks for that much, or for what the server's context has free if that is less. A reply cut off with nothing usable in it (a tool call cut in half, or thinking that filled it) is asked for once more with a higher limit, up to 32,768 tokens, if the context has room and the reply can finish within the 10-minute cap on one reply; the higher limit then stays for the session. If that is cut off too, or there is no room, the model is asked to work in smaller pieces, with a size, and you are told what the limit was. A half-written call is never run.
- **Context overflow handling**: three consecutive HTTP 500s are treated as context overflow; the agent trims history and retries.

## Long-running commands

`exec_command` runs a command in the foreground for 10 seconds; one still going after that is detached into a background session (pass `background=true` to detach at once, `background=false` to wait out the timeout). Three things make a long run (a full test suite, a build) cheap to supervise:

- **One call waits for it.** Calling `exec_command` with only the `session_id` and `wait=<seconds>` blocks until the process exits (or the wait runs out) and returns its exit code and output, so a three-minute run costs one call rather than a sleep-and-poll loop. A double-Escape interrupts the wait, not the process.
- **Its complete output is on disk.** Every background or detached command streams everything it prints to `.agent/exec/<session>-<time>.log` in the agent's home; the result names the path. When the tool result has since been compressed or truncated in the conversation, the file is still there to grep. The newest 30 logs are kept.
- **The result stays readable.** The exit code and output of a finished command remain available from later polls of the same session until the next command runs in it.
- **A busy session is never overwritten.** A command that goes to the background while its session still runs an earlier one gets a session of its own (the result says so), so both jobs keep their own output, exit code and log; a quick foreground command in a busy session runs as before.
- **Its exit arrives by itself.** A detached or background command is a *source* on the event bus: when it exits, one line with its exit code and output tail is queued for the model, like a monitor's output, so the common case needs no poll at all (`preferences.session_events`).

## Commands that need sudo

Commands run without access to your terminal, so nothing they start can read the keyboard behind the input box. When one calls `sudo` and a password is needed, the input box steps aside (a half-typed line is kept) for a masked prompt:

```
A command the agent is running needs your password for sudo.
  sudo call: sudo apt-get install -y ripgrep
  part of:   ./setup.sh
  folder:    /home/me/project
Only sudo gets it; the model never sees it. To refuse: Enter on an empty line, or Ctrl-C.
[sudo] password for me:
```

- The command's timeout stops while you are being asked. No answer in 5 minutes counts as a refusal, and the model is told which it was.
- The prompt answers only a running `sudo`, checked by process, so a command cannot open it for itself and read what you type. It is still your decision whether to run what it shows.
- sudo normally remembers a password per terminal for some minutes. These commands have no terminal, so each command asks again (several `sudo` calls inside one command ask once), and a `sudo -v` you ran beforehand does not count. `NOPASSWD` rules work as usual.
- Other programs that ask on the terminal (an `ssh` password or key passphrase, `git` over https) fail with their own message instead of asking. Use an ssh agent or a credential helper.
- Monitors, subagents and runs with nobody at a terminal cannot ask; their `sudo` fails at once. Turn the prompt off with `interactive.sudo_prompt: false`.

## The event bus: sources, `wait` and the gate

Every request carries the whole context, so the bill for an always-on agent is set by how many times the model is woken. Two habits drive that number up: a monitor that wakes the model for every line of a noisy stream, and a long job checked by repeated polls that mostly find nothing. The bus (`monitor_bus.py`) addresses both without making any call blocking that was not before.

- **Sources.** Everything the agent is tracking is a source on one bus: a monitor (a command on an interval, or a file watched with `monitor path=…`), a detached or background `exec_command` session, a `subagent` started with `background=true`. A finished session or subagent queues one item by itself, and a session the model polled to completion takes its item back, so nothing is told twice. A background subagent is killed when this process exits, so a cycle should `wait` for it before ending.
- **Stream monitors.** `monitor stream=true` starts the command once and leaves it running: each line it prints is delivered as it is printed, with no poll delay. Use it for a follower of an event stream or a log, where a 2 second poll is too slow; use a poll for a check that should run now and then, and `path=` for a log some other job writes. The command must print whole lines and flush each one (`python -u`, `stdbuf -oL`; the child gets `PYTHONUNBUFFERED=1`). A line after a quiet spell goes at once; while lines keep arriving, at most one item is delivered per `interval_seconds` (default 1, minimum 0.2), and lines past the 4,000 character cap are counted and dropped. A command that exits is restarted after a delay that doubles from 1 second to 60. After five short runs in a row the agent is told once, with the exit code and the end of standard error, and once more when the command stays up. That notice does not pass through the gate. Stopping the monitor, or the agent exiting or restarting, kills the command and what it started; an agent that is killed outright leaves the command to die at its next line. Everything else is a monitor's: the prefix, the gate, `wait`, `persist`. POSIX only.
- **`wait`.** Fan-out stays non-blocking; `wait` is the fan-in. It blocks inside the tool call, so no request is open, until anything tracked produces an item, or the sources in `any_of` do, or every source in `all_of` has finished (a barrier). It returns everything that is ready, not just the first thing, and ends with what is still running so the model is reminded of its other threads before it blocks again. A wake that matched a gated source's `bypass` pattern ends a wait that named other sources too (`any_of` or `all_of`): the pattern is the operator's own "must be seen now", so the wait says which source it was and what is still running. A wake the judge decided on does not; it is carried along when the listed source fires. Typed input interrupts it (the line is kept for the loop; a pending `/command` makes it return at once and say so, since that line runs only when the turn ends); esc·esc cancels it. A `-a` run can wait an hour for one request's worth of tokens.
- **The gate** (`gate.py`, on when `preferences.gate.enabled` is true). A source may carry a *brief*, prose the model writes saying what is worth a wake (`monitor brief=…`, or the `gate` tool for any source). Output from a gated source is judged by the summary model first (one short completion, thinking off): "wake" comes through now; "hold" is kept, with a one-line summary, and never dropped. Held items arrive as one digest when the source next wakes, when the agent wakes for any other reason (the digest rides along), when the oldest passes `digest_after_s`, or when the held buffer fills; the raw text is in `.agent/gate/<source>.log`, and every verdict, wakes included, is one line in `.agent/gate/<source>.verdicts.log` (`verdict_log`), so a brief that wakes the agent for nothing shows there as plainly as one that holds too much. `bypass` and `quiet` are regexes checked before any model call. A judge that fails, times out or answers nonsense wakes: the gate fails open. Each verdict is a `gate.verdict` log line (the `bypass` and `quiet` ones too, with `ms=0`) and a `gate` telemetry event. `preferences.gate.enabled` is the master switch, read at startup: off, nothing is judged or held and a saved brief is inert; on, nothing is judged either until a source carries a brief, so the switch itself costs no model calls. Finished-job items and `wait` do not depend on it.

## Escalation: when the advisor is consulted

When an [`advisor`](config-reference.md#advisor) endpoint is configured, three signals can route to it, all through one policy:

- **gate**: the success check has blocked repeatedly, meaning the model declared itself done while it was wrong. This *suggests* escalation.
- **stall**: the model repeated a failing action *and* ignored a prior redirect. Auto-invokes.
- **grind**: most of the turn budget is spent and the success check is still failing: distinct plausible actions until wall-clock, without converging. Auto-invokes.

`stall` and `grind` are the cases where a stuck model never cleanly declares done, so the gate never sees them. Escalation is deliberately biased toward *not* firing — a false escalation spends minutes of a slow model's latency for nothing — and is capped by `max_calls_per_task`.

Two modes exist: **advisor** (default) is one bounded question and one answer, with the fast model keeping the loop; **takeover**, where the advisor drives a sub-loop, is reserved for a narrow class the fast model has repeatedly failed, because every turn of it pays the slow model's latency.

On the AI Commons backend the main model first steps its reasoning effort up once before the advisor path runs; see [AI Commons](aicommons.md#models-and-effort).

## Code layout

```
agent.py              # Main loop, streaming, context management, checkpointing
llm_backend.py        # Backends: llamacpp, aicommons, foundry, bedrock
anthropic_wire.py     # Anthropic Messages <-> OpenAI chat wire conversion
bedrock_api.py        # Legacy Bedrock published-bot API
bedrock_store.py      # Credential keystore with health checks
cli_bedrock.py        # `agent.py bedrock|aicommons add/list/retest` subcommands
cc_gateway.py         # Anthropic /v1/messages gateway for Claude Code (agent.py -cc)
setup_wizard.py       # /setup
agent_scaffold.py     # /agent
wizard_ui.py          # Radio lists and checkboxes for the wizards
commands.py           # Slash-command dispatcher
sudo_prompt.py        # The masked sudo password prompt; runs commands without the terminal
skills.py             # Skills: SKILL.md discovery, the catalog line, the picker (see "Skills")
lead.py               # `@file` references, identity files and the lead of a trimmed window
context_window.py     # The window a request carries, and the token accounting behind it
checkpoint.py         # The checkpoint `-c` resumes from, and the .agent/ directories
memory_pressure.py    # The RSS watermark and the spill of oversized tool output
summarize.py          # The summary of what left the window: the prompt, the worker thread, the idle watcher
tool_args.py          # Tool arguments the model got wrong: sanitize, repair, leaked control tokens
cicd_gates.py         # The CICD loop's gates (merge, PR, push, compile) and the phase state they guard
agent_config.py       # The config: defaults, the file load and merge, the backends registry, the role setters
job.py                # The `--job` file: schema, prompt, env allowlist, acceptance re-run
system_prompt.py      # The per-turn lines, the static/dynamic split, the runtime note
live_input.py         # The always-live prompt thread and the terminal borrow
restart_state.py      # The state behind /restart and the restart tool
tui.py                # prompt_toolkit front end
activity.py           # What the loop is doing right now, for the F2 status key
chat_view.py          # The chat view: one readable line per step (F5 switches to the details)
message_view.py       # The F4 view: the agent's last message over the whole screen
transcript.py         # Session record, reprinted on terminal resize
callbacks.py, ui.py   # UI callback interface and shared components
theme.py, spinner.py  # Colors and spinner
paint.py              # Highlighting of file contents, search hits, diffs, tool lines and markdown
cancel.py             # Double-escape cancel handler
escalation_policy.py  # When to consult the advisor
phase_engine.py       # Phase machine for scaffolded agents
recall_index.py       # A full-text index of the agent's own stores (recall)
monitor_bus.py        # The event bus: monitors, sessions and subagents as sources; wait
gate.py               # The cheap judge in front of a gated source, and its digests
token_utils.py        # Token counting (tokenizer or char estimate)
tool_recovery.py      # Auto-recovery from recoverable tool errors
telemetry.py          # Opt-in OTLP telemetry
circling.py           # the same files read again after each summary, nothing written: says so
step_trace.py         # /telemetry steps on: every step on the receiver, and a reader for it
alias_setup.py        # The `agent` shell alias
tools/
  file.py             # read / write / edit / insert / append / delete / list
  exec_command.py     # Shell execution with background sessions
  search_files.py     # Grep-like search with glob and case controls
  find_symbol.py      # AST-aware Python symbol lookup
  read_pdf.py         # PDF text extraction
  web_fetch.py        # URL -> markdown, saved to disk with an inline preview
  browser_check.py    # Headless Chromium page check with console capture
  think.py            # Deep-reasoning call on demand
  task_tracker.py     # Persistent task list
  goal.py             # Durable multi-cycle goals
  subagent.py         # Run a task in a child agent
  consult_advisor.py  # Ask the advisor model
  monitor.py          # Arm and stop background monitors (command, stream or watched file, brief)
  wait.py             # Block until a tracked job, subagent or monitor has something
  recall.py           # Search the agent's own stores (opt-in: recall.sources)
  gate.py             # Set what a source may wake the model for (preferences.gate)
  end_cycle.py        # Signal a clean end of cycle (opt-in: preferences.end_cycle_tool)
  sleep.py            # Pause execution
  tool_search.py      # Find and load the deferred and hidden tools (see "Lazy tools")
.agent/               # Runtime files (created on first run, gitignored)
  config.json         # Written by /setup
  state/              # Checkpoint, tasks, cycle counter, web_fetch cache
  history/            # Per-session logs
```

Agent-specific tools in `.agent/tools/` under your working directory are auto-discovered and registered on startup.

### Lazy tools

Every tool is registered (`tools.MAP_FN`, `tools.DEFINITIONS`), but the model's request carries only the **core** tier's schemas (`tools.tools`). The **deferred** tools are named in one static line of the system prompt and the **hidden** ones not at all; the core tool `tool_search` finds them by keywords or name and asks for them to be loaded. The agent loop appends the asked-for schemas to the session's tool list once per turn (`_apply_tool_loads`), so a load costs one cache miss, not one per call, and loaded tools stay for the session and survive a `-c` resume through the checkpoint. A tool called from memory that is not in the list runs at once when its arguments fit (and is loaded), otherwise it answers with its schema; a name from another harness (`bash`, `grep`) is resolved to the tool it means. Tiers come from the tool module (`_tier`), the shipped defaults (`tools.DEFAULT_CORE`) and the `tools` block of the config; `docs/config-reference.md` has the keys.

A tool function receives its arguments and nothing else. The one supported way for a tool to act on the running harness is `tools.RUNTIME`, a small registry agent.py fills at startup: `get_model(role)`, `set_model(role, model)` (what `/model` does, persisted), `models(role)` (the configured switchable models), `get_effort(role)` and `set_effort(role, effort)` (what `/effort` does). The shipped `switch_model` tool is built on it and exists only when `preferences.switchable_models` names models. Under another harness the registry is empty and such a tool answers with an error.

### Skills

A skill is an instruction file for one kind of task, discovered from `.agent/skills/NAME/SKILL.md`, `.claude/skills/NAME/SKILL.md` (Claude Code's layout) and the `skills` block of the config (`skills.py`). Where a tool is a schema at the front of the cached prefix, so that loading one mid-session is a miss over the whole context, a skill is text in a message: `tool_search skill:NAME` answers with its body as the tool result, append-only, cached from the next request on, and it leaves the window by trimming like anything else. A free-text `tool_search` whose words match a skill's `keywords` answers with that skill the same way and loads no tool: a keyword is the operator saying "this skill, asked like this", and the tools that also matched are named for a `select:` load. The system prompt carries one static catalog line naming the skills beside the tool catalog; `/skill NAME` loads one from the keyboard as part of the next user turn; the loaded set is re-derived from the window each turn (`skills.sync_loaded`), so a skill that was trimmed away can be loaded again, and the summarizer is told to mention it. An optional picker (`skills.pick`) puts the summary model in front of the catalog: before the first request it reads the user's own words and loads what applies above a confidence threshold, or suggests it in the runtime note below that; at `"always"` it also judges later messages on a worker thread, fail-open like the gate. `docs/config-reference.md#skills` has the keys and the log lines.
