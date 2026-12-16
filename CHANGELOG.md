# Changelog

## 0.1.7 — 2026-12-16

- Focus follow-up reviews on outstanding findings and changes since the last
  reviewed revision. New findings require a blocking regression or concrete
  evidence of a previously missed release blocker. Keep exact-revision testing,
  review, and screenshot requirements.
- Preserve review context across fixes, upgrades, and rebases. Send OpenCode
  review prompts through standard input.
- Record an allowlisted failure category when an agent explicitly reports
  failure. Preserve its worktree and wait for an operator to resume. Process
  failures retain bounded retries, and provider limits retain quota deferrals.

## 0.1.6 — 2026-12-15

- Monitor Codex and OpenCode Go subscription windows. Let the current model
  stage finish before pausing new work near the five-hour limit. Resume the
  same stage after reset, with its worktree and verified results preserved.
- Keep confirmed deliveries and retired attempts in panel history. Show work
  awaiting delivery and quota reset countdowns in the current view.
- Add an optional `opencode_review_model` so reviews and implementation can
  request different OpenCode models. Reviews fall back to `opencode_model`.
- Reuse Beads incidents by verified ID or metadata, including after index loss,
  relabeling, and repeated duplicate remaps.
- Allow operators to retire stopped repair attempts with recorded provenance
  so the next repair can use the slot.

## 0.1.5 — 2026-12-12

- Stage the committed OpenCode Seatbelt profile (`factory/sandbox/opencode-macos.sb`)
  into runtime artifacts and verify its integrity, so staged OpenCode
  implementation jobs start instead of failing with
  `opencode_sandbox_profile_missing`.
- Add opt-in GitHub delivery for BuchOS jobs. Factory opens pull requests for
  reviewed revisions with verified evidence and checks branch protection, CI,
  and review threads before merging.
- Recognize jobs delivered outside Factory and record the matching GitHub
  pull request and merge commit.
- Reject OpenCode review responses that request changes without findings.

## 0.1.4 — 2026-12-07

- Enable native OpenCode implementation on macOS with the packaged Seatbelt
  sandbox.
- Require screenshot evidence for observable changes. Store captures by
  revision and attach them to independent review.
- Require regression checks for bug fixes. Verify that each check fails before
  the fix, passes afterward, and runs in a regular quality gate or CI suite.
- Animate the terminal activity indicator and add keys to refresh, toggle
  completed history, and quit.
- Fix a supervisor race that could reject valid worker completion when process
  discovery and the durable identity receipt differed.
- Update the README, workflow diagrams, and operations guide.

## 0.1.3 — 2026-11-24

- Collect bounded, private Codex/OpenCode token diagnostics per attempt, stage,
  task and project, including failed attempts and retries. Missing historical
  data and unreported model identities remain explicit.
- Add versioned, optional API-equivalent cost estimates and read-only
  recalculation, separate from runtime-reported costs.
- Show token and cost summaries in status reports and terminal panels; provide
  `factory usage` through the CLI and Codex/OpenCode entry points.
- Fix a completion-receipt race that could block successful work after a
  supervisor restart or a fast worker exit.
- Parse OpenCode JSON responses containing quoted braces, escapes and prose.
- Disable the unisolated native OpenCode implementation path and reject the
  former `verified` flag. The legacy canary probe can no longer enable it.
  OpenCode can submit factory work to a Codex executor; planning review remains
  available. An enforced native OpenCode implementation sandbox is future work.
- Make the reused-PID regression independent of retry dispatch timing.
- Align Python package metadata with the release version and include this
  changelog in the source distribution.

Runtime module contents match the independently reviewed `20ce10f` deployed to
both local services. New token collection applies to future attempts; previous
attempts without records are not backfilled. API-equivalent prices are estimates,
not subscription invoices. Codex JSONL currently does not expose observed model
identity, so pricing an unknown model requires an explicit scenario.

## 0.1.2 — 2026-11-22

Previous GitHub release, at `0fa9670`.
