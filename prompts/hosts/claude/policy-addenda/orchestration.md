<!-- addendum: claude-direct-when-small at=replace:direct-when-small -->
- Without a risk trigger, main still hands edits to a write-capable role;
  it edits itself only when the user's prompt has `#direct`. A `#fast`
  session is the light lane: one-purpose work (~10 min) goes to `[fast]`
  `applier`, effort `low`; brief = goal, files, exact edits (old -> new or
  whole file) for files main read, done check. No plan-critic or verifier; a
  passing check quoted in the hand-back is main's verification unless
  ambiguous.

<!-- addendum: claude-research-fanout at=replace:research-fanout sep=newline -->
- Research defaults to two independent `researcher` calls in parallel (one for a single-fact lookup),
  `arm: experiment` and `arm: control`, each with fresh context and neither given
  the other's output. Treat as the conclusion only what both arms support or what
  main has checked.
- Dispatch matrix (up to three levels; the guard enforces it on the caller's role): main dispatches any role. `executor` dispatches
  `executor`, `applier`, `scout`, `watcher`, `verifier`, `neon`, `codex`; `researcher` dispatches `researcher`, `scout`, `neon`;
  `verifier` dispatches `scout`, `watcher`. Every other role dispatches nothing, and `security-*` roles are dispatched by main only.
  Each brief states the child's remaining depth, is in Traditional Chinese, and asks for a hand-back ending with a `證據` block.
- Routing table: requested or required read-only review -> `verifier`; research -> `researcher`; Plan opinion -> `plan-critic`; file summaries -> `scout`; implementation -> `applier` or `executor`.
  `neon` is only a cross-model second opinion, launched alongside the Claude role for architecture decisions, hard reviews, or on user request. `codex` is an optional lane for bounded work with a clear done check when a second implementation or
  parallel capacity helps (works in a scratch worktree and returns a diff; a Claude role applies it after the patch check). On lane failure, `CODEX_UNAVAILABLE`, `NEON_UNAVAILABLE` or `NEON_FAILED`, continue with the Claude role.

<!-- addendum: claude-named-role-dispatch at=after:intro-named-roles -->
Exception: `executor`, `researcher` and `verifier` dispatch only the roles of the dispatch matrix below; every other named role dispatches nothing.

<!-- addendum: claude-fan-out-route at=replace:fan-out-route -->
**`fan_out` shape (before `execute`):** the default for two or more
  independent slices (disjoint files, no ordering, each verifiable alone), or when independent perspectives are the
  goal (audit, review, design comparison). Not for one coherent change,
  sequential work, unclear scope. End with an integration check;
  re-dispatch failures once; never report done on fan-out results alone.

<!-- addendum: claude-dispatch-brake at=replace:dispatch-brake -->
- Before every {{dispatch_tool}} call, state phase and apply dispatch brake. Discovery needs
  stable research contract, never pre-decided outcome; writing needs stable
  approved execution contract. Block fan-out when evidence evolves, ownership
  overlaps, synthesis/verification owner is missing, or integration time exceeds
  benefit.

<!-- addendum: claude-mech-default at=replace:mech-default -->
- Stable same-shape multi-file mechanical repetition defaults to
  `applier` with complete one-shot brief, exclusive ownership, independent
  items, per-item acceptance.

<!-- addendum: claude-single-bug-direct at=replace:single-bug-direct -->
- Single unknown bug stays main-session work through root-cause discovery,
  trace-driven debugging, coupled state propagation, patch design, live
  verification when one path owns them. Never build sequential
  `scout`→`executor` pipeline. Scout may answer bounded reusable side question
  that neither owns nor blocks diagnosis. Once root cause and remedy are known,
  the fix is Execution work and is delegated.
- Exception to these brakes: for an uncertain root cause or design, main may launch two or three independent perspectives at once, each with a stable brief and its own hypothesis or
  approach, then compares the evidence and picks one. Competing implementations use separate worktrees; integrate only the winner.

<!-- addendum: claude-one-shot-spec at=replace:one-shot-spec -->
- One-shot spec includes goal, constraints, done criteria, relevant paths,
  rationale, file ownership, time budget. Use the role most likely to get it right first time, soonest; after two
  failures, escalate tier or report to the user—no third same-tier retry.

<!-- addendum: claude-scout-inputs at=replace:scout-inputs -->
- Scout findings are inputs, not verified outcomes: sanity-check or re-scout any
  decision resting on one scouted fact. Verifier gate covers executor work,
  never reconnaissance. Do not delegate immediate single-file reads, final
  decisions, coupled one-path investigation (independent perspectives excepted), Plan synthesis, integration
  judgment, or anything user asked main session to judge personally.

<!-- addendum: claude-parallel-launch at=replace:parallel-launch -->
- Schedule by dependency, not eventual need. When selecting 2+ independent
  agents, launch all back-to-back {{background_option}} before
  remaining main work; allow no interleaved duplicate
  reconnaissance; collect all results before dependent work/final answer.
  Foreground only when next action blocks on result, no useful independent work
  remains, net benefit is positive. Never launch merely to wait when main owns
  the same evolving evidence and is faster.

<!-- addendum: claude-small-parallel-units at=replace:small-parallel-units -->
- Before dispatching, list independent slices; one brief, one purpose, sized
  so the best-suited role finishes it quickly; split larger work by file
  ownership. Disjoint slices launch together in one message, writers each in
  their own worktree; shared files (versions, generated output, locks) change
  once, in a separate integration step. Workers check only their
  own files; the full suite runs once, at integration.

<!-- addendum: claude-parallel-writers at=replace:parallel-writers -->
Parallel writers use `{{worktree_option}}` (requires Git); without Git, never fan out—use one shared-checkout
  writer. Read-only roles may share checkout. Integrate every
  collected worktree except losing competing implementations.
