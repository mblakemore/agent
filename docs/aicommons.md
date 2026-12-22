# AI Commons backend

The agent can use the UCSB AI Commons gateway for the main model, the summary model, the advisor, or all of them. The gateway serves the Anthropic Messages API (`/v1/messages`) in front of Bedrock, so this backend gets native tool calling, streaming text, extended thinking and prompt caching. Backend kind: `aicommons` (aliases `ucsb`, `ai-commons`).

This replaces the legacy `bedrock` kind, which talks to a published bot's `/conversation` API and has none of those. The legacy kind still works and is documented in [Bedrock backend](bedrock.md).

## Quick start

```bash
export AICOMMONS_BASE_URL="https://<stage>.execute-api.us-west-2.amazonaws.com/v1"
export AICOMMONS_API_KEY="<key>"
python agent.py --backend-main aicommons --backend-summary aicommons "your task"
```

On the command line, without a configured model, the defaults are `claude-v5.5-sonnet` for main and `claude-v5.5-haiku` for summary. `--model` picks another main model and `--effort` sets its reasoning effort (`low`, `medium`, `high`, `xhigh`, `max`).

## Credentials

Resolved in this order:

1. The role's own block in `backends` (`base_url`, `api_key`).
2. The shared `aicommons` block at the top of `.agent/config.json`.
3. `AICOMMONS_BASE_URL` and `AICOMMONS_API_KEY`.
4. The keystore: the first `up` entry whose `api` is `messages`.

The keystore is the same file as the legacy backend's (`~/.config/agent/bedrock_creds.json`). Each entry carries an `api` field, and the two kinds never pick each other's entries.

```bash
python agent.py aicommons add --name ucsb --url "$AICOMMONS_BASE_URL" --key "$AICOMMONS_API_KEY"
python agent.py aicommons list
python agent.py aicommons retest --all
```

`add` and `retest` probe `GET /v1/models`. A 403 there usually means the key's group does not have Messages API access.

`/setup` offers "UCSB AI Commons" as a choice and writes the same configuration. It lists the models the gateway serves (`GET /v1/models`, which is free), leaving out aliases such as the OpenAI names mapped onto other models. Models the agent has a price and context table for come first, newest version first. The summary role uses the same model unless you pick a separate one.

## Config

```json
{
  "aicommons": {
    "base_url": "https://<stage>.execute-api.us-west-2.amazonaws.com/v1",
    "api_key": "<key>",
    "model_catalog": "/path/to/model_catalog.json"
  },
  "backends": {
    "main":    { "kind": "aicommons", "model": "claude-v5.5-opus",  "effort": "high" },
    "summary": { "kind": "aicommons", "model": "claude-v5.5-haiku" }
  },
  "advisor":  { "kind": "aicommons", "model": "claude-v5.5-opus" },
  "subagent": { "model": "claude-v5.5-sonnet", "effort": "medium" }
}
```

Keys in the shared `aicommons` block apply to every role, and a role's own `aicommons` block overrides them.

| Key | Default | Meaning |
| --- | --- | --- |
| `thinking` | `adaptive` | `off` omits thinking. Effort is ignored without it. |
| `effort` | main `high`, summary `low`, advisor `max` | Sent as `output_config.effort`. |
| `max_context_tokens` | 200000 | Context the agent fills before it summarizes. A cost and latency cap; the models take 1M. |
| `max_request_bytes` | 5500000 | Requests over this are not sent: attached images are detached first (all but the newest, then that one), then bulk tool results are spilled and old messages dropped. The gateway's Lambda limit is 6 MB. |
| `quota_poll_seconds` | 300 | How often `/v1/token-usage` is polled. |
| `model_catalog` | none | The gateway's `model_catalog.json`, for the output limit and thinking support of models the built-in table lacks. Also `AICOMMONS_MODEL_CATALOG`. |

`ctx_size` in the `context` block still caps the window when it is set lower.

## Models and effort

The agent keeps a small table of what each Claude model on the gateway accepts: its context window, its output limit and whether it takes thinking. A model outside the table is driven with a 128k window, an 8,192-token output limit and no thinking, unless `model_catalog` supplies its limits.

`max_tokens` is sized to what the model can stream inside the agent's 600-second response wall (about 21,600 tokens), never above the model's own limit.

When the escalation policy fires (the success check keeps failing, or the run is stuck or grinding), the main backend first steps its effort up once, for example `high` to `xhigh`. It stays on the same model, so the cache and the stored thinking survive. The advisor path still runs after that.

The model can be switched while the session runs, from the keyboard (`/model main NAME`) or by the model itself through the `switch_model` tool once `preferences.switchable_models` names the models it may choose. The backend's limits and thinking support are re-derived, the history is kept (thinking blocks another model produced are left off the wire, not rejected), the role's effort stays as configured (`/effort` changes it, persisted as `llm.effort` / `summary.effort`), and the first request to the new model pays a cold cache once, logged as `cache.miss reason=model-switch`; the lifetime record is per model, so that miss teaches it nothing. The window (`ctx_size`) is not re-derived.

Subagents inherit the parent's `--backend-*` choices. `subagent.model` and `subagent.effort` give them a cheaper tier, since each one starts with a cold cache anyway.

Thinking text is not shown in the terminal. It is written to the session log at DEBUG. Signed thinking blocks are kept on tool-calling turns and sent back, as the API requires.

## Prompt caching

The gateway caches at the end of the last message, so a turn reads from cache only when the previous request is an exact prefix of this one. On this backend the agent keeps its requests that way:

- The per-turn runtime note (clock, phase checkpoint, nudges, wind-down) is stored in history, not sent as a throwaway trailing message.
- The context window keeps its oldest message in place while everything fits. When it overflows, it drops to about 60% in one step, so there is one cache miss per eviction instead of one per turn. Each eviction re-writes the lead (identity files and summary) and the kept window behind it, so evictions should follow the token budget: when `context.max_context_messages` is at its default (30), it is scaled to the detected window at startup (about one message per 480 tokens; 416 for 200k). Measured before this on a 200k window: the 30-message cap evicted every seven turns or so at 10–20% of the token budget, 118 evictions in one run, each with a summary call.
- `end_cycle` (when opted in with `preferences.end_cycle_tool`) is in the tool list from the first turn. Adding a tool mid-run changes the start of every request, which is why lazy tools (`tool_search`, `docs/config-reference.md` "tools") are added to the list at most once per turn, stay for the session, and are preloaded from the task text before the first request when it names them. A miss from a load shows as `reason=tools` in the cache log.
- The working directory is in the runtime note, not the system prompt, so runs that start within a few minutes of each other share the cached system prompt and tools.
- Nothing inside the window is rewritten, with one deliberate exception: the message that holds the lead files is refreshed in place when a lead file is re-read and has changed (`cache.miss reason=lead-reread`, once per change). The compression of repeated tool results only touches messages that have already been evicted, and only with the local head-and-tail form; it is gated on the pressure of the window that is sent, not of the whole stored history.
- A trimmed window always starts with the files the run was given (`@AGENT.md` / `@CLAUDE.md`), with the summary once one exists. That lead message changes only when a summary lands in it, or when a lead file is referenced again with `@` and re-read from disk (a reference to some other file leaves the lead alone). The re-read also replaces the copy in the history message that first attached the file, so an untrimmed window never carries two copies; when the file changed, that is one miss over the history, paid once. On an eviction the summary of what left the window is generated synchronously and folded into the same request, so the eviction and its summary share one miss; before that (measured 2026-11-02 on kimi) the summary was harvested two turns later as a second, larger miss, since only the system prompt ahead of the lead still hit. A summary that was already running when the eviction came is still harvested later, as `reason=summary-harvest`.

Measured on a real eight-turn coding task: from the second turn on, 94–98% of each request was read from cache, and 83–86% over the whole session. A 2.5-hour session on an earlier build missed on 225 of 310 requests because the compression pass rewrote the window; that is what the two rules above pin.

Every call logs an `aicommons.cache role=… read=… write=… uncached=… hit_pct=…` line. A request that reads less than half of its prompt from cache also logs `cache.miss turn=… reason=…`, where the reason is `first` (nothing to hit yet: the process's first request), `collapse` (see Idle gaps below), `eviction`, `summary-harvest`, `idle` (the gap since the previous request outlived the cache's recorded lifetime), `model-switch` (the previous request went to another model), `provider`, `history-rewrite` or `unknown`. `provider` means the previous request was resent unchanged as the head of this one, so the miss happened on the server side (a cold replica, an evicted cache or a usage report without the cached count); it is not the agent's doing. `history-rewrite` and `unknown` should not appear: both mean the prefix changed, and the line then adds `changed=msg I/N role=… head=…` (or `changed=tools`) naming the first message that differs from the previous request. The lead message of a trimmed window (identity file plus progress summary) is byte-stable between evictions on a caching backend: the CICD phase checkpoint, which changes on every commit and file edit, rides in the per-turn runtime note instead. Stored thinking blocks are sent back for every assistant turn in the window, every request: these models keep prior turns' thinking in the cached prefix, so a turn that loses its thinking block between two requests is a rewrite. The session ends with an `aicommons.session` line that has the totals and the quota as of the last poll (no request is made on exit). `cache_read` and `cache_write` are also recorded as telemetry token kinds.

## Idle gaps

Cached input is billed at about a twentieth of uncached input on this gateway (measured 2026-10-31 on kimi: cached input weighs about 1 per token against the monthly allowance, uncached input and output about 21). So the expensive request of an interactive session is the first one after a pause long enough for the cache to expire: it re-sends the whole window uncached. On a day of 1443 requests, 17 such wakes were about a third of the uncached input.

Three things limit that cost. All of them read one record.

- **The lifetime record.** How long a prefix stays cached is learned per backend kind and model from the requests the agent sends anyway: the longest idle gap after which an unchanged prefix still hit, and the shortest after which it missed. It is kept in `.agent/state/cache_lifetimes.json` and survives restarts. Until a model has evidence of its own it is seeded with five minutes for Claude models (the documented lifetime) and twenty-five for kimi (measured). A miss inside the proven lifetime is the provider's and teaches nothing; a hit beyond a recorded miss retires that miss. Each change logs `cache.lifetime <kind:model> gap=… hit|miss alive>=… dead=…`.
- **The keepalive.** While the agent waits for input, the last request is re-sent unchanged with a one-token output limit at `cache_keepalive` fractions of the proven lifetime, so the next real request extends a live prefix. Every `cache_keepalive_probe_every`-th keepalive waits a fifth longer than proven, which is how the record learns that a cache lives longer than its seed; a recorded death bounds that stretch except now and then, so one provider miss cannot pin the lifetime for good. Keepalives stop at `cache_keepalive_max_idle_s` of idling, when the model is switched, after two misses in a row (the server is not keeping the prefix) or on an error. Each one logs `cache.keepalive N gap=… read=… uncached=… hit|MISS`; the backend's own `aicommons.cache` line appears for it too, so a count of those includes keepalives.
- **The collapse.** When a request follows a gap that outlived the recorded lifetime anyway (past the idle cap, or after a restart), the prefix is dead whatever it holds, so the window is rebuilt to `cache_collapse_frac` of the budget behind a summary generated synchronously before sending, instead of re-sending everything and harvesting a summary a turn later. The miss is logged as `reason=collapse`; a window already under one and a half times the collapsed size is sent as is. What the collapse evicts is in the summary and still on disk in the checkpoint.

## Quota

On a caching backend every eviction summarises what left the window, however few messages that is, since messages leave only by eviction (synchronously, inside the evicting request; see above). The monthly allowance is shared by every key in the account. The agent polls `GET /v1/token-usage` at startup and every five minutes. The gateway reserves the estimated prompt plus `max_tokens` up front and refuses a request whose reservation does not fit what is left, so when that would happen `max_tokens` shrinks to fit. With less than 1,024 tokens of room the agent stops before sending, with the reset time in the message. When the gateway refuses anyway (its own estimate is weighted by the model's multiplier), the agent stops with a notice that says how much is left this month, how much the request would reserve, whether lowering `max_tokens` can help at all (it cannot when the conversation alone exceeds what is left), and the ways out: wait for the reset, switch to a model with a lower multiplier with `/model`, or start a new session. A fallback backend on the same allowance is not tried.

The agent does not price calls or cap daily spend.

## Errors

| Gateway response | What the agent does |
| --- | --- |
| Input too long, 413 | Context overflow: summarize and retry with less. |
| 401, 403 | Configuration error: exit 15. |
| 429 with the allowance exhausted or `x-should-retry: false` | Budget exceeded: fail over if another backend on a different allowance is configured, else stop with the allowance notice (exit 15). |
| Other 429, 5xx, 529, connection errors | Retried by the SDK, then failover. |
| 504 | The existing gateway-timeout recovery: ask the model for smaller steps. |
| `refusal` | Not nudged and not stored: exit 15 with `refusal` in the detail. |

A response cut off by `max_tokens` or the wall in the middle of a tool call does not run that call. The model is told the call was cut off and to split the work.

## Claude Code

`-cc` still works against this backend, but it is not needed. The gateway speaks the Messages API, so Claude Code can use it directly:

```bash
ANTHROPIC_BASE_URL="$AICOMMONS_BASE_URL" ANTHROPIC_API_KEY="$AICOMMONS_API_KEY" claude
```

## Checking a gateway

`scripts/aicommons_probe.py` runs the plan's eleven P0 probes against a live gateway (streaming, tools, thinking, caching, usage, errors). Probe 7 sends an oversized request and needs `--overflow`.

```bash
AICOMMONS_BASE_URL=… AICOMMONS_API_KEY=… python scripts/aicommons_probe.py
```
