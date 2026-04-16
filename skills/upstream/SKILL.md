---
name: upstream
description: Contribute fork changes back to an upstream open-source project. Use when the user says "contribute upstream", "submit a PR to upstream", "open a PR on the original repo", "file an issue upstream", "upstream my changes", or wants to submit work from a fork to the parent project.
---

# Skill Specification: Upstream Contribution (Fork → Upstream)

## When to Use

- User wants to contribute changes from a fork back to the original/upstream project
- User says "open a PR upstream", "contribute upstream", "submit my changes to the upstream repo"
- User wants to file an issue on an upstream project before opening a PR
- User has commits in a fork branch and wants to formally contribute them

## When NOT to Use

- Working directly in the upstream repo (not a fork) — no fork-to-upstream workflow needed
- The target repo is private and `gh` is not authenticated for it
- User only wants to sync upstream changes *into* their fork (use `git fetch upstream` instead)
- No `gh` CLI available or no GitHub authentication configured

## Overview
This skill helps a contributor take changes made in a fork and contribute them back to the upstream open-source project with a workflow that matches upstream expectations.

The skill is designed as a **multi-step skill with subcommands** (portable across OpenCode, Pi, and Claude Code) and uses the **GitHub CLI (`gh`)** to submit issues and pull requests.

Core goals:
- Follow upstream contribution norms (issue-first rules, templates, CLA/DCO hints).
- Determine the correct **target/base branch** (e.g., `develop` vs `main`, release branches).
- Produce **humanized**, casual PR/issue text with minimal markdown.
- Fully automate submission via `gh` while **verifying** the final body stored on GitHub and automatically correcting garbling/escaping issues.

## Skill Name
- Default: `upstream-skill`
- Configurable via `--skillname` or environment variable `SKILLNAME`.

## User-Facing Artifacts (Repo Root)
The skill stores draft artifacts in the repository root:
- `draft-issue.md` (generated when issue-first is required or when helpful)
- `draft-pr.md` (generated during prepare)

The skill may also temporarily generate ephemeral rendered bodies for safe `gh --body-file` submission:
- `.draft-issue.rendered.md`
- `.draft-pr.rendered.md`

If verification fails and cannot be repaired, the skill saves the canonical GitHub body for inspection:
- `draft-issue.github.md`
- `draft-pr.github.md`

## Disclosures (AI Drafting)
Each issue/PR begins with a short disclosure:
- Drafted by an AI agent using `{skillname}`.
- Reviewed and validated by `{username}`.
- Invite maintainers to flag objectionable content so the skill can be improved.

Template (PR):
> Note: I used an AI agent ({skillname}) to help draft this, but I ({username}) reviewed the write-up and the code. If the tone/format isn’t a good fit here, please let me know and I’ll adjust the skill.

Template (Issue):
> Quick disclosure: this issue was drafted with an AI agent using {skillname}, but I ({username}) reviewed it before posting. If the format or wording isn’t a good fit for this repo, please tell me and I’ll update the skill so future reports match your preferences.

## Subcommands

### 1) `prep`
**Purpose**: Read-only discovery + draft generation.

**Responsibilities**:
- Discover upstream repo context:
  - Preferred PR base/target branch
  - Issue-first requirement
  - PR template expectations (issue linkage)
- Ask questions only when necessary, using the agent’s native **ask tool**:
  - Prefer multiple-choice `ask.select` for simple decisions.
  - Use `ask.text` when nuance or multiple inputs are required.
- Generate/refresh `draft-pr.md` and, when appropriate, `draft-issue.md`.
- Auto-simplify and humanize drafts to avoid markdown-heavy formatting.

**Outputs**:
- `draft-pr.md`
- `draft-issue.md` (conditional)

### 2) `submit issue`
**Purpose**: Create or update an issue from `draft-issue.md`.

**Responsibilities**:
- Submit using `gh issue create/edit --body-file`.
- Read back the canonical issue body from GitHub.
- Verify canonical body matches intended body.
- If mismatch/garbling detected, attempt automated repair:
  1. Re-apply body via `gh issue edit --body-file`.
  2. If still broken, apply a “safe rewrite” (minimal markdown) and re-submit.
- Update local draft metadata with `issue_number` and `issue_url`.

### 3) `submit pr`
**Purpose**: Create or update a PR from `draft-pr.md`.

**Responsibilities**:
- Submit using `gh pr create/edit --body-file`.
- Ensure PR targets the discovered preferred base branch; offer retarget via ask.confirm.
- Read back canonical PR body.
- Verify and repair (same loop as issues):
  1. Re-apply
  2. Safe rewrite
- Update local draft metadata with `pr_number` and `pr_url`.

### 4) `status`
**Purpose**: Show current state from embedded draft metadata.

**Responsibilities**:
- Show repo slug, preferred base branch, issue-required gate.
- Show recorded issue and PR URLs if present.
- Confirm presence of draft files.

### 5) `fix (issue|pr)`
**Purpose**: Re-verify and repair posted content without re-running `prep`.

**Responsibilities**:
- Fetch canonical body from GitHub.
- Compare against intended rendered body.
- Re-apply and/or safe-rewrite if mismatch detected.

### 6) `clean`
**Purpose**: Remove local drafts and ephemeral rendered files.

## Gating and Discovery

### Base Branch Discovery
The skill determines the upstream contribution target branch using this signal order:
1. CONTRIBUTING.md and related docs
2. PR template text
3. Recently merged PRs base branches (mode)
4. Default branch

If ambiguous, the skill asks via `ask.select`:
- default branch
- develop
- dev
- release/*
- other

### Issue-First Discovery
The skill determines whether an issue is required using:
- CONTRIBUTING.md language (“file an issue before PR”)
- PR template expectations

If unclear but templates mention issues, the skill asks via `ask.select`.

## Draft Style Contract (Humanized)
The drafts are auto-simplified/humanized with heuristics:
- Remove excessive headings.
- Collapse long bullet lists into short paragraphs.
- Avoid code fences unless the user intentionally includes them.
- Keep the narrative casual and minimal.

## Submission Safety and Verification

### Submission
- Always use `--body-file` (never inline `--body`) to avoid shell quoting problems.

### Integrity Marker
The skill appends a hidden integrity marker to the posted body:
`<!-- upstream-skill:sha256=<hash> -->`

### Verification Rules
After submission:
- Fetch canonical body from GitHub.
- Compare with intended body (normalized).
- If mismatch, detect garbling patterns:
  - Literal `\n` sequences
  - Excessive backslashes/escaping
  - Truncation
  - Unbalanced fences
  - Unexpected markdown heaviness

### Repair Loop
- Repair attempt #1: re-apply the intended body using `gh ... edit --body-file`.
- Repair attempt #2: apply a safe rewrite (less markdown) and re-submit.
- If still failing: write canonical body to `draft-*.github.md` and stop with diagnostics.

## Ask Tool Integration (Portable)

### Ask Interface
The skill uses an abstract Ask provider:
- `ask.select(question, options, default)`
- `ask.confirm(question, default)`
- `ask.text(question, placeholder, default)`

### Backends
- `stdio` (default): interactive CLI prompts
- `jsonrpc`: a thin protocol intended for host agents (OpenCode, Pi, Claude Code) to implement native question UX.

Set via:
- `ASK_BACKEND=stdio|jsonrpc`

## Identity Resolution
The skill uses `{username}` in disclosures, determined by:
1. `gh api user --jq .login`
2. `git config user.name`
3. `ask.text` fallback

## Dependencies
- `python3`
- `git`
- `gh` (GitHub CLI) authenticated (`gh auth login`)

## Installation

Verify `scripts/upstream.py` exists in the skill directory. If it does not, inform the user that the implementation file is missing and halt.

To run the skill, execute `python3 scripts/upstream.py <subcommand>` from the repo root. For initial setup, run:
- `python3 scripts/upstream.py prep`

## Example Workflows

### A) PR-first repos
1. `prep`
2. `submit pr`

### B) Issue-first repos
1. `prep`
2. `submit issue`
3. `submit pr`

### C) Ambiguous target branch
1. `prep` → answer `ask.select` branch question
2. Continue as normal

## Implementation
The reference implementation is included as `scripts/upstream.py`.
