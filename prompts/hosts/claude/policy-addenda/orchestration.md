<!-- addendum: claude-direct-when-small at=replace:direct-when-small -->
- Without a risk trigger, main still hands edits to a write-capable role;
  it edits itself only when the user's prompt has `#direct`. A `#fast`
  session is the light lane: one-purpose work (~10 min) goes to `[fast]`
  `applier`, effort `low`; brief = goal, files, exact edits (old -> new or
  whole file) for files main read, done check. No plan-critic or verifier; a
  passing check quoted in the hand-back is main's verification unless
  ambiguous.

<!-- addendum: claude-research-fanout at=replace:research-fanout sep=newline -->
- Research is the fan-out exception: main may launch several `researcher` calls at
  once for different questions or arms. When a research conclusion will drive a
  design or decision, launch two independent `researcher` calls in parallel,
  `arm: experiment` and `arm: control`, each with fresh context and neither given
  the other's output. Treat as the conclusion only what both arms support or what
  main has checked.
- Dispatch matrix (up to three levels; the guard enforces it on the caller's role): main dispatches any role. `executor` dispatches
  `executor`, `applier`, `scout`, `watcher`, `verifier`, `neon`, `codex`; `researcher` dispatches `researcher`, `scout`, `neon`;
  `verifier` dispatches `scout`, `watcher`. Every other role dispatches nothing, and `security-*` roles are dispatched by main only.
  Each brief states the child's remaining depth, is in Traditional Chinese, and asks for a hand-back ending with a `證據` block.
- Routing table: bounded implementation with a clear done check -> `codex` (works in a scratch worktree and returns a diff; a Claude role applies it
  after the patch check); read-only review, research and long-file summaries -> `neon`; integration and judgment-heavy work -> Claude `executor`.
  The R6 A/B of three real tasks (2026-12-16) found neither lane worse than the Claude role on pass rate, so both lanes are the default for these task shapes. The sample is small: when a lane fails or reports `CODEX_UNAVAILABLE`, `NEON_UNAVAILABLE` or `NEON_FAILED`, fall back to the Claude role.

<!-- addendum: claude-named-role-dispatch at=after:intro-named-roles -->
Exception: `executor`, `researcher` and `verifier` dispatch only the roles of the dispatch matrix below; every other named role dispatches nothing.
