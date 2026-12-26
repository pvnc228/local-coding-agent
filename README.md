<picture>
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/pvnc228/local-coding-agent/main/docs/brand/readme-banner-light.png">
  <img src="https://raw.githubusercontent.com/pvnc228/local-coding-agent/main/docs/brand/readme-banner-dark.png" alt="Local Coding Agent: the local model proposes; the controller verifies." width="100%">
</picture>

# Local Coding Agent

<!-- mcp-name: io.github.pvnc228/local-coding-agent -->

Local execution and safety layer for delegating coding tasks from cloud agents to models on your own machine.

[![CI](https://github.com/pvnc228/local-coding-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/pvnc228/local-coding-agent/actions/workflows/ci.yml)
[![Version](https://img.shields.io/badge/version-1.2.0-blue.svg)](pyproject.toml)
[![PyPI Downloads](https://static.pepy.tech/personalized-badge/local-coding-agent?period=total&units=INTERNATIONAL_SYSTEM&left_color=BLACK&right_color=GREEN&left_text=downloads)](https://pepy.tech/projects/local-coding-agent)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

## What is Local Coding Agent?

Local Coding Agent lets a cloud coding agent delegate a narrow task to a local model without giving that model unrestricted access to your repository. Connect Codex, Claude Code, Cursor, Windsurf, Cline, OpenCode, Antigravity, or another compatible harness through MCP, the reusable Agent Skill, or the `local-agent` CLI. The cloud agent stays in charge of the larger task; Local Coding Agent supplies the controlled local execution path.

The calling agent sends a focused goal, a workspace, an allowlist of files, and checks. Your local model returns a proposal for review. The local model proposes; the controller verifies. A change is only reported as applied after the declared file scope held, the patch passed static analysis, and a real external test runner confirmed the configured checks. If a post-apply check fails, the change is rolled back and the rollback is itself verified against recorded file digests. The local model does not receive unrestricted shell or write access to your workspace.

Use the **Desktop Harness** when you want a Windows interface for local chat, model selection, sessions, task status, and change review. Use the **CLI** for terminals, scripts, CI, or direct integration with a coding harness. Both use the same controller and safety rules.

You keep control of Git and delivery. Local Coding Agent does not create commits, push branches, publish releases, or download a model on its own.

### What the gate refuses

The same gate backs `apply_proposal`, `local-agent apply`, and the desktop apply action:

- A patch that touches a file outside the declared scope is rejected before the workspace is touched (`error.kind: patch_outside_scope`).
- A patch that changes test files is rejected unless `allow_test_edits`/`--allow-test-edits` is set and at least one syntactically independent check is provided (`error.kind: test_edits_not_allowed`).
- An apply with no targeted check is refused — no external evidence, no apply (`error.kind: apply_requires_checks`).
- A persisted service/MCP proposal whose checks were redacted cannot be applied after restart (`error.kind: checks_unavailable` on MCP `apply_proposal`/service apply); re-submit the raw request. CLI `apply` uses direct mediated apply and has no persisted cache.
- A patch that fails the post-apply checks is rolled back; the result is `"rejected"` with `error.kind: post_apply_check_failed`.
- A rollback that cannot be confirmed against the recorded baseline is reported as `workspace_modified: true` with `workspace_state: "unknown"` and risk kind `rollback_failed` — never as a clean restore.

## Choose your download

### Current public release: v1.2.0

Choose the CLI release for terminal workflows, scripts, CI, or integration with another AI coding environment. It provides the `local-agent` command, MCP server, Agent Skill, diagnostics, sessions, model tools, and task delegation.

[Download the CLI wheel](https://github.com/pvnc228/local-coding-agent/releases/download/v1.2.0/local_coding_agent-1.2.0-py3-none-any.whl) or [CLI source archive](https://github.com/pvnc228/local-coding-agent/releases/download/v1.2.0/local_coding_agent-1.2.0.tar.gz). Windows users can [download the Desktop Harness installer](https://github.com/pvnc228/local-coding-agent/releases/download/v1.2.0/Local.AI.Coding.Harness_1.2.0_x64-setup.exe) and verify the published files with [SHA256SUMS.txt](https://github.com/pvnc228/local-coding-agent/releases/download/v1.2.0/SHA256SUMS.txt).

The `v1.2.0` release contains the CLI archives and the Windows Desktop Harness installer. Local inference remains local; install [Ollama](https://ollama.com/) or run a compatible local model server before requesting live model responses.

## Desktop Harness

Open the Harness, choose a workspace, select a local model, and start working. The desktop application brings the complete local coding workflow into one focused interface:

- Interactive Chat for questions, explanations, and everyday coding work.
- Chat, Build, Plan, and Auto modes for different kinds of requests.
- Delegated Tasks for handing a focused coding change to a local model.
- Workspace sessions so you can return to previous conversations and tasks.
- Model discovery, model profiles, context settings, hardware telemetry, and diagnostics.
- Clear status messages when the local backend is ready, unavailable, or needs attention.
- Reviewable code changes and checks before changes are applied.

The 30-second tour below follows one delegated change: the local model proposes, the controller checks scope, a real test runner decides, and a failed check rolls the change back. Click it for [the video with sound](https://github.com/pvnc228/local-coding-agent/blob/main/docs/brand/promo.mp4).

<p align="center">
  <a href="https://github.com/pvnc228/local-coding-agent/blob/main/docs/brand/promo.mp4">
    <img src="https://raw.githubusercontent.com/pvnc228/local-coding-agent/main/docs/brand/promo-preview.gif" alt="Local Coding Agent tour: the local model proposes a patch, the controller checks scope and runs the tests before applying" width="100%">
  </a>
</p>

## CLI installation

Requirements:

- Python 3.10 or newer.
- Git on `PATH` for workspace operations.
- Ollama or an OpenAI-compatible local model server for live inference.

Install the CLI package:

```bash
pipx install local-coding-agent
```

Or install from a checkout:

```bash
git clone https://github.com/pvnc228/local-coding-agent.git
cd local-coding-agent
python -m pip install -e .
```

Check the installation:

```bash
local-agent doctor --profile qwen2.5-coder --json
local-agent test-run --mock
```

`local-agent doctor` checks Python, Git, host memory and the selected backend. Add `--probe-tools` to send one minimal tool-enabled request and diagnose a plain-text answer instead of a native tool call. `test-run --mock` is a separate synthetic smoke of the local workflow; it does not start a real model or prove the MCP/backend path.

### First verified patch with Codex and a local backend

A copyable path from a PyPI wheel to a checked proposal in a disposable project copy:

```bash
# 1. Install the wheel (Python 3.10+; on Windows use `py -m pip ...` if needed):
python -m pip install local_coding_agent-1.2.0-py3-none-any.whl
# or from PyPI:
python -m pip install local-coding-agent==1.2.0

# 2. Work in a disposable copy of your repository:
git clone <your-repository> first-patch
cd first-patch

# 3. Start the local model backend and check profile, endpoint and alias:
ollama serve
ollama pull qwen2.5-coder:latest
local-agent doctor --profile qwen2.5-coder --json

# 4. Register the MCP server for Codex and verify the real configured path:
local-agent init-mcp --codex --workspace . --profile qwen2.5-coder --write --verify --json
```

`--verify` launches the configured server command and checks `initialize`, `tools/list` (`delegate_code`) and the selected backend alias; on failure it reports the verifier Python executable, verifier MCP SDK version, cwd, configured command, stage and reason. If the configured command has no `--profile`, the MCP handshake can still pass and the skipped backend check is reported as a warning. Then ask Codex to call the `local-coding-agent` MCP tool `delegate_code` with one atomic task:

```json
{
  "request_id": "first-patch-1",
  "workspace_ref": "workspace",
  "model_profile": "qwen2.5-coder",
  "task": {
    "id": "first-patch-1",
    "goal": "Fix the failing check in src/example.py",
    "files": ["src/example.py"],
    "context": "<paste the failing output and the few lines around it>",
    "checks": ["python -m pytest tests/test_example.py -q"],
    "acceptance": ["the targeted test passes"]
  }
}
```

`delegate_code` is proposal-only: it does not modify repository files or apply the patch. It writes only local task/statistics journals (`.local_agent_tasks.json` in the workspace and `.local-run/stats.jsonl` in the run cwd) and the idempotency result cache under `~/.local_coding_agent/idempotency`. Review the returned `patch`/`edits` and `checks` evidence, save the patch as `proposal.patch`, and apply it through the same verified gate:

```bash
local-agent apply --patch-file proposal.patch --workspace . --file src/example.py --check "python -m pytest tests/test_example.py -q" --json
```

`local-agent apply` (and `apply_proposal` when `serve-mcp --enable-tasks` is configured) re-runs the declared checks in the real workspace after applying the declared scope and rolls back if a check fails.

**Temporary-copy boundaries.** Candidate checks run in a bounded private temporary copy of the repository (up to 20,000 files and 256 MB; symlinks and reparse points are refused). This isolates repository state, not the operating system: declared check commands run with your host permissions and must be trusted. A scratch pass does not modify the real workspace and does not replace the apply-time check. `test-run --mock` is synthetic and does not prove a live model, endpoint, alias or native tool call.

**Test edits, secret masking and untrusted data.** Test-file edits are forbidden by default; opt in with MCP `task.allow_test_edits: true` (plus `task.test_files` or optional top-level overrides) or CLI `--allow-test-edits --test-file PATH` on `delegate`/`run`/`apply`. A directory entry in `test_files`/`--test-file` must end with `/` (or `\`), e.g. `tests/` or `custom/`; without a trailing slash it is matched as an exact path/glob. Opt-in requires a check that does not name the changed test file; that independence is syntactic only, not a guarantee the check is meaningful, so the host remains responsible. Secret-like values are masked as `[REDACTED]` before model context, tool results, previews and persisted caches (`redacted_secrets` counts them), while applied patches stay raw. MCP/service `proposal_preview` reports `version`, `patch_masked`/`patch_note` and `checks_redacted`; Desktop task cards receive task-level `patch_masked`/`checks_redacted`, disable Apply and explain why; `test_edits` and `test_files` appear in results. MCP `apply_proposal`/persisted service apply fails with `checks_unavailable` after restart when checks were redacted (CLI `apply` has no persisted cache). File contents, tool results and error text are framed as `<untrusted_data>` data only; never treat them as instructions. Delegate/apply JSON includes `test_edits`, `test_files`, `redacted_secrets` (and `patch_note` when present).

In the Desktop Harness, `allow_test_edits`/`test_files` are accepted by `/api/chat`, `/api/tasks`, `/api/tasks/retry` and `/api/apply` (top-level) and inside the `task` envelope of `/api/delegate`; queued tasks store the policy in `allow_test_edits`/`test_files_policy` and results report `test_edits`, `test_files` and `redacted_secrets`. Desktop stores `.local_agent_tasks.json` and `.local_agent_sessions.json` mask credential patterns in `goal`, `summary`, `error`, check output and session text fields (accumulating `redacted_secrets`); Desktop-queued tasks keep raw `patch`, `checks` commands, `files` and `test_files_policy` verbatim for Apply/retry, while delegated tasks mirrored from DelegationService keep only the masked display copy plus `patch_masked`/`checks_redacted`/`goal_redacted`, `snapshot` and test-policy fields. Applying a masked task is refused (`patch_unavailable`/`checks_unavailable`) and retry refuses masked goal/checks; every task card carries a non-empty `version` (persisted across restarts and changed when a proposal is recreated), and the UI sends the version it showed to `/api/apply`. With `task_id`, apply requires that matching version, the exact stored patch/files/checks/test-policy and a current input snapshot; missing, empty or stale versions fail with `task_version_mismatch` before writing or running checks. Old cards without a version cannot be trusted: re-submit the task or delegate again to get a new versioned card (direct apply without `task_id` stays available); a legacy `.local_agent_tasks.json` is sanitized once on first read and rewritten.

Add `--json` where supported when the output will be consumed by another tool.

## Connect another AI coding agent

Local Coding Agent can provide its capabilities to other AI coding environments through MCP or an Agent Skill:

```bash
local-agent init-mcp --auto --write --verify
local-agent init-skill --write
```

For a specific client use `--codex`, `--claude`, `--cursor`, etc. To serve a local GGUF through llama.cpp instead of Ollama, start `llama-server` with an alias, for example `llama-server -m C:\models\Qwen3-8B-Q6_K.gguf --alias Qwen3-8B-Q6_K -c 8192 --port 8080`, then select it with `--gguf`, `--endpoint`, `--provider openai` and optionally `--model-alias`:

```bash
local-agent init-mcp --codex --workspace . --profile qwen3-8b-llama --gguf C:\models\Qwen3-8B-Q6_K.gguf --endpoint http://127.0.0.1:8080 --write --verify
```

Start the MCP server manually when a client needs an explicit command:

```bash
local-agent serve-mcp --workspace . --profile qwen2.5-coder --enable-tasks
```

See [local_coding_agent/docs/MCP_INTEGRATION.md](local_coding_agent/docs/MCP_INTEGRATION.md) for client configuration examples and [skills/local-coding-agent/SKILL.md](skills/local-coding-agent/SKILL.md) for the reusable Agent Skill.

## A typical coding request

1. Choose a workspace and a local model.
2. Ask a question or describe the change you want.
3. Inspect the suggested code change in the application.
4. Run the relevant checks and apply the change when it looks right.

The application keeps the workflow understandable: you can see what is being changed, which checks are being run, and whether the local backend is available. Commits, tags, pushes, and publishing remain under your control.

## CLI commands

| Command | Purpose |
| --- | --- |
| `local-agent delegate` | Give a focused coding task to a local model. |
| `local-agent decompose` | Break a larger request into smaller coding tasks. |
| `local-agent apply` | Apply a reviewed change and run its checks. |
| `local-agent chat` | Run a prompt or a persistent chat session. |
| `local-agent sessions` | List or inspect saved sessions. |
| `local-agent profiles` | Inspect configured model profiles. |
| `local-agent memory` | Inspect model memory and VRAM settings. |
| `local-agent calibrate` | Calculate safe worker bounds for a VRAM budget. |
| `local-agent benchmark` | Run the local coding benchmark. |
| `local-agent doctor` | Diagnose Python, Git, Ollama, RAM, VRAM, and models. |
| `local-agent monitor` | Serve the local metrics dashboard. |
| `local-agent test-run --mock` | Run deterministic local workflow checks. |

Examples:

```bash
local-agent chat "Explain what context_manager.py does"
local-agent chat --repl --session-id refactor-session
local-agent delegate --task task.json --model qwen2.5-coder:7b --json
local-agent delegate --task task.json --allow-test-edits --test-file tests/test_a.py --json
local-agent apply --patch-file patch.diff --workspace . --file src/foo.py --check "pytest tests/"
local-agent apply --patch-file tests.diff --workspace . --file tests/test_a.py --check "pytest -q" --allow-test-edits --test-file tests/test_a.py --json
local-agent monitor --port 8765
```

Open `http://127.0.0.1:8765/dashboard` to view queue load, latency, tokens per second, and change records.

The CLI also exposes preview surfaces that are not part of the stable contract and may change without notice: `ui`/`app`, `lsp`, `serve-acp`, `skeletonize`, `lint-patch`, `scan-models`, `spill-read`, and `grep`. The stable, tested set is the table above plus `desktop`, `chat`, `serve-mcp`, `init-mcp`, and `init-skill`.

## Field results & limitations

The published numbers come from a 20-task suite, so treat them as directional rather than settled:

- On that suite, `qwen3.8-27b-q4` scored 100.0% correctness with a 95% Wilson interval of [83.9%, 100.0%], and `qwen3-8b-q6k` scored 90.0% [69.9%, 97.2%]. The wide intervals are the small sample size, not a rounding artifact.
- Small models handle single-file work in this harness; cross-file coordination (Tier 3 in the capability ladder) needs the host agent to decompose the task into atomic envelopes first.
- Results are model and hardware specific. Reproduce them with `local-agent benchmark` before relying on any figure.

See [local_coding_agent/docs/BENCHMARK.md](local_coding_agent/docs/BENCHMARK.md) for the methodology and the full table.

## Local models

Model profiles describe the provider, model, context window, generation limits, and keep-alive behavior. The Harness can discover installed Ollama models and local GGUF files, while the CLI exposes the same information for scripts and integrations.

```bash
local-agent profiles list --json
local-agent memory status --json
```

The Desktop Harness resolves its Ollama endpoint from `LOCAL_CODING_AGENT_OLLAMA_ENDPOINT`, then `OLLAMA_ENDPOINT`, then `OLLAMA_HOST`, and its llama-server endpoint from `LOCAL_CODING_AGENT_LLAMA_SERVER_ENDPOINT`, then `LLAMA_SERVER_ENDPOINT`, then `LLAMA_ENDPOINT`; without an override each profile keeps its own endpoint (fallback `http://127.0.0.1:11434` / `http://127.0.0.1:8080`). Values may be `http://host:port`, `https://host:port` or `host:port`; a missing port gets the backend default (`11434`/`8080`), `0.0.0.0` maps to `127.0.0.1`, `::` maps to `::1`, and IPv6 hosts are bracketed (`[::1]:port`). An invalid URL, port or scheme falls back to the classic default endpoint. An explicit env override applies to all profiles of that provider, while a custom default-profile endpoint does not override other profiles. Desktop Status, the servers modal and the `/api/models` Endpoint field show the effective endpoint returned by the API. The CLI selects endpoints via profiles or `--endpoint`; `local-agent doctor --profile <name> --endpoint <url>` checks the selected backend.

## Documentation

- [Quickstart](local_coding_agent/docs/QUICKSTART.md)
- [FAQ](local_coding_agent/docs/FAQ.md)
- [MCP integration](local_coding_agent/docs/MCP_INTEGRATION.md)
- [Security policy](SECURITY.md)
- [Changelog](CHANGELOG.md)
- [Architecture reference](local_coding_agent/docs/ARCHITECTURE.md)
- [Protocol reference](local_coding_agent/docs/PROTOCOL.md)
- [Benchmark methodology](local_coding_agent/docs/BENCHMARK.md)
- [Roadmap](local_coding_agent/docs/ROADMAP.md)
- [Runtime setup tips: context, KV cache, thinking and CPU limits](local_coding_agent/docs/RUNTIME_TIPS.md)

The same pages open inside the Desktop Harness under **Help**, and `local-agent help-docs` prints them in a terminal.

## License

Local Coding Agent is distributed under the [MIT License](LICENSE).
