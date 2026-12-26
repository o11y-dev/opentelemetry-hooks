# Changelog

## Unreleased

### Fixed
- In streaming mode, ending one generation no longer cuts short tool spans in overlapping generations of the same session.

## 0.16.0 (2026-12-08)

### Added
- Current OTel cache-write and tool identity attributes, an explicit project total-token attribute, and a source-pinned Coralogix/OTel compatibility audit. Standard attributes require no custom extraction mappings; legacy telemetry names are removed.
- Jamf/Intune offline hash-locked deployment, explicit machine/user registration, SDK-independent detection, shared Claude managed telemetry configuration, enforced exporter policy and operator lifecycle documentation.
- Original observation/event timing, provider-aware inclusive token accounting, UTF-8 payload facts, capture-policy provenance, protected identity/usage mappings and shared canonical/recursive attribute budgets.
- Optional `logs.max_body_bytes` and bounded `batch.max_export_attempts` with retained policy-local quarantine records.
- Persisted replay identities, branch-local buffered boundaries, streaming generation/tool/subagent scopes and nanosecond native log correlation with failure severity.
- Enterprise upgrade/rollback guidance, explicit Reflect integration requirements, and security reporting and community support documentation.
- Span-only `capture.span_include` allowlist with normalized paths and wildcards, retaining canonical span attributes and full permitted JSON logs. Examples select legacy hook field groups; a Reflect example includes file-path mappings.
- Structured, unprefixed JSON settings with legacy `IDE_OTEL_*` compatibility; configurable metadata, selected-content and full hook capture across providers.
- Bounded lowercase recursive span attributes and extraction mappings; optional policy-filtered raw JSON log bodies with trace/span correlation with one record per emitted callback.
- Capture policy isolation for pending state, managed capture/log precedence, validation, and enterprise setup/configuration documentation.
- Document uv tool installation and upgrades, and support `setup.sh --reinstall --installer uv` while retaining the pipx default.
- SDK-independent parser package with a shared `BaseParser`, typed canonical events, a provider registry and separate provider modules. Existing adapter imports remain compatible.
- Native Windows installed-wheel CI covering parser contracts, UTF-8 input, local session capture and PowerShell/cmd command execution.

### Changed
- Separate callback preparation, lifecycle transitions, transactional state and SDK delivery behind explicit runtime services while preserving public parser and adapter interfaces.
- Create parsers and telemetry providers per runtime, with shared registration formats and atomic persistence helpers.
- Remove obsolete internal SDK and compatibility paths while preserving public parser interfaces, telemetry fields and registration behavior.
- Index buffered callback timing and terminal matches once per flush, preserving branch/matching semantics while avoiding quadratic scans on long generations. Rebuild the index on every flush/retry; unusual identity values retain the existing equality-based fallback.
- Adopt semantic schema 3 without backward aliases: reserve `gen_ai.*` for current OTel fields, move hook metadata to `o11y.*`, remove deprecated system/cache/total attributes, and name reconstructed tool/agent invocations with their semantic operation. Validate structured content against pinned upstream JSON schemas and propagate matching terminal failures to invocation spans.
- Use one capture pipeline for every configuration; metadata-only capture and disabled hook logs are the defaults.
- Remove separate MCP, shell, tool and conversation log emitters and duplicate tool/metadata flattening. Consumers must migrate old log queries and configure their own attribute mappings.
- Retire per-content and per-event log switches; capture mode and path selection govern content, while `logs.enabled` controls hook logs.

### Fixed
- Recognize Cursor `Task` delegation results alongside `Subagent` when the strict typed result contract matches; preserve native tool names and exact invocation ownership.
- Preserve valid IPv6 exporter addresses in delivery diagnostics while omitting credentials and rejecting malformed endpoints.
- Remove owned Windsurf and mixed Claude/Gemini registrations without losing unrelated hooks; preserve configuration permissions during updates.
- Acknowledge only accepted records from immutable export snapshots, retaining rejected records and newer state for retry.
- Preserve parent sampling and trace state across reconstructed callbacks, child sessions and delegation links.
- Retry ended sessions during bounded maintenance so resumed tool operations receive fresh scopes after recovery.
- Retain callbacks without session ownership across exporter failures, including stable identities, timestamps and isolated local files; report pending callback records in doctor.
- Link explicit Cursor Subagent result identities to child sessions, deliver completed child invocations with inferred boundaries, and preserve background work and committed trace identities.
- Preserve each operation's model attribution across later observations, nested work and export retries; leave unavailable identity absent.
- Handle equal Cursor session/generation IDs without lock collisions, correlate dedicated Shell callbacks with their generic invocation, and retain resolved model identity when Auto/default placeholders follow it.
- Support the optional OpenTelemetry logging bridge after SDK handler removal, preserving typed JSON bodies and nanosecond observation times.
- Preserve native subagent ownership, resumed-session observations and repeated terminal callbacks across lifecycle transitions; retain immutable retry identities and fence delivery acknowledgments against newer state.
- Correlate native Codex launches and Gemini tools without conflating concurrent invocations or truncating nested tool durations.
- Support current Antigravity hook registration, native payloads and passive responses, including tools that continue after a non-idle Stop.
- Restrict release uploads to validated default-branch source and matching tags; preserve repository branches during release.
- Deliver OpenCode callbacks through supported Bun Blob input redirection instead of the unsupported stdin method; keep payloads out of command arguments and hook output private.
- Correlate native Claude subagent starts with a single unclaimed open Agent launch, preserving its owning parent and generation across root completion. Keep explicit parents authoritative and leave ambiguous launches unmatched; retain only launch IDs and provenance in correlation state.
- Preserve native client identity before capture filtering removes provider evidence, so Claude MessageDisplay callbacks with shared turn IDs remain Claude in metadata-only and excluded-content capture without retaining transcript paths.
- Keep hook-generated streaming generation IDs separate from provider identity evidence so Claude and Gemini generation spans retain their client identity; preserve native Cursor wrappers and retry identities.
- Mask recognized assignments inside native tool-error text even when preceded by overlapping prose labels; advance the redaction policy revision to isolate earlier pending candidate queues, which remain preserved for review.
- Redact recognized credentials consistently in captured previews, recursive source attributes and JSON log bodies when masking is enabled, before truncation or persistence. Cover curl basic authentication, Authorization headers, sensitive assignments/structured fields and AWS/GitHub credentials. Preserve original observation hashes/sizes and valid correlation IDs; isolate old queues by redaction revision. Thanks to @sauravGit for the detailed investigation in #97.
- Preserve exact model/provider/tool/agent identities under preview limits and retain native Windsurf MCP and Gemini model attribution in metadata-only capture.
- Use the same effective model/provider for sampling, semantic attributes and inclusive usage accounting, including session/generation/configuration fallback. Suppress incomplete structured tool results after terminal merges.
- Retain asynchronous subagent scopes across root generation completion, honor nested parent-agent relationships and preserve scope IDs/timestamps across retries and SDK initialization failures. Distinguish observed session ends from maintenance timeouts.
- Retain OpenAI Responses cache/reasoning usage details and explicit provider aliases through default capture, and emit integer `gen_ai.request.top_k` values.
- Preserve Cursor subagent/parent relationship IDs, Claude elicitation IDs and failure duration, and OpenCode tool invocation IDs in canonical attributes.
- Detect PowerShell-only Copilot registrations in `doctor` and retry incomplete bootstrap installs until dependency provisioning succeeds.
- Use Windows application-data and virtual-environment paths, argv-based dependency bootstrapping, quoted executable paths, Claude exec-form hooks and Copilot PowerShell registrations.
- Recognize both Copilot shell fields during setup, diagnosis and removal, including user-level removal; mask Windows usernames when text masking is enabled.

## 0.15.0 (2026-10-12)

### Added
- Added OpenCode permission-reply observations and documented Cursor native-export coexistence and remaining hook coverage limits.
- Expanded current hook registration for Claude Code, Codex, Cursor, Gemini CLI and Copilot; added passive compaction and permission observations to the OpenCode bridge.
- Added Copilot CLI user-level setup, including `COPILOT_HOME`, and explicit event arguments for native callbacks without event names.
- Added privacy-safe response, reasoning, notification, task and streamed-message facts, plus event metadata for compaction and workspace changes.

### Changed
- Gemini agent callbacks now define user turns; model callbacks no longer create synthetic subagents or end a generation per response chunk.
- Windsurf setup now uses native Cascade events and `hooks.json`, normalizing trajectory/turn IDs and nested tool fields. Existing active Devin workspace hook configs are respected.
- Codex shutdown/interruption hooks use the documented three-second limit and skip stale-session maintenance. Claude API failures and Codex interruptions finalize the current generation.
- OpenCode session idle/error callbacks now use native `sessionID`; recoverable errors preserve session state. User-message metadata is read from `properties.info`.

### Fixed
- Sanitize Claude tool-batch inputs/results and compaction text before local buffering, honoring explicit content-capture gates.
- Bound Codex terminal-hook export waits and disable SDK exit-time waits; retain failed trace batches for retry without replaying traces for log-only failures.
- Return Cursor's required permission response for observer hooks, including Tab reads, and preserve native MCP durations in milliseconds without multiplying them by 1,000.
- Prevented a hook running under one Python ABI from importing compiled OpenTelemetry dependencies from a stale bootstrap venv created by another Python version.
- Bounded stale-session finalization per interactive hook invocation so an accumulated backlog cannot exhaust the agent's Stop-hook timeout.
- Compacted oversized buffered tool responses while preserving exact length and digest evidence, preventing large tool results from inflating pending hook state.

## 0.14.0 (2026-07-22)

### Added
- Added a canonical hook event model with provider adapters for Cursor, Windsurf, Claude, Codex, Gemini, Antigravity, Copilot, and OpenCode.
- Added span-first prompt, response, stop-message, error, and delegation facts with length and SHA-256 metadata by default and explicit content capture through `IDE_OTEL_CAPTURE_CONVERSATION_CONTENT`.
- Added stable session-backed subagent identities, parent relationships, delegation status, and trace links when valid source contexts are available.
- Added workspace, repository root, credential-free Git remote hashing, branch identity, hook schema/source provenance, and native trace/span identifiers.
- Added `otel-hook doctor` with human and JSON reports for registrations, privacy controls, exporter health, pending state, and sanitized delivery failures.
- Added sanitized provider contract fixtures and a capability manifest for every supported agent family.

### Changed
- Extended session-backed idempotency to prompts, errors, subagents, compaction, and permission callbacks while retaining bounded state and lifecycle cleanup.
- Made spans the authoritative conversation signal. Optional trace-correlated conversation logs require `IDE_OTEL_ENABLE_CONVERSATION_LOGS=true`.
- Decorated OTLP exporters with bounded delivery-health recording that excludes payloads, headers, credentials, and raw error messages.
- Split callback deduplication, tool/MCP correlation, and subagent FIFO correlation into focused session-backed services, and made the typed canonical contract privacy-safe before lifecycle processing.

### Fixed
- Prevented human-readable `otel-hook doctor` fallback reports from raising a second exception when diagnostics fail internally; both human and JSON modes now return sanitized error-type evidence.
- Prevented raw prompt, error, and delegation content from bypassing privacy gates through direct event attribute mappings.
- Preserved native and hook telemetry as distinct sources while linking valid native contexts instead of deduplicating them.
- Reserved generic trace fields for upstream parenting and required explicit native trace/span fields for native attributes and links.
- Prevented successful trace batches from replaying when only the optional log pipeline fails; doctor now reports failures from any enabled exporter signal.
- Preserved legitimate concurrent identical subagent starts while keeping provider-ID callbacks idempotent and correlating no-ID stops in FIFO order.
- Emitted correlated Cursor MCP lifecycle evidence as authoritative spans in streaming mode, including when logs are disabled, while retaining the stable generic tool ID.
- Normalized Cursor dedicated MCP durations from seconds to milliseconds and set real failure spans to OpenTelemetry `ERROR` while leaving intentional interrupts `UNSET`.
- Stopped inventing workspace identity from the hook process's current directory when an event provides no workspace or repository evidence.

## 0.13.6 (unreleased)

### Added
- Added explicit cross-agent MCP server/tool attributes for encoded Codex and Claude tool names and Cursor's `mcp_server_name` payloads.
- Added `telemetry.distro.name` and `telemetry.distro.version` hook provenance without changing agent service identity or version fields.
- Preserved OTel resource attributes in local JSON spans so installed hook provenance remains inspectable without an OTLP backend.

### Changed
- Encapsulated bounded tool deduplication and provider-specific invocation matching in a session-aware MCP correlator.
- Made session creation, callback deduplication, generic/dedicated Cursor MCP correlation, and pending-generation ownership session-scoped and atomic across hook processes.
- Made `Stop` flush only the current generation while preserving the session, and made `SessionEnd` or stale finalization flush every session-owned batch exactly once before cleanup.

### Fixed
- Prevented duplicate Cursor callbacks and dedicated MCP events from creating duplicate logical tool spans, while reusing the stable generic `tool_use_id` for correlated evidence.
- Correlated unambiguous Codex `PermissionRequest` callbacks with their open tool invocation and preserved Claude failure IDs and status.
- Prevented stale-session cleanup from deleting pending Codex batches before their generation and session spans can be exported.
- Suppressed duplicate generation `Stop` callbacks and preserved correlated Cursor MCP evidence in streaming mode without creating duplicate logical generic tool spans.
- Routed stale-finalized session roots to their own local JSON files instead of the cleanup trigger's `unscoped.jsonl` file.

## 0.13.5 (2026-05-25)

### Fixed
- Removed project-directory (`.cursor`/cwd) checks from agent-engine inference and consolidated engine detection paths to avoid weak, environment-dependent relabeling.

## 0.13.4 (2026-05-20)

### Fixed
- Preserved native Cursor client attribution for Cursor-style payloads when leaked Claude-specific hints would otherwise misclassify the event, while still recording any distinct wrapper via `gen_ai.client.wrapper`

## 0.13.3 (2026-05-19)

### Fixed
- Made passive Codex hooks stay silent for non-`Stop` events like `PostToolUse`, while keeping `Stop` on the minimal valid JSON response and suppressing the custom `local_spans` field in Codex stdout responses

## 0.13.2 (2026-05-18)

### Added
- Added Claude Code `PreCompact` and `PostCompact` hook registration, examples, docs, and tests

### Fixed
- Suppressed passive stdout for Codex `SessionStart` and `UserPromptSubmit` while preserving JSON stdout for events like `Stop`

## 0.13.1 (2026-05-18)

### Fixed
- Updated Codex setup to use the current `[features].hooks` flag and remove deprecated `codex_hooks` entries from existing configs

## 0.13.0 (2026-05-17)

### Added
- Added a supported-agent setup matrix to the README covering Cursor, Claude Code, Gemini CLI, GitHub Copilot, OpenCode, and compatible hook runners
- Added dedicated Gemini CLI setup documentation and clarified how Gemini model, tool, and agent lifecycle events map to canonical hook spans
- Added this changelog and release workflow helpers so GitHub releases use curated release notes from `CHANGELOG.md`

### Changed
- Switched release versioning from tag-derived `setuptools-scm` metadata to a checked-in `pyproject.toml` version managed by the release workflow
- Refreshed pip/pipx, source-checkout, config, and log path docs so package installs and copied-source installs are easier to distinguish
- Updated the pinned README install example and package metadata for the `0.13.0` release

### Fixed
- Included the OpenCode TypeScript example in package data and source distributions so documented examples are present in built artifacts
