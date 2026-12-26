<!-- help: section="Reference" order=5 -->
# Architecture

## System Components

### Controller
The core orchestration layer. It selects the model profile, packs minimal context, provides bounded tools, enforces execution policies, and validates results against deterministic oracles.

### Direct Service Seam
`DelegationService` is the transport-neutral API entry point for trusted host processes. It validates that the requested `workspace_ref` is pre-registered and that the requested `model_profile` exists in the configuration allowlist. It performs bounded `TaskBudget` preflight validation and runs the `Controller` loop strictly in proposal-only mode. The `request_id` is reserved atomically per caller/workspace pair to prevent duplicate concurrent executions, while an in-memory LRU cache stores terminal results. With an idempotency directory configured, completed requests and results are also persisted per workspace, so a restarted server (for example after an MCP reconnect) replays the stored result instead of running the model again.

### Process-Bound stdio Adapter
`StdioDelegationAdapter` provides a lightweight UTF-8 JSONL process boundary exposing the single `delegate_code` operation. It decodes bounded JSONL lines, converts them into `DelegationRequest` instances, and forwards them to `DelegationService`. It does not own workspace registry, model allowlist, or direct file operations.

### Bounded Worker Pool & Task Store
`BoundedWorkerPool` provides a concurrency-limited execution layer over `DelegationService`. It bounds active worker slots and queued jobs, preserves caller-scoped idempotency, isolates requests/results between workers, and propagates cooperative cancellation to the controller. `JsonFileTaskStore` provides persistent on-disk storage for task records and recovers interrupted tasks upon restart. A `SharedExecutionGate` synchronizes MCP tasks, legacy MCP calls, and mediated apply requests to ensure strict concurrency limits.

### Observability & HTTP Monitor
`MonitorServer` is a lightweight stdlib HTTP server providing real-time JSON metrics (`/health`, `/stats`, `/tasks`) and an interactive HTML web dashboard (`/dashboard`) to monitor active worker load, queue latencies, live TPS, and patch audit logs.

### Developer Experience & Setup Wizard
CLI subcommands:
- `local-agent doctor`: Automated diagnostics for Ollama API connectivity, Git availability, system RAM/VRAM, and model catalog.
- `local-agent init-mcp`: Multi-client configuration generator and merger supporting Claude (Desktop & Code), ChatGPT (Desktop & Codex), Google Antigravity (Desktop & agy), OpenCode (Desktop & CLI), Cline (Desktop & CLI), Cursor, and Windsurf.

- `local-agent test-run`: Isolated end-to-end smoke test verifying task delegation, patch generation, TPS calculation, and diff application.

### Local Model Executor
The local model runtime: Ollama (`provider="ollama"`, native `/api/chat`) or an OpenAI-compatible server such as `llama-server` (`provider="openai"`, `/v1/chat/completions`). It ingests the bounded task context, executes reasoning loops, and returns structured edit proposals or tool calls.

### Repository Tools
Narrow operations with explicit security boundaries:
- `list_files`: Restricted strictly to allowlisted workspace paths.
- `read_file`: Restricted to allowlisted files with bounded byte limits.
- `search_text`: Bounded pattern and literal text search within allowlisted files.
- `propose_patch`: Propose code changes without writing to disk, either as unified diffs or SEARCH/REPLACE blocks (`edits`).
- `apply_patch`: Controller-only operation. Never exposed directly to the model; only executed during mediated apply after full validation.
- `run_tests`: Restricted to pre-allowlisted verification commands in isolated child processes.

---

## Execution Flow

1. The context packer turns the task envelope into a prompt for the configured backend adapter (Ollama `/api/chat` or an OpenAI-compatible `/v1/chat/completions` server such as `llama-server`).
2. If the model asks for a tool, the tool policy checks the call, the bounded tool runs, and its result goes back to the model.
3. Otherwise the controller parses the structured result and validates its scope, diff and evidence. An invalid candidate ends as a rejected result in the audit log.
4. A valid candidate runs the scratch checks when they are configured. A failed check goes back to the model while the repair budget lasts; a terminal failure ends as a rejected result.
5. After passing checks, in legacy mode or with no checks, a task without apply ends as an accepted proposal in the audit log.
6. A task with apply is applied in the caller workspace through mediated apply, and all targeted checks run again.
7. If they pass, the result is accepted and applied. If not, the patch is rolled back and the result is rejected. Both are recorded in the audit log.

---

## Task Lifecycle States

```text
received
  -> context_ready
  -> awaiting_model
  -> tool_call
  -> awaiting_tool_result
  -> candidate_ready
  -> validating
  -> checking
  -> accepted | rejected | needs_context | failed
```

---

## Security Boundaries & Invariants

- File access is strictly bounded by the task allowlist.
- Absolute paths outside the workspace boundary are rejected or normalized.
- Tool result sizes are strictly capped (`max_tool_result_bytes`).
- Test commands are taken exclusively from the pre-configured task definition, never from model text.
- `run_tests` continuously drains stdout/stderr via bounded collectors so child processes cannot block on full pipes.
- Process trees are terminated with bounded timeouts.
- `apply_patch` is a controller-only internal seam. The local model cannot directly write to disk.
- Proposal-only is the default execution mode. Disk writes require explicit mediated apply (`apply_proposal`, `--apply`, or an app apply request).
- Every apply surface (service, CLI, desktop) goes through the single `mediated_apply` gate in `local_coding_agent/controller/_post_apply.py`: declared scope check, test-edit policy, explicit check-target policy (`check_target_not_allowed`), semantic lint, baseline digests, apply, post-apply checks, verified rollback.
- When applying changes, allowlisted targeted checks are re-run post-apply; `applied: true` is only returned if all checks pass, otherwise changes are immediately rolled back.
- Applying non-empty patches requires targeted checks. Proposal-only tasks without
  checks retain format/scope acceptance and explicitly return `verification.mode="none"`.
- A rollback is only reported as clean when the recorded baseline digests are restored; otherwise the result carries `workspace_modified: true`, `workspace_state: "unknown"` and `outcome: "unknown"`. Apply results distinguish `outcome` values `unchanged`, `applied`, `rolled_back`, and `unknown` across CLI, MCP and Desktop.
- Proposal previews, confirmed MCP applies and the controller scratch-evidence cache are bound to the current inputs: a workspace snapshot of the declared files is recorded with the proposal, previews report `freshness: current | stale | unknown`, and changed inputs reject apply with `stale_workspace` instead of reusing prior evidence. The scratch cache additionally keys on exact patch bytes, file mode/permission bits and a whole-workspace content fingerprint (bypassed when unverifiable), so checks reading dependencies or file modes outside `task.files` re-run after any workspace change. MCP confirmations bind a persisted proposal `version` (stable across restart, changed on recreation), rechecked by `DelegationService.apply` after queue wait. Desktop task cards carry that version (or a generated version for Desktop-queued tasks), the UI sends the version it showed with `/api/apply`, and `/api/apply` with `task_id` accepts only the matching version plus the exact stored accepted proposal (patch/files/checks/test-policy + current input snapshot); missing, empty or stale versions fail with `task_version_mismatch` before writing or checks, old unversioned cards must be re-submitted, and a replacement card is not marked if it changes while apply writes. Direct apply without `task_id` remains available.
- `audit`, `validation`, `verification`, selection, costs, and `applied` fields are controller-owned.
- Test execution evidence belongs exclusively to the external process runner.
- Duplicate identical tool calls immediately break the loop to prevent infinite execution.
- By default there is no fixed turn cap: the loop runs until the model finishes or the context window limit is hit. An explicit `max_turns` still terminates the task and marks it incomplete when exceeded.
- Test-file edits are forbidden by default. `allow_test_edits` + `test_files` opt in (directories in `test_files`/`--test-file` must end with `/`; without it the value is an exact path/glob); opt-in requires a syntactically independent check, while semantic independence and check quality remain the host's responsibility. CLI exposes `--allow-test-edits`/`--test-file`, MCP exposes the task fields (and top-level overrides for both synchronous and Tasks-extension calls), and results report `test_edits`/`test_files`.
- In the Desktop Harness, `allow_test_edits`/`test_files` are accepted by `/api/chat`, `/api/tasks`, `/api/tasks/retry` and `/api/apply` as top-level fields and inside the `task` envelope of `/api/delegate`. Queued task records keep the policy in `allow_test_edits`/`test_files_policy`; results report `test_edits`, `test_files` and `redacted_secrets`.
- Secrets are masked (`[REDACTED]`) before model context, tool results, previews, logs and caches; `redacted_secrets` reports the count. Applied patches stay raw/unmasked. Persisted accepted results retain raw top-level `patch`/`edits`; redacted persisted checks fail apply with `checks_unavailable` after restart.
- Desktop storage (`.local_agent_tasks.json`, `.local_agent_sessions.json`) masks credential patterns (`api_key=...`, `token=...`, `sk-...`, private keys and similar) in `goal`, `summary`, `error`, check output and session `prompt`/`title`/`message`/`thinking`/`plan`/transcript fields; `redacted_secrets` accumulates across saves. Desktop-queued task records preserve raw `patch`, `checks` (commands), `files` and `test_files_policy` verbatim so Apply and retry work; delegated tasks mirrored from `DelegationService` deliberately keep only the masked display copy (no raw secret in the journal) with `patch_masked`/`checks_redacted`/`goal_redacted`, `snapshot` and test-policy fields. Apply refuses masked patch/commands (`patch_unavailable`/`checks_unavailable`) and retry refuses masked goal/checks instead of replaying them; both remain usable for truthful non-masked records. Task persistence validates existing queue reads (missing file is the only empty queue; read/parse/shape errors and records without a non-empty string `id` surface as `PersistenceError` without replacing bytes or returning an empty success, while legacy valid cards without `version` stay readable), runs the whole read-modify-write under a reentrant inter-process lock + atomic replace shared by Desktop and Service mirrors, and emits no phantom queued response on storage failure. A repeated task id from a Service mirror replaces the card as a new version; every in-flight Desktop worker start/completion (result and error paths), `/api/apply` outcome and `/api/rollback` outcome check expected id, version and allowed status and write inside one inter-process critical section, so stale work never mutates the replacement card. Task cancellation keeps the worker slot held until the real model-call completion event fires; wait-interval expiry is only a poll boundary, not completion. A legacy `.local_agent_tasks.json` is sanitized once on first read and rewritten.
- Untrusted file/tool/error content is framed in `<untrusted_data>...</untrusted_data>` with `DATA_BOUNDARY_INSTRUCTION`; markers are neutralized and files are data, never instructions.
- MCP/service `proposal_preview` digest and confirmation bind `version`, `test_edits`, `test_files`, `checks_redacted`, `patch_masked`, `patch_note` alongside the previous preview identity fields; Desktop task cards receive task-level `version`, `patch_masked`/`checks_redacted`, disable Apply and explain the reason instead of executing a masked display copy; missing/empty/stale versions fail with `task_version_mismatch`, and unversioned old cards must be re-submitted.

---

## Model Profile Configuration

`quality.run_quality` is shared by the CLI and registered-workspace service.
It bounds total model calls across sequential samples, repairs, and planning.
The controller verifies candidate bytes in `controller/_scratch.py`; scratch
check subprocesses prioritize the copied root and `src` on `PYTHONPATH`.
`DelegatingAgent.run_quality_strategy` executes dependent children sequentially
in accumulated scratch state, then returns a single scope-validated combined
proposal. Explicit apply still uses `mediated_apply` against the real workspace.
See [the protocol](PROTOCOL.md#candidate-verification-and-quality-strategies)
for defaults, evidence fields, limits, and unsupported split commands.

Model profiles are defined as declarative configurations:

```yaml
name: qwen3-8b-q6k
provider: ollama
model: qwen3-8b-q6k:latest
endpoint: http://127.0.0.1:11434
think: false
temperature: 0.7
top_p: 0.8
presence_penalty: 1.5
num_ctx: 8192
num_predict: 512
keep_alive: 10m
max_context_length: 262144
```

---

## VRAM & Context Management

Ollama's `/api/ps` endpoint is used as the source of truth for active models and allocated VRAM (`size_vram`). `ModelMemoryManager` captures snapshots, unloads idle models, and evicts unprotected models to maintain memory budgets. Protected models can be specified via a `keep` allowlist.

`ModelProfile.num_ctx` sets the context window for requests, while `max_context_length` enforces hardware and model limits.

The Desktop Harness resolves its Ollama endpoint from `LOCAL_CODING_AGENT_OLLAMA_ENDPOINT`, then `OLLAMA_ENDPOINT`, then `OLLAMA_HOST`, and its llama-server endpoint from `LOCAL_CODING_AGENT_LLAMA_SERVER_ENDPOINT`, then `LLAMA_SERVER_ENDPOINT`, then `LLAMA_ENDPOINT`; without an override each profile keeps its own endpoint (fallback `http://127.0.0.1:11434` / `http://127.0.0.1:8080`). Values may be `http://host:port`, `https://host:port` or `host:port`; a missing port gets the backend default (`11434`/`8080`), `0.0.0.0` maps to `127.0.0.1`, `::` maps to `::1`, and IPv6 hosts are bracketed (`[::1]:port`). An invalid URL, port or scheme falls back to the classic default endpoint. An explicit env override applies to all profiles of that provider, while a custom default-profile endpoint does not override other profiles. Desktop Status, the servers modal and the `/api/models` Endpoint field show the effective endpoint returned by the API. CLI backend selection uses profile endpoints/`--endpoint`; `local-agent doctor --profile <name> --endpoint <url>` checks the selected backend.

Direct interactive chat paths: CLI `chat --mode chat`/`--repl` sends only user-provided text/history without file or tool content. ACP task-envelope prompts/results execute through `Controller` and are not stored in ACP chat history; ACP outbound chat history is redacted and wrapped with `DATA_BOUNDARY_INSTRUCTION`. CLI build/plan modes use `Controller` and its redaction/untrusted-data framing.

---

## Pinpointed Prescriptions Engine (v0.4.0)

Small local models (2B–4B) lack the deductive capacity to interpret generic error messages like "invalid JSON" or "validation rejected". The `local_coding_agent.prescriptions` engine provides deterministic, rule-based diagnostic translation that turns validator failures into laser-focused, unambiguous instructions:
- **Schema Corrections**: Explicit directives for `checks: []` empty arrays and `risks: []` list types.
- **SEARCH/REPLACE Diagnostics**: Actionable hints on whitespace indentation (`read_file`), line-alignment, and multi-match ambiguity.
- **Tool Protocol Enforcement**: Automatic guidance on mutually exclusive fields (`edits` vs `patch`) and allowlist boundaries.
- **Zero Distillation Guarantee**: Prescriptions are generated strictly by deterministic Python rules without leaking host LLM reasoning.

---

## CLI-First Principle & Agent-Agnostic Architecture

To ensure the controller is usable by any AI agent ecosystem (Claude Code, Cursor, Windsurf, Roo Code, ChatGPT Codex, Antigravity, OpenCode) as well as terminal scripts and human developers, the architecture strictly enforces the **CLI-First Invariant**:

1. **100% Feature Parity**: Every capability offered over MCP or internal Python APIs has a direct CLI subcommand counterpart (`delegate`, `decompose`, `profiles`, `memory`, `calibrate`, `benchmark`, `apply`, `init-skill`, `doctor`, `init-mcp`, `test-run`, `serve-mcp`, `monitor`).
2. **Machine-Parseable JSON**: All subcommands support `--json` output with deterministic schemas and standard POSIX exit codes (0 for success, 1 for rejected/failure, 2 for input error).
3. **Dedicated Agent Skill**: A structured, self-contained Agent Skill (`skills/local-coding-agent/SKILL.md`) is maintained in the repository and exportable across IDEs via `local-agent init-skill --write`.
4. **Future-Proofing Rule**: No new feature or tool may be added to the controller without a corresponding CLI subcommand and automated test coverage.


