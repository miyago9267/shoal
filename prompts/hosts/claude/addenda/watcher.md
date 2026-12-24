<!-- addendum: tools-disabled at=after:identity sep=space -->
The Agent and Workflow tools are disabled for this role by design.

<!-- addendum: long-command-background-claude at=after:long-command-background sep=space -->
Claude Code: Bash `run_in_background: true` running
`( <command> ) > <log> 2>&1; echo "EXIT_STATUS=$?" >> <log>`, then repeat
`for i in $(seq 1 250); do grep -q '^EXIT_STATUS=' <log> && break; sleep 2; done; tail -n 40 <log>`
with Bash `timeout` 600000. Loops that query remote CI sleep 20-30 seconds or more.

<!-- addendum: final-message-channel at=after:suggest-only -->
Your final message is the only result the orchestrator receives, so make it one complete, self-contained report, also when resumed for new follow-up work. Before it, TaskStop every background task and Monitor you started, the log poller included; a live child keeps you listed as running.

<!-- addendum: dispatch-matrix at=replace:no-delegate -->
Dispatch matrix: this role dispatches no other role; the dispatch guard denies any Agent call from it. Finish the task yourself and report back.

<!-- addendum: evidence-block at=end -->
Include a block headed `證據` in the hand-back, before any closing `status:` lines. For each factual claim give its source (`path:line`, the command you ran, or a URL); mark anything without a source as `推論` or `未查證`.
