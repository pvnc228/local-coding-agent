# Contributing to Local Coding Agent

Thank you for your interest in contributing! This project follows a disciplined engineering workflow to guarantee security, sandbox boundaries, and 100% verified test evidence.

---

## Core Invariants

Before writing or modifying code, ensure you understand our core design invariants:
1. **Proposal-only by default**: Local models must never modify disk directly unless explicitly requested via mediated apply (`--apply` or `apply_proposal`).
2. **Context boundaries**: Local models never receive more context than requested in the task allowlist.
3. **No tests without external evidence**: Check results belong to the external runner, never model self-assertion.
4. **Duplicate tool call guard**: Repeated tool calls immediately terminate the loop with a failure status.
5. **Transport neutral core**: Core controller logic relies exclusively on the Python standard library.
6. **Temporary-copy boundaries**: Candidate checks run in a bounded private copy (20,000 files / 256 MB); this isolates repository state, not the OS, so check commands must be trusted.
7. **Test edit opt-in**: Test changes are forbidden by default; `allow_test_edits`/`--allow-test-edits` requires a syntactically independent check, and the host remains responsible for check quality.
8. **Data boundary**: Secrets are masked with `[REDACTED]` before model/persisted boundaries (applied patches stay raw), and file/tool content is framed as `<untrusted_data>` data only, never instructions.

---

## Development Setup

1. Clone the repository and install in editable mode with development dependencies:
   ```bash
   git clone https://github.com/pvnc228/local-coding-agent.git
   cd local-coding-agent
   pip install -e .[mcp,dev]
   ```


2. Run test discovery:
   ```bash
   python -m pytest -q
   ```
   The desktop client JS tests run through Node.js and are skipped when `node` is not installed. Desktop tests are isolated from the network by the autouse fixtures in `dev/tests/conftest.py`: endpoint env vars are cleared and, except for `test_desktop_integration.py` (which uses its own local fakes), mode routing, model discovery and server probes are stubbed. The live Ollama check in `dev/tests/test_desktop_integration.py` is opt-in via `LOCAL_CODING_AGENT_LIVE_OLLAMA=1` and skipped by default; its endpoint is captured at import time from `LOCAL_CODING_AGENT_OLLAMA_ENDPOINT`, `OLLAMA_ENDPOINT` or `OLLAMA_HOST` before those fixtures clear env vars.

3. Validate byte-compilation:
   ```bash
   python -m compileall -q local_coding_agent dev
   ```

4. Check git diff formatting:
   ```bash
   git diff --check
   ```

---

## Pull Request Workflow

1. Create a feature branch from `main`.
2. Add tests that demonstrate the bug or the required new behavior before modifying implementation.
3. Ensure all checks pass (`python -m pytest`, zero compilation errors, clean `git diff --check`).
4. Provide a clear summary, testing evidence, and risk analysis in your PR description.
