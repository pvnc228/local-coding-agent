<!-- help: section="About" order=8 -->
# Roadmap

The goal is to make a local model a dependable coding subagent. A host should be able to find it, delegate a small task and get back a verified proposal or a clear reason to take over.

## Implemented on the development branch

- Repeating [Codex setup](MCP_INTEGRATION.md) preserves user settings in the server table. The CLI reports a failed preview or write and exits with an error.
- When a large file exceeds the read budget, the controller selects a source excerpt using terms from the goal. It can include matching lines from elsewhere in the same allowed file. For a single-file task with repair enabled, the model sees a smaller tool menu after a focused read.
- Repair feedback prioritizes C# compiler errors from allowed files, including Windows paths.
- `serve-mcp` keeps completed delegation results per workspace in `~/.local_coding_agent/idempotency`. A client that reconnects and retries the same `request_id` gets the stored result; the model is not called again.
- OpenAI-compatible `llama-server` receives valid follow-up tool-call messages: outgoing calls carry `id`, `type` and string arguments, including calls promoted from content JSON.
- Reliable checks: stored proposals record a workspace snapshot of their declared files; previews report `freshness` (`current`/`stale`/`unknown`); apply, confirmed MCP apply and the controller scratch cache reject or refresh when inputs change. Apply results carry `outcome` (`unchanged`/`applied`/`rolled_back`/`unknown`) across CLI, MCP and Desktop, and the Desktop rollback verifies the recorded baseline before reporting `rolled_back`.

## Pilot result

Five single-file C# regression tasks in copies of SabberStone ran with Qwen2.5-Coder-7B on `llama-server` through an MCP host client, with the same controller and budgets and up to three delegations per task. First-attempt success was 0/5; 2/5 were resolved on the third delegation after host hints and code excerpts. All 13 rejected results carried empty patches. Both accepted patches passed independent rechecks in fresh copies; incorrect acceptances: 0. The 7B Q4 model did not carry 3 of 5 tasks; search for stronger candidate models or profiles before relying on this tier. Raw records stay local and separate from the [benchmark](BENCHMARK.md).

Two local-model first-attempt sweeps on the same five tasks followed: Gemma 4 E4B Q4_K_M accepted 2/5, Qwen3-8B Q6_K 1/5, Ling-3.0-tiny, Vortex5 26B-A4B and Qwen3.8-9B-Distill 0/5; Ornith-1.5-9B produced gibberish on llama.cpp b11574 and the local Ternary-Bonsai-2 Q2_0 GGUF failed to load (corrupt offsets). Accepted patches (3/3) passed independent rechecks. Most failures were tool loops, `max_turns`, or invalid final JSON rather than empty patches. No local candidate reached the 3/5 threshold; see `plans/2026-12-25-local-models-pilot.md`. Default `max_turns` is now removed: the loop is bounded by the context window, with `--max-turns` kept as an optional explicit cap. A Gemma 4 E4B 128K llama.cpp profile (`gemma4-e4b-128k`, `num_ctx=131072`, openai endpoint `127.0.0.1:8080`) and a `qwen3-8b-llama` profile are configured. Early acceptance of a valid last patch after a passed scratch check, tolerant final-JSON parsing with embedded `edits` lifting, repeated-tool guidance, escaped-whitespace normalization in `edits`, and a JSON-schema constrained forced final turn are implemented. After upgrading llama.cpp from b11574 to b13368 (v1.2.0-dev, CUDA 12.4), a repeat run with Gemma 4 E4B at 128K context accepted 3/5 tasks; all three accepted patches passed independent `git apply` and `dotnet test` checks. Two tasks still failed with `invalid_json`. A frozen holdout on five unused C106 cards (END_035, ETC_070, ETC_305, ETC_339, ETC_373) with the clean `ef6db89` controller accepted **0/5** (6/6 hidden tests passed on the reference; 0 accepted patches to verify). The dev 3/5 result is therefore not confirmed on holdout; holdout becomes dev data and a fresh set is needed before default-behavior changes are treated as confirmed; see `plans/2026-12-25-gemma-128k-rerun.md` and `progress/2026-12-26-c106-holdout.md`.

## Priorities after the pilot

1. **Connection and recovery.** Verify that the configured MCP client can discover and call the tool. Measure cold and warm response times and test reconnection without duplicate execution.
2. **Reliable checks.** Tie previews and verification results to current inputs. Distinguish an unchanged workspace, a successful apply, a verified rollback and an unknown state across CLI, MCP and Desktop.
3. **Small-model assistance.** Compare focused reads, usage examples and repair feedback one change at a time. Return useful context to the host when a task stalls.
4. **Desktop Harness.** Show queue progress, pending reviews and verification results in Delegated Tasks. Report backend availability separately from client connections.

Models only propose changes. The controller enforces file scope and verifies checks through an external runner. See the [changelog](https://github.com/pvnc228/local-coding-agent/blob/main/CHANGELOG.md) for released changes.

Ideas and bug reports are welcome in [GitHub issues](https://github.com/pvnc228/local-coding-agent/issues).
