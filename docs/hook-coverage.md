# Harness hook coverage

Research date: 2026-10-11. Counts describe installer registrations,
not features proven live in each installed harness version.

| Harness / first-party reference | Before | This change |
|---|---|---|
| [Claude Code](https://code.claude.com/docs/en/hooks) | 11 events | 31: adds permissions/denials, notifications, API failure stops, setup, instructions, prompt expansion, display chunks, tool batches, task/team events, config/workspace changes, model switches and MCP elicitation |
| [Codex](https://learn.chatgpt.com/docs/hooks) | 6 events | 12: session end, pre/post compaction, subagent start/stop and interruption; SessionStart also matches compact |
| [Cursor](https://cursor.com/docs/hooks) | 15 events | 21: preCompact, Tab file read/edit, afterAgentResponse, afterAgentThought and workspaceOpen |
| [Gemini CLI](https://geminicli.com/docs/hooks/reference/) | 8 events, incorrect turn mapping | 11: BeforeToolSelection, Notification and PreCompress; BeforeAgent/AfterAgent define the turn, model callbacks remain observations |
| [Copilot CLI/cloud](https://docs.github.com/en/copilot/reference/hooks-reference) | 6 repo events; native payload event name missing | 14 events with explicit CLI event arguments, normalized toolArgs/toolResult, and user-level CLI installation |
| [Windsurf / Cascade](https://docs.devin.ai/desktop/cascade/hooks) | 15 Cursor names in settings.json | 11 native events in hooks.json; nested tool_info plus trajectory/execution IDs normalized |
| [OpenCode](https://opencode.ai/docs/plugins/) | 8 callbacks | 11: session.compacted, permission.asked and permission.replied; fixes idle/error session IDs and message.updated metadata |
| [Antigravity](https://antigravity.google/docs/hooks) | Manual adapter | 6 native events: SessionStart, PreToolUse, PostToolUse, PreInvocation, PostInvocation and Stop; compatible-runner parsing remains available |

OpenCode's session and message payloads were cross-checked against its
[published SDK types](https://github.com/anomalyco/opencode-sdk-go/blob/main/event.go).
The bridge retains event/session metadata when a bus callback lacks message text;
it does not pretend to capture complete conversations from `message.updated`.
Permission reply fields follow the [current event schema](https://github.com/anomalyco/opencode/blob/dev/packages/schema/src/v1/permission.ts);
the bridge also accepts the older SDK's `permissionID` / `response` spelling.

Session idle closes a generation while preserving the persistent conversation.
The session root closes on an observed `session.deleted` event in the runtime
that hosts the plugin, or through the documented idle-maintenance fallback.

## Antigravity native hooks

Register Antigravity with `otel-hook setup --agent antigravity`. Global registration
uses `~/.gemini/config/hooks.json`; project registration uses `.agents/hooks.json`
with `--no-global`. Setup merges an `opentelemetry-hooks` group and preserves
other groups. Tool hooks match all tools without changing the harness's permission
policy.

Native `toolCall.id`, `toolCall.name` and `toolCall.args` identify tool operations;
`PostToolUse.result` supplies the result when present. `PreInvocation` and
`PostInvocation` observe model invocations without splitting the generation.
A `Stop` with `fullyIdle: false` keeps the generation and pending tools open;
the final idle `Stop` closes the generation. Invocation callbacks remain observations; usage is emitted only when
provided by the harness.

The native contract has no `SessionEnd` callback. Root sessions use the configured
idle-maintenance fallback on a later eligible callback, with
`o11y.timing.basis=maintenance_timeout` and an inferred missing end. No native
session-end callback is invented. Legacy `Before*` / `After*` compatible-runner
mappings remain separate from this native contract.

## Cursor native export and hooks

Typed `Subagent` tool results can link an exact native child session ID to its
launching tool. A successful foreground result can close the reconstructed
child invocation with inferred boundaries. Background launch acknowledgments
establish ownership; completion requires a terminal observation or idle
maintenance. Already committed child traces keep their identities and use
delegation links when the relationship arrives later.

[Cursor Enterprise export](https://cursor.com/docs/enterprise/opentelemetry-export)
provides metrics and logs alongside our hook traces. It is configured separately;
this package does not ingest it or enable its content-export settings.

The [wire reference](https://cursor.com/docs/enterprise/opentelemetry-export/wire)
defines these integration boundaries:

- Native logs have no trace/span IDs. Compare `cursor.conversation.id` with our
  `gen_ai.conversation.id` for the same conversation; validate with paired live
  records before relying on this join. Do not equate request IDs with generation IDs.
- `cursor.hook.execution_complete` reports hook duration and outcome, including
  failures/timeouts. It can help detect failures before our process exports.
- Native request logs carry token counts; estimated cost can receive billing
  corrections linked by `cursor.usage_event.id`.
- Dedupe native logs using `cursor.event.id`. Metrics are delta sums, lack session
  IDs and have at-most-once delivery. Avoid adding native and hook tool counts.

These are downstream integration inputs, not new callback registrations. Keep
native-source provenance separate from `o11y.client.telemetry_source=hook`.

## Coverage recheck

The linked command-hook references were rechecked on 2026-10-12: Cursor 21/21,
Codex 12/12, Gemini 11/11 and Copilot 14/14 event names are registered. Claude
registers 31/33 and Cascade 11/12, with the exclusions below. Event-name coverage
does not guarantee every field or execution surface is supported.

OpenCode is a selected bridge, not full event-bus coverage. It now observes
permission replies as well as requests. `session.status`, `session.updated`,
`session.diff`, message-part/removal events, command, watcher, installation, LSP,
server and TUI events remain outside this bridge. Adding them needs a concrete
telemetry use case and payload/privacy contracts; `shell.env` mutates execution
environment and is not an observation callback.

Cursor cloud agents expose fewer callbacks than desktop: local user hooks are
unavailable, and hooks begin only after the environment becomes writable.
Cloud lifecycle, dedicated MCP, Tab and workspace callbacks have documented
restrictions; self-hosted workers have separate session-boundary behavior.
See [Cursor cloud hook coverage](https://cursor.com/docs/hooks#cloud-agent-support).

The recheck also corrected Cursor permission response schemas (including Tab
reads) and removed an incorrect seconds-to-milliseconds conversion for MCP
durations. Earlier exported durations are not rewritten.

## Intentional limits

- Claude `WorktreeCreate` takes over worktree creation; automatic telemetry setup must not register it. `FileChanged` requires a deliberate file-watcher scope and is also omitted. Permission hooks observe requests without returning approval decisions.
- Windsurf's transcript callback is understood but not registered: enabling it makes the harness write full transcripts independently of this package's content setting. The ordinary response callback supplies the turn end. The legacy `.windsurf/hooks.json` path remains compatible; an existing active `.devin/hooks.json` takes precedence.
- Gemini model callbacks can repeat within a turn or per streaming chunk. Canonical events retain model identity and callback occurrence rather than nested `llm_request` messages or `llm_response` chunks. Permitted original payloads in optional logs follow the capture policy; usage attributes require supplied accounting facts.
- Copilot's cloud agent cannot fire every interactive CLI event. Registering the full CLI vocabulary does not imply cloud notifications or interactive permission prompts.
- Codex SessionEnd and Interrupt have a three-second maximum. They skip maintenance, bound SDK export waits within a shared two-second budget, and disable SDK exit-time shutdown waits. Remote export uses background processors even when `IDE_OTEL_DISABLE_BATCH=true`. Failed or timed-out trace batches remain for retry; logs are best effort. Large batches or slow local I/O can still exceed the harness deadline.
- Claude tool-batch inputs/results retain identity, lengths and hashes by default. Content previews and compaction text require an explicit `capture.mode` and follow path selection, exclusions and masking. Retired content flags do not enable capture. Previously buffered content is not retroactively scrubbed.
- Content facts retain hashes and lengths by default; explicit content capture follows the capture policy. MessageDisplay records chunk facts and preserves message ID/index/final metadata without replacing rendered text.

## Upgrading existing installations

These changes correct registrations and event meaning; they do not introduce a timed
removal of compatibility interfaces. Install the updated package, then rerun setup
in the scope where the old hooks were installed.

| Harness | Previous behavior | Migration |
|---|---|---|
| Windsurf | Cursor-style event names written to `settings.json` | Run `otel-hook setup --agent windsurf` (add `--no-global` for project scope). Setup writes native events to `hooks.json`; it does **not** remove entries from the old `settings.json`. Review that file and remove only obsolete `otel-hook` registrations, preserving other settings. Legacy compatible-runner payload aliases remain accepted. |
| Gemini CLI | Model callbacks opened/closed turns; agent callbacks appeared as subagents | Rerun Gemini setup for added events. Update queries that relied on those old mappings: `BeforeAgent` / `AfterAgent` now delimit turns and model callbacks remain observations. Historical telemetry is not rewritten; Antigravity retains its separate compatibility mapping. |
| Copilot | CLI setup was repository-only; native payloads could lack event identity | Use `otel-hook setup --agent copilot --no-global` to upgrade repository hooks, or omit `--no-global` for user-level CLI hooks. Setup adds `--copilot --event <name>`. `bash setup.sh --copilot` and direct Python `otel_hooks.cli.setup_copilot()` calls retain their repository default. |
| Codex | No end/interruption registrations; SessionStart matcher omitted compaction | Rerun Codex setup. Managed legacy matchers migrate while unrelated commands remain intact; SessionEnd and Interrupt use three-second timeouts. Stale-session cleanup remains a fallback. |
| OpenCode | Errors closed the session; idle/message callbacks read incorrect payload fields | Rerun OpenCode setup to replace the installed plugin. Update queries expecting every error to imply SessionEnd; recoverable errors now emit ErrorOccurred. |

Registration options are separate from the [semantic schema](semantic-conventions.md).
Schema 3 changes emitted fields and operation names without a compatibility mode.
Update consumers to standard GenAI fields and project-owned `o11y.*` metadata.
Use structured capture settings for content selection; retired content switches
do not restore capture or older telemetry names.

## Validation and rollout

`tests/test_current_hooks.py` covers native payloads, setup upgrades, generation boundaries,
content gates and passive responses. `tests/opencode.test.ts` executes native plugin callbacks
with a mocked transport, including failure isolation. Existing tests cover the branch's ABI,
bounded export and response-size fixes. These are contract tests, not live harness certification.

Reinstall the package from this checkout, then rerun setup for each desired harness to
update registrations. Setup preserves unrelated commands and settings. A package reinstall
alone does not install newly added hooks or replace an already installed OpenCode plugin.
Contract tests and local-file replay do not verify remote exporter delivery or
shutdown timing when a collector is unavailable.
