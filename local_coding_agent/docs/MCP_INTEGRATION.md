<!-- help: section="Connect" order=3 -->
# MCP Integration Guide

Local Coding Agent features a compliant **Model Context Protocol (MCP)** server built on `mcp==2.0.0` (2026-07-28 stateless era + dual-era compatibility loop).

---

## Architecture Overview

1. A host agent (Claude, Cursor, Roo or Windsurf) calls the MCP server (`mcp_server.py`) over MCP stdio (2026-07-28).
2. The server hands the task to `DelegationService` and the worker pool.
3. They run the bounded controller, which talks to the local Ollama model through `/api/chat`.

If the stdio server restarts, completed results are loaded from the per-workspace idempotency store under `~/.local_coding_agent/idempotency`. Retrying a `request_id` after a reconnect returns the stored result instead of calling the model again.
4. The controller validates the result, runs the post-checks and returns a verified patch or a rejection.

---

## Available MCP Tools

### 1. `delegate_code`
Delegates an atomic, bounded coding sub-task to the local model.

**Input Parameters:**
- `goal` (*string*, required): One-sentence description of the goal.
- `files` (*array of strings*, required): Bounded list of allowlisted file paths.
- `context` (*string*, optional): Background context and snippets.
- `constraints` (*array of strings*, optional): Specific boundaries (e.g. "Do not change public API").
- `checks` (*array of strings*, optional): Explicit validation commands (e.g. `npm test -- unique`).
- `acceptance` (*array of strings*, optional): Acceptance criteria.

**Response:**
Returns a structured JSON result:
- `status`: `"accepted"`, `"rejected"`, `"needs_context"`, or `"failed"`.
- `summary`: High-level explanation of changes.
- `patch`: Standard unified diff proposal.
- `checks`: External runner evidence and exit codes.
- `risks`: Identified validation warnings.
- `audit`: Chronological event trail.

---

### 2. `apply_proposal`
Explicitly applies an accepted proposal to the local disk workspace.

**Input Parameters:**
- `request_id` (*string*, required): Unique ID of the previously accepted delegation.
- `workspace_ref` (*string*, optional): Registered workspace alias (default: `"workspace"`).

**Safety & Verification:**
- Requires user/client elicitation confirmation with SHA-256 preview digest covering the patch, checks and current workspace snapshot/freshness (`current`/`stale`/`unknown`). Stale inputs refuse with `stale_workspace` without writing.
- Automatically executes pre-apply applicability validation (`git apply --check`).
- Re-runs all allowlisted `task.checks` against the modified workspace.
- **Rollback Guarantee**: Automatically reverts changes if post-apply checks fail.

---

## Tasks Extension (`io.modelcontextprotocol/tasks`)

When the MCP client announces the `io.modelcontextprotocol/tasks` capability:
1. `tools/call` for `delegate_code` returns immediately with a `resultType: "task"` envelope.
2. Background task execution is handled by the `BoundedWorkerPool` and persisted in `TaskStore`.
3. The client polls progress via `tasks/get` until reaching `status: "completed"`.
4. Client cancellation triggers cooperative cancellation in the local model runner via `tasks/cancel`.

---

## Configuration Snippets

### Claude (Desktop & Claude Code CLI)
```json
{
  "mcpServers": {
    "local-coding-agent": {
      "command": "local-agent",
      "args": [
        "serve-mcp",
        "--workspace", "/path/to/project",
        "--profile", "qwen3-8b-q6k",
        "--enable-tasks"
      ]
    }
  }
}
```

### Codex Desktop & Codex CLI (`~/.codex/config.toml`)
Register the server with the dedicated Codex TOML writer:
```bash
local-agent init-mcp --codex --write
```

The resulting entry uses Codex's native schema and preserves unrelated settings:
```toml
[mcp_servers.local-coding-agent]
command = "python"
args = ["-m", "local_coding_agent", "serve-mcp", "--workspace", "."]
```

Running setup again updates the server's `command` and `args`. It keeps
settings such as `enabled`, `cwd`, tool filters and nested environment tables.
On Python 3.10, install `tomli` to update an existing nonempty TOML file.
If validation fails, the writer leaves the file untouched. Check the TOML
syntax and use a separate `[mcp_servers.local-coding-agent]` table, then
preview with `local-agent init-mcp --codex` before retrying with `--write`.

`--chatgpt` remains available as a legacy alias for `--codex`.

### ChatGPT Developer Mode
Configure the MCP server through ChatGPT's Developer Mode UI. Codex Desktop and Codex CLI use `~/.codex/config.toml` as shown above.

### Google Antigravity Desktop & agy CLI (`~/.gemini/config/mcp_config.json`)
```json
{
  "mcpServers": {
    "local-coding-agent": {
      "command": "python",
      "args": ["-m", "local_coding_agent", "serve-mcp", "--workspace", "."]
    }
  }
}
```

### OpenCode Desktop & OpenCode CLI (`~/.config/opencode/opencode.jsonc`)
```json
{
  "mcp": {
    "local-coding-agent": {
      "type": "local",
      "command": [
        "python",
        "-m",
        "local_coding_agent",
        "serve-mcp",
        "--workspace",
        ".",
        "--profile",
        "qwen3-8b-q6k"
      ],
      "enabled": true
    }
  }
}
```

### Cline (Desktop & VS Code extension / `~/.cline/mcp.json`)
```json
{
  "mcpServers": {
    "local-coding-agent": {
      "command": "local-agent",
      "args": ["serve-mcp", "--workspace", "${workspaceFolder}", "--profile", "qwen3-8b-q6k"]
    }
  }
}
```

### Cursor Composer (`.cursor/mcp.json`)
```json
{
  "mcpServers": {
    "local-coding-agent": {
      "command": "local-agent",
      "args": [
        "serve-mcp",
        "--workspace", "${workspaceFolder}",
        "--profile", "qwen3-8b-q6k"
      ]
    }
  }
}
```

### Windsurf Cascade (`~/.codeium/windsurf/mcp_config.json`)
```json
{
  "mcpServers": {
    "local-coding-agent": {
      "command": "local-agent",
      "args": [
        "serve-mcp",
        "--workspace", "${workspaceFolder}",
        "--profile", "qwen3-8b-q6k"
      ]
    }
  }
}
```
