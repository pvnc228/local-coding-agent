<!-- help: section="About" order=8 -->
# Roadmap

The goal is to make a local model a dependable coding subagent. A host should be able to find it, delegate a small task and get back a verified proposal or a clear reason to take over.

## Implemented on the development branch

- Repeating [Codex setup](MCP_INTEGRATION.md) preserves user settings in the server table. The CLI reports a failed preview or write and exits with an error.
- When a large file exceeds the read budget, the controller selects a source excerpt using terms from the goal. It can include matching lines from elsewhere in the same allowed file. For a single-file task with repair enabled, the model sees a smaller tool menu after a focused read.
- Repair feedback prioritizes C# compiler errors from allowed files, including Windows paths.

## Next experiment

On one existing C# task, a small model produced a patch that passed five checks on the third delegation. The host supplied two API examples and pointed to a neighboring implementation. The first two delegations ended on repeated file reads. This is one assisted result. It does not establish a success rate.

Next, run five previously unused tasks with the same model, controller and budgets. Allow up to three delegations per task. Record first-attempt success, additional hints, elapsed time, rejected patches and incorrect acceptances. Check each accepted patch independently. Keep the [benchmark](BENCHMARK.md) results separate from these repository trials.

## Priorities after the pilot

1. **Connection and recovery.** Verify that the configured MCP client can discover and call the tool. Measure cold and warm response times and test reconnection without duplicate execution.
2. **Reliable checks.** Tie previews and verification results to current inputs. Distinguish an unchanged workspace, a successful apply, a verified rollback and an unknown state across CLI, MCP and Desktop.
3. **Small-model assistance.** Compare focused reads, usage examples and repair feedback one change at a time. Return useful context to the host when a task stalls.
4. **Desktop Harness.** Show queue progress, pending reviews and verification results in Delegated Tasks. Report backend availability separately from client connections.

Models only propose changes. The controller enforces file scope and verifies checks through an external runner. See the [changelog](https://github.com/pvnc228/local-coding-agent/blob/main/CHANGELOG.md) for released changes.

Ideas and bug reports are welcome in [GitHub issues](https://github.com/pvnc228/local-coding-agent/issues).
