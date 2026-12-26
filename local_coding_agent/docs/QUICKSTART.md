<!-- help: section="Getting started" order=1 -->
# Quickstart Guide

Get up and running with **Local Coding Agent** and make one verified proposal with a local model. The MCP SDK (`mcp==2.0.0`) is a core dependency; `[mcp]` is kept as a compatibility extra.

---

## 1. Prerequisites

- **Python 3.10+** (Python 3.10, 3.11, 3.12, or 3.13)
- **Git** (available in your system `PATH`)
- **Ollama** (`http://127.0.0.1:11434`) or a local OpenAI-compatible server such as `llama-server` (`http://127.0.0.1:8080`)

---

## 2. Install

Install the published PyPI wheel or the downloaded wheel file:

```bash
# From PyPI (with pipx):
pipx install local-coding-agent==1.2.0
# or with pip:
python -m pip install local-coding-agent==1.2.0

# From a downloaded wheel (for example local_coding_agent-1.2.0-py3-none-any.whl):
python -m pip install local_coding_agent-1.2.0-py3-none-any.whl
```

Or clone and install in development mode:

```bash
git clone https://github.com/pvnc228/local-coding-agent.git
cd local-coding-agent
python -m pip install -e .[mcp,dev]
```

---

## 3. Verify the Environment (`doctor`)

Check Python, Git, host memory, the selected backend, and the model alias:

```bash
local-agent doctor --profile qwen2.5-coder --json
```

For a llama.cpp/OpenAI-compatible profile, pass its endpoint or use the profile default:

```bash
local-agent doctor --profile gemma4-e4b-128k --endpoint http://127.0.0.1:8080 --json
```

Add `--probe-tools` to send one minimal tool-enabled request. The diagnostic classifies runtime, endpoint, alias, and a plain-text answer instead of a native tool call (`text_response_instead_of_tool_call`).

Output example (abridged):

```text
[OK]   Python Runtime: Python 3.12.0 (Windows / Linux / macOS)
[OK]   Git Executable: git version 2.47.1 (C:\Program Files\Git\cmd\git.exe)
[OK]   Backend Profile: qwen2.5-coder (ollama) at http://127.0.0.1:11434 (latency: 45ms, 4 models)
[OK]   Model Alias: qwen2.5-coder:latest is served by http://127.0.0.1:11434
```

---

## 4. Connect Your Editor / Codex (`init-mcp`)

Register the MCP server and verify the real configured path in one command:

```bash
local-agent init-mcp --auto --write --verify
# or a specific client:
local-agent init-mcp --codex --workspace . --profile qwen2.5-coder --write --verify --json
```

`--verify` launches the configured server command and checks `initialize`, `tools/list` (expects `delegate_code`), and the selected backend alias. It reports the verifier Python executable, verifier MCP SDK version, cwd, configured command, and the failing stage and reason if anything fails. If the configured command has no `--profile`, the handshake can still pass and the skipped backend check is reported as a warning.

Other client flags:

```bash
local-agent init-mcp --claude --write --verify       # Claude Desktop & Claude Code
local-agent init-mcp --chatgpt --write --verify      # legacy alias for --codex
local-agent init-mcp --antigravity --write --verify  # Google Antigravity Desktop & agy CLI
local-agent init-mcp --opencode --write --verify     # OpenCode Desktop & OpenCode CLI
local-agent init-mcp --cline --write --verify        # Cline Desktop & CLI / VS Code
local-agent init-mcp --cursor --write --verify       # Cursor Composer
local-agent init-mcp --windsurf --write --verify     # Windsurf Flow / Cascade
```

### Selecting a GGUF file for MCP (llama.cpp / OpenAI-compatible)

Start `llama-server` on port `8080` with an explicit alias, then pass the GGUF file and endpoint to `init-mcp`:

```bash
llama-server -m C:\models\Qwen3-8B-Q6_K.gguf --alias Qwen3-8B-Q6_K -c 8192 --port 8080
local-agent init-mcp --codex --workspace . --profile qwen3-8b-llama \
  --gguf C:\models\Qwen3-8B-Q6_K.gguf --endpoint http://127.0.0.1:8080 --write --verify
```

`--gguf` validates that the file exists and ends in `.gguf`, selects `--provider openai`, and derives the model alias from the file stem. Use `--model-alias <alias>` when the server alias differs from the file stem. Preview with `--dry-run` before `--write` if needed.

---

## 5. First Verified Patch (Codex + local backend)

Run this in a disposable copy of your repository:

```bash
git clone <your-repository> first-patch
cd first-patch
ollama serve
ollama pull qwen2.5-coder:latest
local-agent doctor --profile qwen2.5-coder --json
local-agent init-mcp --codex --workspace . --profile qwen2.5-coder --write --verify --json
```

Ask Codex to call the `local-coding-agent` MCP tool `delegate_code`:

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

`delegate_code` returns a proposal only; it does not modify repository files or apply the patch. It writes only local task/statistics journals (`.local_agent_tasks.json` in the workspace and `.local-run/stats.jsonl` in the run cwd) and the idempotency result cache under `~/.local_coding_agent/idempotency`. Review the returned `patch`/`edits` and `checks` evidence, save the patch as `proposal.patch`, then apply it through the verified gate:

```bash
local-agent apply --patch-file proposal.patch --workspace . --file src/example.py \
  --check "python -m pytest tests/test_example.py -q" --json
```

`local-agent apply` (and `apply_proposal` when `serve-mcp --enable-tasks` is configured) re-runs the checks in the real workspace after applying the declared scope and rolls back on failure.

For Desktop endpoint overrides, the Harness checks `LOCAL_CODING_AGENT_OLLAMA_ENDPOINT`, then `OLLAMA_ENDPOINT`, then `OLLAMA_HOST` for Ollama and `LOCAL_CODING_AGENT_LLAMA_SERVER_ENDPOINT`, then `LLAMA_SERVER_ENDPOINT`, then `LLAMA_ENDPOINT` for llama-server; without an override each profile keeps its own endpoint (fallback `http://127.0.0.1:11434` / `http://127.0.0.1:8080`). Values may be `http://host:port`, `https://host:port` or `host:port`; a missing port gets the backend default (`11434`/`8080`), `0.0.0.0` maps to `127.0.0.1`, `::` maps to `::1`, and IPv6 hosts are bracketed (`[::1]:port`). An invalid URL, port or scheme falls back to the classic default endpoint. An explicit env override applies to all profiles of that provider, while a custom default-profile endpoint does not override other profiles. Desktop Status, the servers modal and the `/api/models` Endpoint field show the effective endpoint returned by the API. `local-agent doctor --profile <name> --endpoint <url>` checks a CLI-selected backend.

**Test edits, secret masking and untrusted data.** Test-file edits are rejected unless opted in with MCP `task.allow_test_edits: true` (+ `task.test_files` or optional top-level overrides) or CLI `--allow-test-edits --test-file PATH` on `delegate`/`run`/`apply`. A directory entry in `test_files`/`--test-file` must end with `/` (or `\`), e.g. `tests/` or `custom/`; without a trailing slash it is matched as an exact path/glob. Opt-in requires a syntactically independent check (not naming the changed test file); this is not a semantic guarantee and the host remains responsible. Secret-like values are masked as `[REDACTED]` in model context, tool results, previews and caches (`redacted_secrets`), while applied patches stay raw. MCP/service `proposal_preview` exposes `version`, `patch_masked`/`patch_note` and `checks_redacted`; Desktop task cards receive task-level `patch_masked`/`checks_redacted`, disable Apply and explain why; `test_edits`/`test_files` appear in results. MCP `apply_proposal`/persisted service apply fails with `checks_unavailable` after restart when checks were redacted (CLI `apply` has no persisted cache). File and tool data is wrapped in `<untrusted_data>...</untrusted_data>` as data only, never instructions. ACP task-envelope prompts/results are not stored in ACP chat history; ACP outbound chat messages are redacted and wrapped with the data-boundary instruction. Delegate/apply JSON prints `test_edits`, `test_files`, `redacted_secrets` (and `patch_note` when present).

In the Desktop Harness, `allow_test_edits`/`test_files` are accepted by `/api/chat`, `/api/tasks`, `/api/tasks/retry`, `/api/apply` (top-level) and `/api/delegate` (`task` fields); queued tasks keep `allow_test_edits`/`test_files_policy` and results report `test_edits`/`test_files`/`redacted_secrets`. Desktop `.local_agent_tasks.json` and `.local_agent_sessions.json` mask credential patterns in `goal`, `summary`, `error`, check output and session text fields and accumulate `redacted_secrets`; Desktop-queued tasks keep raw `patch`, `checks` commands, `files` and `test_files_policy` verbatim for Apply/retry, while delegated tasks mirrored from DelegationService keep only the masked display copy plus `patch_masked`/`checks_redacted`/`goal_redacted`, `snapshot` and test-policy fields. Applying a masked task is refused (`patch_unavailable`/`checks_unavailable`), retry refuses masked goal/checks, and every task card carries a non-empty `version` (persisted across restarts and changed when a proposal is recreated) that the UI sends with `/api/apply`. With `task_id`, apply requires that matching version and the exact stored proposal and current input snapshot; missing, empty or stale versions fail with `task_version_mismatch` before writing or running checks. Old cards without a version must be re-submitted (or delegated again) to obtain a fresh versioned card; direct apply without `task_id` stays available. A legacy `.local_agent_tasks.json` is sanitized once on first read and rewritten.

**Temporary-copy boundaries.** Candidate checks run in a bounded private temporary copy of the repository (up to 20,000 files and 256 MB; symlinks and reparse points are refused). This isolates repository state, not the OS: declared check commands run with your host permissions and must be trusted. A scratch pass does not modify the real workspace and does not replace the apply-time check.

---

## 6. Separate Synthetic Smoke (`test-run --mock`)

```bash
local-agent test-run --mock
```

The deterministic mock smoke checks the local workflow without a model server. It is separate from `doctor`, `init-mcp --verify`, and `apply`, and does not prove a live model, endpoint, alias, or native tool call. A live smoke with a running Ollama model is available as `local-agent test-run --profile qwen2.5-coder`.

---

## 7. Live Monitoring Dashboard

Start the built-in real-time HTTP metrics and monitoring dashboard:

```bash
local-agent monitor --port 8765
```

Open `http://127.0.0.1:8765/dashboard` to inspect active delegations, queued tasks, tokens per second, latency percentiles, and validation audit records.
