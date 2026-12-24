---
name: pr-triage
description: "Batch-review open PRs in parallel, triage into merge/fix/follow-up buckets, then execute each bucket with per-action human gates on every irreversible operation. Parallel reviews in worktrees compress wall-clock; sequential human-gated merges and diff-only fixes keep blast radius bounded."
argument-hint: "[--prs <N,N,...>] [--limit <N>] [--repo <owner/repo>] [--auto-merge] [--skip-fix] [--prefilter | --no-prefilter] [--sort oldest|newest] [--no-aged-slot] [--release] [--unattended] [--max-lines <N>] [--guard-paths <glob,glob,...>] [--wait-ci]"
category: "Build & ship"
when-to-use: "When 2+ PRs are open and you want to review, triage, merge, and fix them in a single session. Triggers on 'triage PRs', 'review open PRs', 'batch review', 'clear the PR queue'."
skills: [review, fix-pr, contract]
flags: [--auto-merge, --skip-fix, --prs, --limit, --repo, --prefilter, --no-prefilter, --sort, --no-aged-slot, --release, --unattended, --max-lines, --guard-paths, --wait-ci]
max_tool_use_iterations: 100
failure_modes:
  - RATE_LIMIT_429: "Dispatching 5+ review agents in one wave triggers Anthropic 429 rate limits. Mitigation: cap at 5 concurrent; larger batches run in waves of 5."
  - JEV_PREFILTER_UNAVAILABLE: "Jev MCP server unreachable, API key missing, or server refuses diff paths. Mitigation: fail open; every PR goes to the Full review route."
  - UNATTENDED_JUDGMENT_CREEP: "An unattended run lands a PR because a model judged it safe. Mitigation: under --unattended, eligibility is decided in Wave 0 by command output matched against fixed tables (Unattended mode); a PR that fails any rule, or whose rule cannot be decided, is SKIP needs-human and is never reviewed or merged."
  - UNATTENDED_SILENT_PROMPT: "An unattended run reaches a step that would prompt and either hangs or guesses. Mitigation: under --unattended ask_question is never called; every prompt, and every merge loop stop that --auto-merge does not bypass, becomes SKIP needs-human with a specific reason in the terminal summary."
  - MERGE_CONFLICT_AFTER_SIBLING: "Merging one GREEN PR makes a later sibling conflict with the updated base. Mitigation: conflict-minimizing merge order via merge-tree simulation; conflicting PRs move to BLOCKED for a fix-pr dispatch."
  - FIX_AGENT_STALE_COMMENT: "/fix-pr harvests PR comments, but a stale comment from an earlier round may not reflect current state. Mitigation: pr-triage posts blocking findings with the reviewed SHA before dispatching /fix-pr; /fix-pr probes re-verify each finding on HEAD."
  - REVIEW_FINDINGS_INVISIBLE_TO_FIX: "/review is read-only and never posts, so its findings exist only in the coordinator's context, while /fix-pr builds its fix spec from GitHub stores. Mitigation: Wave 2B posts the blocking set as a PR comment (gh pr comment --body-file) before dispatching /fix-pr, which /fix-pr's Phase 1 source 3 (issue-level comments) already harvests."
  - GH_AUTH_MISSING: "gh CLI is not authenticated. Mitigation: fail closed in Wave 0 before any work begins."
  - SCRATCH_DIR_COLLISION: "Two concurrent pr-triage sessions share scratch paths and corrupt each other's state. Mitigation: per-run scratch directory with timestamp and random suffix."
  - UNREVIEWED_HEAD_MERGE: "PR head moves after review but before merge, landing unreviewed commits. Mitigation: --match-head-commit on every merge; GitHub refuses if the head moved."
  - DUPLICATE_ADVISORY_ISSUES: "Wave 2C creates advisory issues that duplicate existing open issues. Mitigation: session-unique tag in title; exact title-prefix match search; recent-issue search (last hour) before creating; comment on existing issue instead, or skip creation."
  - CONCURRENT_RUN_MERGE_RACE: "Two pr-triage runs merge different PRs into the same repo at the same time and invalidate each other's CI. Mitigation: every merge goes through scripts/merge_guard.py, which holds a per-repo lock on this machine and re-checks PR state, head and base tip before merging; --match-head-commit stays as the hard guard on the head. The lock does not cover other machines, other tools or a person merging by hand; the base tip re-check narrows that window but cannot close it."
  - MERGE_LOCK_TIMEOUT: "Another run on this machine holds the merge lock for the whole wait. Mitigation: guard exit 75 moves that PR to SKIP and the merge loop continues; the kernel frees the lock when its holder exits or dies, so there is never a stale lock to clean up."
  - CONCURRENT_RUN_ISSUE_DEDUP_RACE: "Two parallel runs can both search for an existing issue, find nothing, and both create the same follow-up issue. Mitigation: session-unique tag in the issue title makes each run's issues distinct; recent-issue search (last hour) before filing catches a sibling's just-created issue."
  - STALE_CI_ON_OLD_BASE: "A PR's last green CI run was measured against an older base tip; merging can silently break the base branch even though all checks appear green. Mitigation: Wave 2A step 1c compares git merge-base of the PR head against origin/<base> and refuses to merge (or triggers a branch update under --auto-merge) when the CI base lags behind the current tip."
---

# PR Triage — decision-support orchestrator

You are executing a PR triage session. This skill reviews open PRs in parallel,
triages results into actionable buckets, and executes each bucket with human gates
on every irreversible operation.

## Hard constraints

1. **No irreversible external write without human confirmation.** Merges, pushes,
   issue creation, and GH comment posting each require explicit operator approval.
   There are exactly two exceptions. First, `--auto-merge` opts into batch-merge
   of green PRs (still sequential with CI check between each). Second,
   `--unattended` opts into exactly these public writes, with no operator
   approval, and nothing else:

   | Write | Condition |
   |-------|-----------|
   | The merge | Full route PR that passes every rule in **Unattended eligibility**, through the same sequential, CI-gated merge loop |
   | A branch update | Wave 2A step 1b sub-step 4, only when the new head passes its two-parent and tree verification |
   | A follow-up issue | One per merged PR that has a finding at severity low or above (Wave 2C) |

   An unattended run edits no PR body, rewrites no merge message, posts no
   comment, dispatches no fix and creates no release.
2. **Reviews are read-only.** `/review` never posts to GitHub. This skill owns
   the decision of what to post and when.
3. **Fix agents push directly.** Dispatch `/fix-pr` (no `--no-push`) so fixes
   are pushed to the PR branch immediately after passing the test gate.
   This does not apply under `--unattended`, which dispatches no fix agent.
4. **Sequential merges only.** Never merge two PRs in parallel. After each merge,
   verify CI / build before proceeding to the next. **Every merge goes through
   the merge guard** (Wave 2A step 3), in every mode and wave, including merges
   run from a script, a loop, a background job or a subagent. Never run
   `gh pr merge` directly, never merge through `gh api`, and never write either
   into a script: call the guard there instead.
5. **Rate-limit awareness.** Cap concurrent review dispatches at 5. For >5 PRs,
   run in waves of 5.

## Arguments

Parse these from `$ARGUMENTS`:

| Flag | Default | Meaning |
|------|---------|---------|
| `--prs 101,102,105` | (all open) | Specific PR numbers to triage |
| `--limit N` | 10 | Max PRs to fetch when using all-open discovery. Under `--unattended`, every open PR is fetched and `N` is the most PRs taken forward to review, counted after the Wave 0 step 4b filters |
| `--repo owner/repo` | (cwd git remote) | Target repository |
| `--auto-merge` | off | Skip human gate for merge of green PRs (still sequential + CI-gated) |
| `--wait-ci` | off | Opt into the existing bounded CI waits (step 1b sub-step 5 poll, step 1c poll, **Pending base poll**, post-merge base poll). Without it every batch run, including `--unattended`, is nonblocking: pending CI is deferred, never waited on. See **Nonblocking CI decisions** |
| `--skip-fix` | off | Skip Wave 3 fix phase; just triage and merge |
| `--prefilter` | on for public repos | Force the Wave 0.5 Jev pre-filter on, including for private repos |
| `--no-prefilter` | off | Skip Wave 0.5; every PR gets a full review |
| `--sort oldest\|newest` | newest | PR selection order when using all-open discovery. `newest` (default) fetches the most recently opened PRs; `oldest` fetches the longest-open PRs and clears the backlog. Under `--unattended` it is the order of the Wave 0 step 4b walk |
| `--no-aged-slot` | off | Skip the Wave 0 aged slot. By default every all-open run also takes the longest-open PR that is more than 7 days old and is not waiting on a recorded blocker |
| `--release` | off | After all merges complete, draft release notes from PRs merged this session and offer to create a GitHub release. The operator provides the tag at the approval gate; `--auto-merge` does not bypass this gate. |
| `--unattended` | off | Run with no operator. Lands only PRs that pass **Unattended eligibility**, never calls `ask_question`, and turns anything that would prompt into SKIP `needs-human: <reason>`. See **Unattended mode** |
| `--max-lines N` | 300 | `--unattended` only: eligibility size limit, additions plus deletions |
| `--guard-paths <glob,glob,...>` | (none) | `--unattended` only: extra repo-specific globs added to the guarded-path table |

Without `--unattended`, this skill behaves exactly as it did before that flag
existed: it never merges without the existing human gates (or the existing
`--auto-merge` opt-in). `--max-lines` and `--guard-paths` only tune
`--unattended`, and preflight refuses them without it.

## Nonblocking CI decisions

This section overrides all later CI wait, poll and pending stop instructions,
including the unattended route table. Keep all non-CI gates. For each CI
decision use the shared helper in addition to existing evidence checks
(`scripts/ci_decision.py` next to this `SKILL.md`; resolve `PLUGIN_ROOT` as for
`merge_guard.py`):

    python3 "${PLUGIN_ROOT}/skills/pr-triage/scripts/ci_decision.py" --repo <owner/repo> --pr <N> --head <full head SHA> [--base <full base SHA>] [--wait-ci]
    python3 "${PLUGIN_ROOT}/skills/pr-triage/scripts/ci_decision.py" --repo <owner/repo> --base <full base SHA>   # base only

It prints one JSON object `{decision, reason, head, base, pr, repo}`. It checks
the head only unless `--base` is given; with both, the base is checked first. It
reads PR metadata, the live tip of the PR's base branch (when `--base` is given
with `--pr`) and the check runs and commit statuses of the exact SHA. It does not
check that the PR contains that tip; Wave 2A step 1c does. It
never sleeps and never mutates. Pass `--wait-ci` to it only when the run has
`--wait-ci`. Pass `--allow-empty-base` only when the base rule "the repo has no
CI on this branch" (`base_check_count` is 0) already holds; never for a head. A
nonzero exit or unparsable output is BLOCKED_UNKNOWN: fail closed.

| Decision | Meaning | Action |
|---|---|---|
| `CLEAR` | Observed CI on these SHAs is green | Continue to the next gate. Not merge permission: every other gate still applies |
| `DEFER_HEAD_CI` / `DEFER_BASE_CI` | CI pending, or no checks yet (empty defers) | DEFERRED `<reason>`; continue with independent PRs |
| `WAIT_HEAD_CI` / `WAIT_BASE_CI` | Pending, `--wait-ci` given | Run the existing bounded poll for that step, then call the helper again |
| `FIX_REQUIRED` | Head CI failed | Blocked `CI failing on head` (2B under the usual rules) |
| `BLOCKED_BASE` | Base CI failed | Stop merging into that base, as the base rules say |
| `BLOCKED_UNKNOWN` | Unreadable or unexpected | SKIP `needs-human: <reason>` under `--unattended`, else BLOCKED |
| `REVIEW_REQUIRED` | Head moved from `--head` | SKIP "head moved; re-triage" (never merge an unreviewed head) |
| `BASE_MOVED` | Base tip moved from `--base` | Re-read the tip and restart the PR's checks, counting one step 3 restart |

Where it is wired, without `--wait-ci`:

1. **Wave 0 selection, before `--limit`.** A PR whose head is `DEFER_HEAD_CI` is
   DEFERRED, not reviewed and not counted toward `--limit`, so pending CI
   never consumes quota. `FIX_REQUIRED` keeps the step 4b `CI failing on head`
   rule.
2. **Wave 2A, before step 1b's branch update and before step 2.** Call with
   `--head <fetched_sha> --base <validated_base_sha>`. Only `CLEAR` proceeds.
   Never update a branch whose head or base is not `CLEAR`.
3. **After a branch update** (step 1b sub-step 4 or step 1c): record the new
   head and DEFER the PR ("branch updated at <sha7>; CI pending"); do not poll.
   Never update the same PR twice in one run; a later run re-enters it.
4. **Immediately before the merge guard**, call again with the exact head and
   base passed to the guard. Only `CLEAR` calls the guard. No optimistic merges.
5. **Guard exit 76**: call base only on the new tip. `DEFER_BASE_CI` replaces the
   **Pending base poll**: DEFER the PR and stop merging into that base.
6. **After each merge**: call base only on `new_base_sha`. `DEFER_BASE_CI` pauses
   further merges into that base for this run; reviews, fixes, advisory issues
   and PRs into other bases continue. `BLOCKED_BASE` stops the merge loop as
   before.

With `--wait-ci`, retain the original selection and bounded polls. Still require
`CLEAR` before the merge guard. If a wait has no defined budget or expires,
defer rather than retry indefinitely. Never wait inside the guard. For a base
with an established no-CI exception, replace combined calls with a base-only
call with `--allow-empty-base`, a separate head call and fresh base tip check;
all must pass. A missing head check never gets this exception.
Every other gate, stop rule and hard constraint is unchanged. Deferred PRs are
listed in the terminal summary on one `Deferred, <reason>` line per reason with
the SHA they wait on; the next run re-enters them from Wave 0, where an
unchanged reviewed head still follows the **Review memory**.

## Unattended mode

Applies only when `--unattended` is passed. It changes the waves as follows;
every wave not named here runs unchanged.

| Wave | Under `--unattended` |
|------|----------------------|
| 0 | Step 1a refuses `--unattended` together with `--release` and validates `--guard-paths`. Step 2 stops unless the cwd repository is the target repository. Step 2a only warns when another pr-triage session is detected, without the pause; it never stops the run. Step 4 fetches every open PR (or exactly the `--prs` list). Step 4b walks them in fetch order: a PR with a failed or cancelled check on its head, one whose head has no check runs and no commit statuses at all, or one the **Review memory** holds at its current head, is Blocked, never reviewed and not counted toward `--limit`; every other PR gets the eligibility rules until `--limit` PRs are eligible. Ineligible PRs go straight to SKIP `needs-human: <rule that failed>` and are never reviewed |
| 0.5 | Skipped entirely, even with `--prefilter`. Print `Pre-filter: off (--unattended)`. No PR is ever on the Light or Deferred route |
| 1 | Review only eligible PRs, all on the Full route |
| 1.5 | Print the triage table without the approval prompt, do not wait, on any surface, and continue to 2A with eligible GREEN PRs only. Every SKIP reason from this wave (merged or closed, head moved, review failed) is written as `needs-human: <reason>` |
| 2A | Behaves as under `--auto-merge` for Full route PRs, except that every PR passes the step 1b sub-step 5 head CI poll and then step 1c before step 2 (rule 6), every PR passes the **Pre-merge re-check** immediately before the step 3 merge command (rule 7), and a PR that would need any step 1a rewrite or `gh pr edit` becomes SKIP `needs-human: closing keyword needs a rewrite`. Every stop, gate or prompt that remains (head moved, base red, pending or unreadable, where a base pending after guard exit 76 first gets the step 3 **Pending base poll** only under `--wait-ci` and is otherwise deferred, no CI reported after a merge, a conflict of any kind, a failed read, a failed merge, and any other) becomes SKIP `needs-human: <reason>` for that PR. When the loop itself stops, every PR not yet attempted becomes SKIP `needs-human: merge loop stopped: <reason>`. Lockfile conflicts get no `/fix-pr` dispatch |
| 2B | No comment is posted and no `/fix-pr` is dispatched. Each BLOCKED PR is recorded in the **Review memory** and reported with its top blocking finding |
| 2C | No batch approval. For each merged PR with at least one non-blocking finding at severity low or above, file one issue holding its non-blocking findings, after the same two dedup searches. On a dedup match, post nothing and note `existing #<n>` in the summary. Advisory-only and nit-only findings are listed in the summary and not filed |
| 3, 4 | Do not run. No aged status comment is posted |

### Unattended eligibility

Every rule must hold. Each is decided by a command's output and a table, never
by model judgment. A command that fails, or a rule that cannot be decided,
means not eligible.

| # | Rule | Decided by |
|---|------|------------|
| 1 | Not a draft and not from a fork | `isDraft` and `isCrossRepository` both exactly `false` |
| 2 | Size | `additions + deletions` is a non-negative integer at or under `--max-lines` |
| 3 | No guarded path | No changed path matches the guarded-path table below or a `--guard-paths` glob |
| 4 | CI means something for this diff | `evidence.awk` prints exactly one line, and it is `test`, `docs` or `comments`. Any other output, including empty or multi-line output, means not eligible |
| 5 | Review | Full route review returns `Decision: MERGE` (Wave 1.5 GREEN) |
| 6 | Head CI | Without `--wait-ci`, the head must be `CLEAR` under **Nonblocking CI decisions** (pending defers, never waits). With `--wait-ci`, every PR, whatever paths it touches, passes the Wave 2A step 1b sub-step 5 poll on `fetched_sha`: a nonempty list containing only `pass` or `skipping`, with `headRefOid` re-read and unchanged. It then passes step 1c before step 2, as **Wave 2A route under `--unattended`** describes. Every other outcome is the one that poll's table or step 1c defines, written as SKIP `needs-human: <reason>`. The base branch checks of Wave 2A also apply, unchanged |
| 7 | Unchanged at merge | The **Pre-merge re-check** below passes immediately before the Wave 2A step 3 merge command |

**Pre-merge re-check (rule 7).** Rules 1 to 4 are decided in Wave 0 step 4b,
but the commit that is merged can differ from the one checked there: the base
can be retargeted, the PR can be turned into a draft, or Wave 2A step 1b
sub-step 4 can update the branch. Under `--unattended`, immediately before the
Wave 2A step 3 merge command for a PR, and after every other Wave 2A step for
that PR, run:

```bash
gh pr view <N> --repo <repo> --json headRefOid,baseRefName --jq '"\(.headRefOid) \(.baseRefName)"'
```

Then run every command in Wave 0 step 4b again for that PR, in the same order,
which fetches the file list and the diff afresh and overwrites
`files-<N>.txt` and `diff-<N>.patch`. `fetched_sha` is its value at this
point: after a step 1b branch update it is the new head, so the re-check covers
the commit the run itself created.

| Output | Result |
|--------|--------|
| Any command exits nonzero, except `grep` exit 1 | SKIP `needs-human: changed since eligibility check (<command> failed)` |
| The `gh pr view` output is not exactly one line holding two fields | SKIP `needs-human: changed since eligibility check (head or base unreadable)` |
| First field differs from `fetched_sha` | SKIP `needs-human: changed since eligibility check (head <old_sha7> → <new_sha7>)` |
| Second field differs from `eligible_base` recorded in Wave 0 step 4b | SKIP `needs-human: changed since eligibility check (base <old> → <new>)` |
| The step 4b commands give any result other than eligible | SKIP `needs-human: changed since eligibility check (<step 4b reason>)` |
| The step 4b commands give eligible with a different evidence word | SKIP `needs-human: changed since eligibility check (evidence <old> → <new>)` |
| Head and base unchanged and step 4b gives eligible with the same evidence word | Run the merge command |

A SKIP here means the merge command is not run for that PR; continue with the
next PR. Wave 2A step 3 runs this check by reference; it is not repeated
anywhere else.

**Review memory.** A PR whose review returned `Decision: DO NOT MERGE` is not
reviewed again while its head is unchanged. The memory is the file
`.afk/tmp/pr-triage-memory.txt` under the repository root (the cwd, which
Wave 0 step 2 has confirmed is the target repository). It sits beside the run
dirs, so it is git-ignored wherever they are, and the run dir cleanup in
**Terminal State** never deletes it. Clearing `.afk/tmp/` only costs one repeat
review per remembered PR. It must be git-ignored in the target repository: the
skill appends to it only when `git check-ignore` confirms that.
It is read and written only with the shell commands in Wave 0 step 4b and Wave
2B. One line per entry, four space separated fields, the last running to the
end of the line:

```
<PR number> <40 character head SHA> <YYYY-MM-DD> <top blocking finding>
```

| Event | Rule |
|-------|------|
| Read (Wave 0 step 4b) | A missing or unreadable file means no memory, and the run continues. A line whose first field is not a number, second field is not 40 lowercase hex characters, or third field is not `YYYY-MM-DD` is ignored |
| Match | PR number and current `headRefOid` both equal a valid entry: Blocked `unchanged since review on <date>`, never reviewed. A new head SHA matches nothing, so that PR is eligible for review again |
| Write (Wave 2B) | One line appended per BLOCKED PR, holding the `fetched_sha` that was reviewed. Entries are never rewritten; an entry for an older head simply stops matching |
| Write failure, or the path is not git-ignored | Nothing is written; add the Note `review memory not written: <reason>` to the terminal summary. Never fatal |

**Wave 2A route under `--unattended`.** Each PR follows this one path. Step
1c is entered only from the first poll pass, and the second poll pass always
leads to step 2, so within one pass a PR cannot loop between step 1b, step 1c
and the sub-step 5 poll:

| Order | Step | Next |
|-------|------|------|
| 1 | Step 1, then step 1a | Step 1b |
| 2 | Step 1b sub-steps 1 to 4, at most one branch update | Sub-step 5 poll, first pass |
| 3 | Sub-step 5 poll, first pass, passing | Step 1c |
| 4 | Step 1c finds `ci_base` equal to `base_tip`, or `base_check_count` is 0 | Step 2 |
| 5 | Step 1c finds the green check stale: its `--auto-merge` branch, run as step 1b sub-step 4 with that sub-step's verification and step 1a rescan | Sub-step 5 poll, second pass |
| 6 | Sub-step 5 poll, second pass, passing | Step 2, never step 1c again |
| 7 | Step 2, then the **Pre-merge re-check**, then the step 3 merge guard | Step 4 on exit 0. On exit 76, the step 3 base check with its **Pending base poll**, then order 1 again, within the step 3 limit of two restarts per PR. Any other exit is the step 3 outcome |

Every branch update merges the base tip fetched immediately before it, so a PR
gets at most two updates per pass through this route (one in step 1b, one in
step 1c) and at most one per base tip. Any failure on the way is the SKIP or
BLOCKED outcome of the step where it happens, written as SKIP
`needs-human: <reason>`.

The base can move again while the second poll runs, and the run does not
re-enter step 1c in that pass. The merge guard covers this: it refuses with
exit 76 when the base tip is no longer `validated_base_sha`.

**Guarded-path table.** Matched case insensitively against each full path.
It includes every instruction-file rule from Wave 0.5 step 3.

| Rule | Examples |
|------|----------|
| Instruction files: `SKILL.md`, `AFK.md`, `CLAUDE.md`, `AGENTS.md`, segments `skills`, `agents`, `commands`, `hooks`, `prompts`, `.claude`, and `plugin.json` at root or in `.claude-plugin` | `skills/x/SKILL.md`, `src/cli/commands/run.ts` |
| CI configuration at any depth: a `.github` or `.circleci` directory, `.gitlab-ci.yml`, `azure-pipelines.yml`, `Jenkinsfile` | `.github/workflows/ci.yml`, `packages/x/.github/workflows/a.yml`, `ci/Jenkinsfile` |
| Release, publish and deploy scripts: any file whose name contains `release`, `publish` or `deploy`, at any depth | `scripts/release.mjs`, `scripts/nested/release.sh`, `release.config.js` |
| Package manifests and lockfiles | `package.json`, `pnpm-lock.yaml`, `Cargo.toml`, `go.sum`, `pyproject.toml`, `requirements.txt`, `Gemfile`, `pom.xml`, `*.lock` |
| Sensitive segments: `auth`, `oauth`, `secret(s)`, `credential(s)`, `permission(s)`, `sandbox`, `security`, as a path segment or a `.`, `_` or `-` delimited part of one | `src/auth/x.ts`, `lib/oauth-client.go`, `config/secrets.yml` |

Write it to `<run-dir>/guard.ere` with a quoted heredoc, one extended regex per
line:

```bash
cat > <run-dir>/guard.ere <<'EOF'
(^|/)skill\.md$
(^|/)(afk|claude|agents)\.md$
(^|/)(skills|agents|commands|hooks|prompts|\.claude)/
(^|/)\.claude-plugin/plugin\.json$
^plugin\.json$
^\.github/
(^|/)\.github/
(^|/)(\.circleci/|\.gitlab-ci\.yml$|azure-pipelines\.yml$|jenkinsfile$)
(^|/)(scripts?|bin|tools|ci)/[^/]*(release|publish|deploy)
(^|/)[^/]*(release|publish|deploy)[^/]*$
(^|/)(package(-lock)?\.json|npm-shrinkwrap\.json|pnpm-(lock|workspace)\.yaml|bun\.lockb?|cargo\.toml|go\.(mod|sum|work)|pyproject\.toml|setup\.(py|cfg)|requirements[^/]*\.txt|pipfile|gemfile|[^/]*\.gemspec|composer\.json|pom\.xml|(build|settings)\.gradle(\.kts)?|[^/]*\.csproj|package\.(swift|resolved)|podfile|mix\.exs|pubspec\.yaml|\.npmrc|[^/]*\.lock)$
(^|[/._-])(auth|authn|authz|authentication|authorization|oauth|secrets?|credentials?|permissions?|sandbox(es)?|security)([/._-]|$)
EOF
```

For `--guard-paths`, split the value on commas and trim each element (Wave 0
step 1a has already refused bad input), then append each glob as a regex
anchored to the full path (`**/` any directories, `**` anything, `*` and `?`
within one segment):

```bash
for g in <glob> <glob>; do
  printf '%s\n' "$g" | sed -e 's#[.+()^$|{}]#\\&#g' -e 's#?#[^/]#g' -e 's#\*\*/#@D@#g' -e 's#\*\*#@A@#g' -e 's#\*#[^/]*#g' -e 's#@D@#(.*/)?#g' -e 's#@A@#.*#g' -e 's#^#^#' -e 's#$#$#'
done >> <run-dir>/guard.ere
```

**Evidence rule (rule 4).** Write this to `<run-dir>/evidence.awk` with a
quoted heredoc. It prints `test` when any changed file is a test source file,
`docs` when every changed file is documentation, `comments` when every added
and removed line in the other files is blank or a whole-line comment in a file
type it knows, and `none` otherwise. A test source file matches the test-file
path patterns and has a source extension from the `slash`, `hash` or `dash`
lists below, so fixtures, snapshots, YAML, JSON and documentation under a tests
directory never count as test files. A comment line that holds a tool
directive (type checker, linter, coverage, formatter, bundler, build tag or
encoding marker, matched case insensitively) or a Rust `///` or `//!` doc
comment counts as code. A single-line block comment counts as a comment only
when the first `*/` after its opening `/*` ends the line. Unknown file types,
configuration formats (YAML, TOML), binary files, shebang lines and block
comment continuation lines are not decidable, so they give `none`. Known
limitation: a line inside a multi-line string or JSX text that begins with a
comment marker is misread as a comment, and the Full review is the backstop.

```awk
function flush() {
  if (path == "") return
  files++
  if (lp ~ /\.(md|mdx|markdown|rst|adoc)$/ || lp ~ /(^|\/)(license|licence|copying|notice|authors)(\.txt)?$/) { docs++; return }
  if (style != "" && (path ~ /(^|\/)(test|tests|__tests__|spec|specs)\// || path ~ /[._-](test|spec)\.[A-Za-z0-9]+$/ || path ~ /(^|\/)test_[^\/]*\.py$/ || path ~ /[a-z0-9]Tests?\.(java|kt|cs|swift|scala)$/)) tests++
  if (binary || changed == 0 || style == "" || code > 0) other++
}
function directive(s) {
  s = tolower(s)
  return s ~ /@ts-|eslint|tslint|jshint|jslint|istanbul|c8 ignore|v8 ignore|prettier-ignore|biome-ignore|deno-|webpack|turbopack|@vite|@jsx|@flow|@jest-|@vitest-|sourcemappingurl|<reference|go:|\+build|nolint|noqa|nosec|type:|pragma|pylint|mypy|pyright|ruff|fmt:|isort:|rubocop|frozen_string_literal|:nocov:|shellcheck|clippy|rustfmt|swiftlint|ktlint|phpcs|phpstan|psalm|@suppress|@generated|coding[:=]|encoding:|-\*-|vim:/
}
/^diff --git / {
  flush(); path = $0; sub(/^.* b\//, "", path); lp = tolower(path)
  binary = 0; changed = 0; code = 0; inhunk = 0; style = ""
  if (lp ~ /\.(c|h|cc|cpp|cxx|hpp|cs|go|java|js|jsx|mjs|cjs|ts|tsx|mts|cts|kt|kts|rs|scala|swift|dart|php)$/) style = "slash"
  else if (lp ~ /\.(py|rb|sh|bash|zsh|r|pl|ex|exs|tf)$/) style = "hash"
  else if (lp ~ /\.(sql|lua|hs)$/) style = "dash"
  next
}
/^Binary files / { binary = 1; next }
/^@@/ { inhunk = 1; next }
inhunk && /^[-+]/ {
  changed++; line = substr($0, 2); sub(/^[ \t]+/, "", line); sub(/[ \t\r]+$/, "", line)
  if (line == "") next
  if (directive(line)) { code++; next }
  if (style == "slash" && line ~ /^\/\/[\/!]/) { code++; next }
  if (style == "slash" && line ~ /^\/\//) next
  if (style == "slash" && line ~ /^\/\*/) { rest = substr(line, 3); i = index(rest, "*/"); if (i > 0 && i == length(rest) - 1) next }
  if (style == "hash" && line ~ /^#/ && line !~ /^#!/) next
  if (style == "dash" && line ~ /^--/) next
  code++
}
END {
  flush()
  if (files == 0) print "none"
  else if (tests > 0) print "test"
  else if (docs == files) print "docs"
  else if (other == 0) print "comments"
  else print "none"
}
```

## Execution

### Wave 0 — Preflight (inline, no dispatch)

1. Verify `gh` CLI is authenticated: `gh auth status`. **Fail closed** if not.
   Verify `gh` version is 2.41 or later (`gh --version`); versions before 2.41
   lack `--match-head-commit` and will fail at merge time. **Fail closed** if not met.
   Verify `git` version is 2.38 or later (`git --version`); versions before 2.38
   lack `merge-tree --write-tree` used in Wave 2A merge-order simulation.
   **Fail closed** if not met.
1a. **Flag check.** Stop before any fetch, naming the conflicting flags, if
    `--unattended` is combined with `--release`, or if `--max-lines` or
    `--guard-paths` is passed without `--unattended`. Under `--unattended`,
    also stop if `--guard-paths` is passed and, after splitting on commas and
    trimming each element, the value is empty, any element is empty, or any
    glob contains whitespace or the character `@` (the glob conversion uses
    `@D@` and `@A@` as placeholders). Otherwise this step does nothing.
2. Determine target repo from `--repo` flag or `gh repo view --json nameWithOwner`.
   Under `--unattended`, always run
   `gh repo view --json nameWithOwner -q .nameWithOwner` in the cwd, because
   the Wave 2A merge, branch update and checks commands act on the cwd
   repository. Stop before any fetch, in one line, if that command exits
   nonzero or prints nothing, or if `--repo` was passed and differs from its
   output when compared case insensitively.
2a. **Concurrent-run detection (warning only, in every mode).** Call
    `list_sessions` and look for another live session whose text contains the
    literal string `pr-triage`. The result is a hint and nothing more: it misses
    runs whose text lacks that string, and it matches sessions whose run ended
    hours ago. It never stops the run, skips a PR or changes a later step. What
    keeps two runs from merging at the same time is the merge guard (Wave 2A
    step 3). If a session matches, print:

    ```
    ⚠️  WARNING: another pr-triage session may be running (session <id>);
    it may be targeting this repo (<repo>). Merges are serialized by the merge
    guard, but both runs may review the same PRs and file duplicate issues.
    Continuing in 10 seconds. Press Ctrl-C to abort.
    ```

    Then call the `bash` tool with `sleep 10` and continue. Under
    `--unattended`, omit the last line of the warning, do not sleep, and
    continue at once. In every mode, add the Note
    `another pr-triage session may have been running: <id>` to the terminal
    summary. If `list_sessions` is not available in the current tool surface or
    fails, skip this step silently.
2b. **Merge guard check.** Run:

    ```bash
    python3 "${PLUGIN_ROOT}/skills/pr-triage/scripts/merge_guard.py" --check
    ```

    AFK fills in the plugin path when it loads this skill. If the path above
    still shows a variable and that variable is not set in the shell, use
    `scripts/merge_guard.py` in the directory that holds this `SKILL.md`.
    Record the literal path that worked as `<guard>`, use it in every later
    command, and write it literally into any script you generate. **Fail
    closed** if the check exits nonzero or `python3` (3.7 or later) is missing:
    stop before any review and report the error text. Never merge without the
    guard.
3. Create the per-run scratch directory used by all later waves. Generate the name
   **once** with:
   `echo ".afk/tmp/pr-triage-$(date +%Y%m%d-%H%M%S)-$(openssl rand -hex 3)"`
   Record the literal string it prints (e.g. `.afk/tmp/pr-triage-20240101-120000-a1b2c3`);
   this is the **run dir**. Use that literal string — never a shell variable — in
   every subsequent command, tool argument, and file path that references it.
   Run `mkdir -p <run-dir>` immediately. The part of its name after `pr-triage-`
   (e.g. `20240101-120000-a1b2c3`) is `<run-id>`, also always written literally.
4. Fetch open PRs:
   - If `--prs` provided: `gh pr view <N> --json number,title,headRefName,headRefOid,url,author,reviewDecision,statusCheckRollup,isDraft` for each.
   - Otherwise, without `--wait-ci`, use the list command below with `--limit 1000` instead of `<limit>`. Walk in the requested order, classifying heads until `<limit>` nondeferred candidates are found or the list ends. Apply point 1 also to explicit and aged candidates. For unattended runs use step 4b instead.
   - List command: `gh pr list --state open --limit <limit> --json number,title,headRefName,headRefOid,url,author,reviewDecision,statusCheckRollup,isDraft,createdAt`.
     This returns the most recently opened PRs first. When `--sort oldest`, add
     `--search "sort:created-asc"` to that command so the longest-open PRs are the
     ones fetched. Sorting the default result afterwards is not enough: it only
     reorders the newest `<limit>` PRs and never reaches the backlog.
   - Under `--unattended`, use this instead of the `gh pr list` command above.
     It fetches every open PR, not `<limit>` of them (step 4b applies
     `--limit` after its filters), and writes one tab separated line per PR to
     `<run-dir>/walk.tsv` in fetch order: number, `headRefOid`, the count of
     failed or cancelled checks on the head, the count of all check runs and
     commit statuses on the head, URL, author, branch, review decision, title. Add
     `--search "sort:created-asc"` for `--sort oldest`, as above.

     ```bash
     gh pr list --repo <repo> --state open --limit 1000 --json number,headRefOid,url,author,headRefName,reviewDecision,title,statusCheckRollup --jq '.[] | [(.number | tostring), .headRefOid, ([.statusCheckRollup[]? | select(((.conclusion // "") | IN("FAILURE", "CANCELLED", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED")) or ((.state // "") | IN("FAILURE", "ERROR")))] | length | tostring), ([.statusCheckRollup[]?] | length | tostring), .url, .author.login, .headRefName, .reviewDecision, .title] | join("\t")' > <run-dir>/walk.tsv
     ```

     A nonzero exit stops the run before any review, in one line. If
     `walk.tsv` holds 1000 lines, the list may be truncated: continue, and add
     the Note `open PR list may be truncated at 1000` to the terminal summary.
     With `--prs`, write the same line for each named PR in the order given,
     using `gh pr view <N> --repo <repo>` with the same `--json` fields and the
     same `--jq` expression without its leading `.[] | `, appended with `>>`.
     A check still running has no conclusion yet: it is not counted as
     failed, but it is counted in the fourth field, so a PR whose checks are
     all still running is kept.
   Record each PR's `headRefOid` as `fetched_sha` for later staleness checks.

   **Base name rule (every mode and wave).** A branch name can hold characters
   the shell would run, and later commands contain `<base>`. Take `<base>` and
   `eligible_base` only from the output of this command, never from another read:

   ```bash
   gh pr view <N> --repo <repo> --json baseRefName --jq '.baseRefName | if test("^-|[\\x22\\x27\\x60$&|;<>(){}!#]") then "refused base name" else . end'
   ```

   If it prints `refused base name`, exits nonzero, or does not print exactly
   one nonempty line, put no base name in any command and move that PR to SKIP
   with reason "base branch name refused or unreadable" (under `--unattended`,
   `needs-human: base branch name refused or unreadable`), then continue with
   the other PRs. The merge guard refuses the same characters. The rule is
   applied in step 4b, at the start of Wave 2A and in Wave 3 step 2.
4a. **Aged slot (all-open discovery only).** Skip this step when `--prs`,
    `--no-aged-slot` or `--sort oldest` was given (`--sort oldest` already starts
    from the longest-open PRs). Step 4 fetches only the newest `<limit>` PRs, so
    a PR that falls out of that window is never fetched again, even after the
    fix a review asked for has been pushed to it. This step puts one such PR
    back into every run.
    1. Compute the cutoff, 7 days before today in UTC:
       `date -u -v-7d +%Y-%m-%d 2>/dev/null || date -u -d '7 days ago' +%Y-%m-%d`
       (the first form is BSD and macOS, the second GNU). Record the literal date
       it prints, for example `2024-01-08`.
    2. Fetch the longest-open candidates, substituting that literal date:
       `gh pr list --state open --limit 10 --search "sort:created-asc draft:false created:<2024-01-08" --json number,title,headRefName,headRefOid,url,author,reviewDecision,statusCheckRollup,isDraft,createdAt,comments`
    3. For each candidate, find its **marker**: the most recent comment whose
       first line starts with `pr-triage:` once any leading `#` characters and
       spaces are ignored (some runs post it as a heading). This skill writes
       two kinds:
       `pr-triage: <n> blocking findings @ <sha7>` in Wave 2B, and
       `pr-triage: aged PR status @ <sha7> (next: agent)` or `(next: maintainer)`
       after Wave 3. A candidate is **waiting**, and is passed over, only when
       all three of these hold:
       - the marker's `<sha7>` equals the first 7 characters of the candidate's
         current `headRefOid` (nothing has been pushed since);
       - the marker is the newest comment on the PR (nobody has replied since);
       - the marker says `next: maintainer`, or it is less than 7 days old.

       A candidate with no marker is not waiting.
    4. Take the first candidate, oldest first, that is not waiting. If it is
       already in the step 4 list, mark that entry **aged**. Otherwise append it,
       record its `headRefOid` as `fetched_sha` like the others, and mark it
       **aged**; the batch may then hold `<limit> + 1` PRs.
    5. If the command in step 2 fails, or every candidate is waiting, continue
       without an aged PR. Never stop the run because of this step.

    At most one PR is marked aged per run. Report the outcome in the manifest
    footer (step 6), and show `(aged)` after that PR's number in every table
    this run prints.
4b. **Unattended walk and eligibility (`--unattended` only).**
    1. Classify every fetched PR, keeping fetch order. Copy the **Review
       memory** into the run dir first, so a missing or unreadable file
       becomes an empty one, then write the classifier with a quoted heredoc
       and run it:

       ```bash
       cat .afk/tmp/pr-triage-memory.txt > <run-dir>/memory.txt 2>/dev/null || : > <run-dir>/memory.txt
       cat > <run-dir>/walk.awk <<'EOF'
       BEGIN { while ((getline line < sf) > 0) { n = split(line, s, " "); if (n >= 4 && s[1] ~ /^[0-9]+$/ && length(s[2]) == 40 && s[2] !~ /[^0-9a-f]/ && s[3] ~ /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]$/) seen[s[1] " " s[2]] = s[3] } }
       { if ($3 != "0") print $1 "\tci"; else if ($4 == "0") print $1 "\tnochecks"; else if (($1 " " $2) in seen) print $1 "\tseen\t" seen[$1 " " $2]; else print $1 "\tcandidate" }
       EOF
       awk -F'\t' -v sf=<run-dir>/memory.txt -f <run-dir>/walk.awk <run-dir>/walk.tsv > <run-dir>/walk-class.tsv
       ```

       | Second field | Result |
       |--------------|--------|
       | `ci` | Blocked `CI failing on head`; not reviewed |
       | `nochecks` | Blocked `no checks on head`: no check run and no commit status on the head, so the Wave 2A poll could never pass; not reviewed |
       | `seen` | Blocked `unchanged since review on <third field>`; not reviewed |
       | `candidate` | Without `--wait-ci`, classify the head before counting this PR. Only `CLEAR` goes to sub-step 2, otherwise use the decision table and continue the walk. With `--wait-ci` go directly to sub-step 2. |

       A Blocked PR never counts toward `<limit>`; only candidates can.

       If `awk` exits nonzero, or `walk-class.tsv` does not hold exactly one
       line per line of `walk.tsv`, stop the run before any review, in one line.
    2. Take the candidates in order. With all-open discovery, stop once
       `<limit>` PRs are eligible; the candidates after that point are **not
       reached**, are not reviewed, and appear in the terminal summary only as
       a count. The PR marked **aged** by step 4a is checked even when not
       reached, so the batch may hold `<limit> + 1` PRs as step 4a allows. With
       `--prs`, every candidate is checked. For each PR checked, run these in
       order and stop at the first rule that fails (see **Unattended mode**):

    ```bash
    gh pr view <N> --repo <repo> --json isDraft,isCrossRepository,additions,deletions --jq '"\(.isDraft) \(.isCrossRepository) \(.additions + .deletions)"'
    gh pr diff <N> --repo <repo> --name-only > <run-dir>/files-<N>.txt
    grep -Ei -f <run-dir>/guard.ere <run-dir>/files-<N>.txt
    gh pr diff <N> --repo <repo> > <run-dir>/diff-<N>.patch
    awk -f <run-dir>/evidence.awk <run-dir>/diff-<N>.patch
    ```

    | Output | Result |
    |--------|--------|
    | Any command exits nonzero, except `grep` exit 1 | SKIP `needs-human: eligibility unreadable (<command>)` |
    | First field `true` | SKIP `needs-human: draft` |
    | Second field `true` | SKIP `needs-human: fork` |
    | The `gh pr view` output is anything other than exactly one line of three fields `false`, `false` and a non-negative integer (for example empty, `null`, a missing field or extra output) | SKIP `needs-human: eligibility unreadable` |
    | Third field above `--max-lines` | SKIP `needs-human: size <n> > <max>` |
    | `grep` exits 0 | SKIP `needs-human: guarded path <first matching path>` |
    | `awk` prints exactly the one line `none` | SKIP `needs-human: no test, docs-only or comment-only evidence` |
    | `awk` prints exactly one line, and it is `test`, `docs` or `comments` | Eligible; record the evidence word |
    | Any other `awk` output, including empty or multi-line output | SKIP `needs-human: eligibility unreadable` |

    Do not read the diff files yourself. Show the result in a column of the
    manifest table. For each eligible PR, also run the **Base name rule**
    command from step 4 and record its output as `eligible_base`; a PR that
    fails the rule gets the SKIP it names. The
    **Pre-merge re-check** compares against `eligible_base` and `fetched_sha`.
    A PR that fails this rule does not count toward `<limit>`. The manifest
    table in step 6 lists only the PRs checked in sub-step 2; Blocked PRs and
    PRs not reached appear only in the terminal summary.
5. If 0 PRs found, report Done with "No open PRs to triage" and stop.
   Under `--unattended`, when PRs were fetched but none is eligible, skip to
   the terminal summary instead, so the Blocked and Needs you lines are reported.
6. Print the PR manifest table to the operator:

```
## PR Triage — <repo> — <N> open PRs

| # | Title | Author | Branch | CI | Review |
|---|-------|--------|--------|----|--------|
| 101 | Fix auth timeout | dependabot | fix/auth | ✅ | APPROVED |
| 102 | Add dark mode | griffin | feat/dark | ❌ | CHANGES_REQUESTED |
| ... | ... | ... | ... | ... | ... |

Aged slot: #<N> (open <D> days) / none eligible (<K> waiting) / skipped (<reason>)

Proceeding to parallel review wave...
```

### Wave 0.5 — Jev pre-filter (inline, optional, fail-open)

Decide how much review each PR gets before paying for it. Jev (TypeSafe AI's
judgment engine, exposed by the `jev` MCP server) reads each PR's diff
server-side and answers three narrow questions with calibrated probabilities.
The diffs never enter this session's context.

**Jev only decides whether a PR is reviewed now, how deeply, and in what order.**
It never marks a PR GREEN or BLOCKED: those still come only from a `/review`
verdict, and every merge keeps its gate. Jev judges what a diff looks like, not
whether it is correct.

Under `--unattended` this wave is skipped entirely (see **Unattended mode**).

**Run only when all of these hold**, otherwise print
`Pre-filter: off (<reason>)` and go straight to Wave 1 with every PR on the
Full route:

- `mcp__jev__jev_triage` is in your tool list.
- `--no-prefilter` is not set.
- The repo is public (`gh repo view <repo> --json visibility`), or
  `--prefilter` is set. Private repos are off by default because the pre-filter
  sends their diffs to TypeSafe's API.

**Steps:**

1. For each PR write its title, body, changed-file list, and diff to
   `<run-dir>/<N>.txt` under the current working directory, using shell
   redirection only (for example
   `{ gh pr view <N> --repo <repo> --json title,body,files --jq '.title, .body, (.files[].path)'; gh pr diff <N> --repo <repo>; } > <run-dir>/<N>.txt`).
   Do not read these files yourself. They must sit under the working directory,
   because the Jev server only reads paths below the directory it started in.
2. Make **one** `mcp__jev__jev_triage` call with one item per PR
   (`{ "id": "<N>", "path": "<run-dir>/<N>.txt" }`),  
   `yes_at_or_above: 0.85`, `no_at_or_below: 0.2`, and these questions:
   - `trivial` (check): "Does this pull request change only documentation,
     comments, formatting, lockfiles, or dependency version numbers, with no
     change to executable logic, configuration behavior, tests, or files that
     drive agent or tool behavior (such as skill definitions, agent prompts,
     command files, hook configurations, or plugin manifests)?"
   - `ready` (check): "Does this pull request look like finished work that is
     ready for review, with no WIP or draft markers, placeholder code, or TODOs
     describing unfinished parts of the change?"
   - `risk` (score), levels lowest first:
     0. "Touches no security-sensitive or widely shared code."
     1. "Touches internal code shared by several modules."
     2. "Touches a public API, persistence or migrations, or concurrency."
     3. "Touches authentication, credentials, permissions, secret handling, or payments."
3. Before routing, run a deterministic instruction-file check for every PR
   (without sending anything to Jev):

   ```bash
   gh pr diff <N> --repo <repo> --name-only
   ```

   If this command exits with a nonzero status for a PR, mark that PR
   `override: instruction-file` and route it Full instead of Light, subject to
   the Deferred precedence in step 4.

   A PR is an **instruction-file PR** if any returned path matches a rule below.
   All matching is case insensitive; directory rules match any path segment:

   | Matching rule | Examples |
   |---------|----------|
   | `SKILL.md` (any directory) | `skills/pr-triage/SKILL.md` |
   | `AFK.md`, `CLAUDE.md`, `AGENTS.md` (any directory) | `AFK.md`, `docs/CLAUDE.md` |
   | Any directory segment named `skills`, `agents`, or `commands` | `skills/review/SKILL.md`, `plugins/x/agents/reviewer.md` |
   | Any directory segment named `hooks`, `prompts`, or `.claude` | `hooks/pre-tool.md`, `.claude/commands/review.md`, `.claude/settings.json` |
   | `plugin.json` directly inside any `.claude-plugin` directory, or `plugin.json` at repository root | `.claude-plugin/plugin.json`, `plugin.json` |

   In a prompt-only repository these files are the program; a diff that only
   touches them scores as trivial to Jev but requires a Full review.
   Mark every instruction-file PR with `override: instruction-file`.

   **This override only has an effect when the prefilter runs.** Otherwise,
   every PR already goes Full. When it runs, the override replaces only the
   `trivial` verdict for routing purposes; it does not replace the `ready`
   verdict or the Deferred rule.

4. Route each PR:

   | Route | Rule | Override | Wave 1 treatment |
   |-------|------|----------|------------------|
   | **Light** | `trivial` verdict is yes AND `risk` score < 1.0 | None | `skill review <pr-url> --light`, model `sonnet` |
   | **Deferred** | (`isDraft` is true OR `ready` verdict is no) AND the PR was not named in `--prs` | Applies even with `override: instruction-file` | Not reviewed; lands in SKIP with reason `deferred` |
   | **Full** | Everything else, including every PR whose item errored | `instruction-file`: forced Full regardless of `trivial` verdict | Unchanged: `skill review <pr-url>`, model `claude-opus-4-6` |

   If a PR matches both Light and Deferred, Deferred wins.
   The PR marked **aged** in Wave 0 step 4a is routed as if it had been named in
   `--prs`: it is never Deferred and it always takes the Full route.
   If a PR carries `override: instruction-file`, Full wins over Light (Deferred
   still wins over Full for draft or not-ready PRs not named in `--prs`).
5. **Fail open.** If the Jev call errors, the server refuses the paths, or an
   item returns an `error` (for example a diff over Jev's size limit), that PR
   goes Full. If the step 3 path check exits with a nonzero status, mark that PR
   `override: instruction-file` so it goes Full instead of Light, subject to
   the Deferred precedence in step 4. Never retry by passing the diff as `text`:
   that pulls it into context, which is what this wave exists to avoid.
6. Print the routing table under the manifest, then continue to Wave 1 without
   waiting. Routing is read-only, and the operator can pull any deferred PR back
   in at Wave 1.5.

```
## Pre-filter (Jev)

| # | Route | P(trivial) | P(ready) | Risk (0-3) | Override |
|---|-------|------------|----------|------------|----------|
| 101 | Light | 0.93 | 0.97 | 0.2 | — |
| 102 | Full | 0.04 | 0.91 | 2.6 | — |
| 105 | Full | 0.91 | 0.95 | 0.1 | instruction-file |
| 108 | Deferred | 0.01 | 0.12 | 1.1 | — |
```

### Wave 1 — Parallel Review (subagent fan-out)

Dispatch one `agent` call per PR on the Full or Light route, in parallel.
Deferred PRs are not dispatched. When Wave 0.5 ran, dispatch in descending
`risk` order so the riskiest PRs are reviewed first if the session is cut short.
A PR with no `risk` score (its item errored) counts as highest risk.

- Full route: `skill review <pr-url>`, model `claude-opus-4-6`
- Light route: `skill review <pr-url> --light`, model `sonnet`
- Cap at 5 concurrent agents. If >5 PRs, run sequential waves of 5 (dispatch the first batch, await all results, then dispatch the next batch).
- These are read-only reviews — no `isolation: "worktree"` needed.

**For each review result, extract:**
- The `Decision: MERGE / DO NOT MERGE` verdict line
- The blocking findings count and severity breakdown
- The full findings list (including non-blocking advisory/low/nit findings)

### Wave 1.5 — Triage Gate (inline, no dispatch)

**Re-fetch PR state before classifying.** For every PR that was reviewed (Full or
Light route), run
`gh pr view <N> --json state,headRefOid,mergedAt,closedAt`.
- `state` is `MERGED` or `CLOSED` → put the PR into **SKIP** with reason
  (e.g. "merged elsewhere by @actor at <mergedAt>"). Do not classify it further.
- `headRefOid` differs from the `fetched_sha` recorded in Wave 0 → the head
  moved after the review started. Mark the review **stale** and put the PR into
  **SKIP** with reason "head moved (<old_sha7> → <new_sha7>); re-triage to
  review the new head".

Classify each remaining PR into exactly one bucket based on the review verdict:

| Bucket | Criteria |
|--------|----------|
| **GREEN** | `Decision: MERGE` — zero blocking findings |
| **BLOCKED** | `Decision: DO NOT MERGE` — has blocking findings. Dispatch `/fix-pr` to address them. |
| **SKIP** | PR already merged/closed during review, review failed/timed out, or deferred by the Wave 0.5 pre-filter (not reviewed) |

Present the triage table to the operator:

```
## Triage Results

| # | Title | Bucket | Blocking | Summary |
|---|-------|--------|----------|---------|
| 101 | Fix auth timeout | 🟢 GREEN | 0 | Clean — 2 low, 1 nit |
| 102 | Add dark mode | 🔴 BLOCKED | 2 high | Missing error handling in theme.ts:41, untested edge case |
| 103 | Bump deps | 🟢 GREEN | 0 | Dep-bump, no issues |
| 104 | Refactor auth | 🔴 BLOCKED | 1 critical | API contract change needs fix |
| 108 | WIP: new exporter | ⚪ SKIP | — | Deferred by pre-filter (P(ready) 0.12), not reviewed |

### Proposed actions:
- **Merge:** #101, #103 (sequential, CI-gated)
- **Comment:** Post blocking findings to each BLOCKED PR before fix dispatch
- **Fix:** #102, #104 (dispatch /fix-pr, push after test gate)
- **Aged status:** if #102 (aged) is still unmerged when this run ends, post its blocker and next action as a PR comment
- **Issue (advisory):** #101 has 2 low findings, #103 has 1 nit — track after merge

Awaiting your approval to proceed. Reply with:
- "go" or "yes" — execute all proposed actions
- "merge only" — only merge green PRs
- "fix only" — only fix blocked PRs
- "skip <number>" — exclude a specific PR
- "include <number>" — full-review a deferred PR now, then re-present this table
- Any custom instruction
```

Under `--unattended`, omit the approval prompt, do not wait, and continue to
Wave 2 as **Unattended mode** describes; the rest of this section does not apply.

**Wait for operator approval** via `ask_question` before proceeding to Wave 2.
If on a non-interactive surface (daemon, one-shot), **stop here** — emit the
triage table as the terminal artifact and report Done.

**Re-fetch after approval.** The operator may take minutes or hours to respond.
After approval returns, re-fetch every PR still in GREEN or BLOCKED:
`gh pr view <N> --json state,headRefOid`.
- `state` is `MERGED` or `CLOSED` → move to SKIP; report
  "#<N> was <merged/closed> while waiting for approval".
- `headRefOid` differs from `fetched_sha` → move to SKIP with reason
  "head moved after review; re-triage needed".
If any PR moved, re-print the updated triage table before proceeding.

### Wave 2 — Execute Buckets (sequential, human-gated)

Execute buckets in this order: Merge → Fix. Each bucket is a sequential
sub-wave. Never overlap buckets.

#### 2A — Merge Green PRs

Under `--unattended`, every stop, gate and prompt below resolves as **Unattended
mode** describes; the merge itself follows the `--auto-merge` path.

**Read the base name first.** Run the **Base name rule** command (Wave 0 step 4)
for every GREEN PR and drop each PR that fails it to SKIP. `<base>` below is the
output for the first GREEN PR that remains. If none remains, skip the rest of 2A.

**0. Plan a conflict-minimizing merge order (local, no writes to any remote).**
Merging green PRs in arbitrary order lets an early merge knock a later,
otherwise-clean PR into conflict, which then costs a rebase, a gate re-run, and
often a second rebase when the next sibling lands. Simulate the batch first:

```bash
git fetch origin <base> && for n in <green PRs>; do git fetch origin pull/$n/head:refs/pr-sim/<run-id>/$n; done
sim=$(git rev-parse origin/<base>)
# For each PR, smallest diff first (gh pr view <N> --json additions,deletions):
if tree=$(git merge-tree --write-tree "$sim" refs/pr-sim/<run-id>/<N>); then
  sim=$(git commit-tree "$tree" -p "$sim" -p refs/pr-sim/<run-id>/<N> -m sim)   # clean → keep in order
else
  : # conflicts with the batch so far → move <N> to the END of the order
fi
```

Merge in the resulting order: clean PRs first, conflicting ones last. A PR that
conflicts in simulation is still attempted last (its conflict may be with a PR
the operator later declines), and goes to BLOCKED by step 1 if it really does
conflict. Show the planned order and the simulated conflicts in the merge
confirm. Requires git ≥ 2.38 (`merge-tree --write-tree`), enforced by Wave 0
preflight. Keep the `refs/pr-sim/<run-id>/*` refs until the merge loop below has
finished, because step 1 reuses `refs/pr-sim/<run-id>/<N>` to classify conflicts. Delete
them only when the merge loop has ended for good: after the last PR in the order
has been handled (merged, skipped or moved to BLOCKED), or when the run ends
while the loop is stopped and not resumed:
`git for-each-ref --format='delete %(refname)' refs/pr-sim/<run-id>/ | git update-ref --stdin`.

**Before the first merge**, check that the base branch is green:
run
`gh api repos/{owner}/{repo}/git/ref/heads/<base> --jq .object.sha` to get its
current tip `<base_sha>` (not `baseRefOid`, which can be an older commit), then
`gh api repos/{owner}/{repo}/commits/<base_sha>/check-runs`.
Also read
`gh api repos/{owner}/{repo}/commits/<base_sha>/status --jq '{state, total_count}'`.
If any of these reads fails, stop the merge loop with the error text; do not merge.
Record the sum of check runs `total_count` and status `total_count` as
`base_check_count`. That value and `validated_base_sha` belong to one base name:
everywhere in this skill they mean the values for the current `<base>`, never
those of another base. `base_check_count` is the last nonzero sum read for that
base in this run, by any step, and is 0 only if every such read gave 0.
Initialize `merged_paths` to an empty set before the first
such check in the run; a repeat of this check keeps it.
When status `total_count` is above 0, treat `state` of `failure` or `error` as
failing and `pending` as pending in the rule below. Ignore status `state` when
its `total_count` is 0.
- `base_check_count` is 0: the base has no check runs or commit statuses, so the
  repo has no CI on this branch. Treat the base as green and proceed. Do not wait
  for checks to appear. Record once per base in the terminal summary: "base treated as
  green: no check runs or commit statuses at <base_sha7>". Do not repeat this
  note after each merge.
- The sum is 0 but `base_check_count` is above 0: CI has not registered this tip
  yet. Treat the base as pending in the rule below, unless **Confirmed no CI
  run** applies.
- Without `--wait-ci`, if pending and not failing, DEFER merges into this base and continue independent work. Never solicit confirmation to bypass pending CI.
- Otherwise, if any required workflow on `<base_sha>` is failing or still
  pending, or the combined status is failing or pending by the rule above,
  **stop the merge loop** and report: "Base branch <base> is red or
  pending at <base_sha7>; not merging until it is green." Resume only after the
  operator confirms the base is clean.

**Confirmed no CI run.** Some tips never get checks, for example after a
docs-only merge with path-filtered CI. When this check is repeated on a resume
or in Wave 3 step 2, and the sum is 0 while `base_check_count` is above 0, ask
the operator before stopping:
`"<base> is at <base_sha> with no check runs or commit statuses. Confirm that this exact commit will get no CI run? (y/n)"`
On yes, read the tip and both endpoints again. If the tip is still `<base_sha>`
and the sum is still 0, treat the base as green, keep `base_check_count`, and
add the SHA to terminal Note 5 as confirmed by the operator. If either changed,
repeat this check. On any other answer, no answer or a failed read, stop the
merge loop. A confirmation holds for the rest of the run, for that base and SHA
only, while the sum stays 0. It never covers a tip that has any check run or
commit status. `--auto-merge` never answers this question, and `--unattended`
never asks it.

When the base is green or treated as green, record `<base_sha>` as
`validated_base_sha`. The merge guard merges only while this is still the base
tip. Set it only from a base check that passed, never from a plain read of the
current tip.

For each GREEN PR in that order, **sequentially** (never parallel):

1. Refresh the local base ref with `git fetch origin <base>`. A sibling merge
   earlier in this loop moved the remote base, and every later `origin/<base>`
   in this iteration must see it. Then re-check state and mergeability:
   `gh pr view <N> --json state,headRefOid,mergeable,mergeStateStatus`.
   - `state` is not `OPEN` → SKIP ("merged/closed by another actor"); **continue**
     to the next PR instead of stopping the merge loop.
   - `headRefOid` differs from `fetched_sha` → do not merge automatically.
     Inform the operator: "#<N> head moved (<old_sha7> → <new_sha7>) after
     review; the new commits are unreviewed. To proceed safely, re-triage."
     **Gate:** if the operator explicitly names the new SHA and approves merging
     it unreviewed, refresh the local ref with
     `git fetch origin +pull/<N>/head:refs/pr-sim/<run-id>/<N>` and read `headRefOid`
     again. Require both it and `git rev-parse refs/pr-sim/<run-id>/<N>` to equal the
     approved `<new_sha>`; on failure or another move, SKIP. On success set
     `fetched_sha` to `<new_sha>` and continue to step 1a, not directly to merge.
     Keep "merged unreviewed SHA <new_sha7>" for the terminal summary if merged.
     This approval accepts only the head change; step 2 still confirms the final
     merge message and PR body edit. `--auto-merge` never bypasses this head
     approval. Allow this exception only once per PR per run, including entries
     from step 1b sub-step 4; a second head change means SKIP and re-triage.
     Without explicit approval, move to SKIP.
   - `mergeable` is `UNKNOWN` → GitHub is still computing mergeability after a
     sibling merge. Poll: re-run `gh pr view <N> --json mergeable` every 10 s,
     up to 3 minutes (18 attempts). If `mergeable` resolves to `MERGEABLE`,
     continue. If it resolves to `CONFLICTING`, apply the conflict rule below. If
     it has not resolved after 3 minutes, SKIP with reason "mergeable UNKNOWN
     after 3 min; re-run pr-triage to retry."
   - Not mergeable (`CONFLICTING`) — classify the conflict before routing:
     To discover which paths conflict, run:
     `git merge-tree --write-tree --name-only origin/<base> refs/pr-sim/<run-id>/<N>`
     This exits 1 on conflict and prints the tree OID on the first line followed
     by one conflicted path per line, up to the first blank line.
     - **Lockfile or generated-file conflict only** (every conflicted path matches
       a known lockfile or generated pattern: `package-lock.json`, `yarn.lock`,
       `pnpm-lock.yaml`, `*.lock`, or any file listed under `linguist-generated`
       in `.gitattributes`): under `--auto-merge`, treat as a fix-and-re-verify
       item. Dispatch a single `/fix-pr <N>` agent (after 2A completes, alongside
       other BLOCKED PRs in Wave 2B) with the instruction: "resolve the lockfile
       or generated-file conflict by rebasing onto the current base and
       regenerating (check AFK.md / CLAUDE.md / CONTRIBUTING for a regenerate
       command; agent-afk uses `pnpm regen:generated`); do not hand-edit the
       generated content." This `/fix-pr` dispatch pushes to the PR branch
       without a per-PR gate: it inherits the `--auto-merge` bypass, the same
       as every Wave 2B `/fix-pr` dispatch under `--auto-merge`. Without
       `--auto-merge`, move to BLOCKED and inform the operator with the same
       fix guidance.
     - **Semantic conflict** (any conflicted path is not a lockfile or generated
       file): move to BLOCKED bucket and inform operator.
1a. **Closing-keyword check.** A PR can say `Refs #I` in its body because it
   only partly fixes issue `#I` while one of its commits still says
   `Closes #I`. A default merge carries that text onto the base and GitHub
   closes the issue. Before every merge:
   1. List the closing references in the PR title, body and every commit message:
      `gh pr view <N> --json title,body,commits --jq '.title, .body, (.commits[] | .messageHeadline, .messageBody)' > <run-dir>/closing-scan-<N>.txt`
      Capture stderr and exit status separately. If this read exits nonzero,
      do not merge; move the PR to BLOCKED with the error text. Only after a
      successful read, scan the saved file:
      `grep -Eio '\b(close[sd]?|fix(e[sd])?|resolve[sd]?):?[[:space:]]+([[:alnum:]_.-]+/[[:alnum:]_.-]+#|https://github\.com/[[:alnum:]_.-]+/[[:alnum:]_.-]+/issues/|#)[0-9]+' <run-dir>/closing-scan-<N>.txt`
      Grep exit 1 means no matches; any other nonzero exit means BLOCKED with
      the error text, not permission to merge. Also read
      `gh pr view <N> --json closingIssuesReferences --jq '[.closingIssuesReferences[].number]'`,
      which lists issues linked through the PR body or the Development sidebar
      but not issues named only in commit messages. For this read and every
      `gh issue view` and `allow_squash_merge` read below, capture stderr and
      exit status; on nonzero exit or malformed output, do not merge and move
      the PR to BLOCKED with the error text. Ignore references that name a
      different repository.
   2. For each issue `#I` found, decide whether this PR fully addresses it.
      Read `gh issue view <I> --json title,body` and compare it with the PR
      body, the Wave 1 review result and the diff. Count `#I` as **partial**
      if any of these holds: the PR body mentions `#I` only with a non-closing
      word (`Refs`, `Part of`, `Related to`) while the title or a commit closes
      it; the PR body or the review says part of `#I` is deferred, left out or out of
      scope; `#I` lists separate items and the diff does not address every
      one. When the evidence is unclear, count it as partial: an issue left
      open by mistake is cheap to close by hand, while a wrongly closed one
      hides unfinished work.
   3. No partial issues: step 3 uses the default message. Continue to step 1b,
      except an accepted update rescan returns to step 1b sub-step 5.
   4. One or more partial issues: never use the default merge message.
      Under `--unattended`, write nothing: move the PR to SKIP
      `needs-human: closing keyword needs a rewrite` and go to the next PR.
      The rest of this sub-step and the gate below never run unattended.
      Otherwise read
      `gh api repos/{owner}/{repo} --jq .allow_squash_merge` under the fail
      closed read rule above, then build an explicit message:
      - Write the subject to `<run-dir>/merge-subject-<N>.txt`, starting from
        `<PR title> (#<N>)`. Rewrite every closing reference to a partial issue
        as `Refs #I`, preserving a sensible description and the PR number suffix.
        For example, `Fix #12: handle empty input (#34)` becomes
        `Handle empty input (Refs #12) (#34)`. Fully addressed references stay.
      - Write the body to `<run-dir>/merge-body-<N>.md`: the PR body, with every
        closing reference to a partial issue rewritten to `Refs #I`. References
        to fully addressed issues stay as they are. Add any other operator merge
        rule (for example a co-author trailer) to this same file.
      - Before step 2, re-run the `grep -Eio` pattern from sub-step 1 on both
        the subject file and the body file. Confirm neither contains a closing
        reference to a partial issue; otherwise correct the files before proceeding.
        Apply the same grep exit status rules from sub-step 1 to both file scans.
      - If a closing reference to a partial issue appears in the **PR body**,
        also write the rewritten body to `<run-dir>/pr-body-<N>.md` and, at
        merge time, run `gh pr edit <N> --body-file <run-dir>/pr-body-<N>.md`
        before the merge command. GitHub closes issues linked from the PR body
        no matter what the merge commit says. This edit shares the step 2 merge
        gate, including its `--auto-merge` bypass and Light route exception.
        If `gh pr edit` exits nonzero, do not merge; move the PR to BLOCKED with
        the error text.
      - If a closing reference to a partial issue appears in a **commit
        message**, the merge must use `--squash`: `--merge` and `--rebase` put
        the original commits on the base unchanged, so their keywords still
        close the issue. If `allow_squash_merge` is `false`, do not merge:
        move the PR to SKIP with reason
        "commit closes partial issue #I and squash merge is disabled; reword
        the commit, then re-run", and inform the operator.
      - If a partial issue is in `closingIssuesReferences` but no closing
        keyword for it appears in the PR body, it is linked through the
        Development sidebar, which `gh pr edit` cannot remove. Move the PR to
        SKIP with reason "issue #I is linked to close on merge; unlink it on
        GitHub, then re-run", and inform the operator.
   **Gate:** the rewritten message is part of the merge decision. Without
   `--auto-merge` (and always for Light route PRs), step 2 shows the rewritten
   subject, the full body file, the list of rewritten references and any PR body edit
   in the merge prompt. Under `--auto-merge`, record the same in the terminal
   summary for that PR: "#<N> merged with rewritten message: <rewritten
   references>; PR body edited: yes/no", followed by the rewritten subject and
   body file contents.
1b. **Fresh-base CI for ratchet and baseline files.** A PR whose checks passed
   on an older base can still break the base when it merges, if it touches a
   file whose correct content depends on the base (a ratchet count, a
   generated baseline, a snapshot) or a file a sibling merged earlier in this
   run. Such a PR needs a CI run on the current base before it merges.
   1. List the PR's changed paths:
      `git diff --name-only origin/<base>...refs/pr-sim/<run-id>/<N>`.
   2. A path is a **ratchet or baseline path** if either row below matches:

      | Source | Matches when |
      |--------|--------------|
      | Repo docs | The path is listed under `linguist-generated` in `.gitattributes`, or AFK.md, CLAUDE.md or CONTRIBUTING names it (or a directory or glob containing it) as generated, ratchet or baseline content, or as the output of a documented regenerate or baseline-update command (the same search Wave 2B uses). |
      | This run | The path is in `merged_paths`, the set of paths changed by PRs merged earlier in this run (step 4 records it; empty before the first merge). |

      If no path matches, go to step 1c. Under `--unattended`, go to sub-step 5
      instead, so every PR passes the head CI poll (eligibility rule 6).
   3. First, if `base_check_count` is 0, go directly to step 2 without updating
      the branch. Record "#<N> touches <matched paths>; no CI in repo, merged
      without a fresh-base run" in the terminal summary only if merged.
      Under `--unattended`, go to sub-step 5 instead of step 2 here.
      Otherwise, if `git merge-base --is-ancestor origin/<base> refs/pr-sim/<run-id>/<N>` exits 0,
      the branch already contains the current base: skip to sub-step 5.
      Otherwise the branch must be updated.
   4. Update the branch with `gh pr update-branch <N>` only after the gate below.
      This pushes a merge commit to the PR branch. Without `--auto-merge` (and
      always for Light route PRs), ask the operator first:
      `"#<N> touches <matched paths> and is behind <base>. Update its branch with <base> (pushes a merge commit) and wait for CI before merging? (y/n)"`
      Under `--auto-merge` the update runs without this prompt: it inherits the
      `--auto-merge` bypass, the same as the Wave 2B `/fix-pr` pushes. Record
      "#<N> branch updated with <base> at <current_base_sha7>" in the terminal
      summary only after a successful update, taking `<current_base_sha7>` from
      `git rev-parse --short origin/<base>` in this iteration.
      If the operator declines, move the PR to SKIP with reason "needs a CI run
      on the current base". After approval (or its permitted bypass), immediately
      before `gh pr update-branch <N>`, run `git fetch origin <base>`, record
      `expected_base_sha` from `git rev-parse origin/<base>`, and record
      `expected_tree` from
      `git merge-tree --write-tree <fetched_sha> <expected_base_sha>`.
      On any of these command failures, do not update and apply the "head moved"
      rule from step 1 as qualified below. If the update command fails (for
      example a conflict, or a fork that does not allow maintainer edits), move
      the PR to BLOCKED with the error text.
      After a successful update, read `new_head` from
      `gh pr view <N> --json headRefOid`, its parents from
      `gh api repos/{owner}/{repo}/commits/<new_head> --jq '[.parents[].sha]'`,
      and its tree from
      `gh api repos/{owner}/{repo}/commits/<new_head> --jq .commit.tree.sha`.
      Require exactly two parents in order: `<fetched_sha>` then
      `expected_base_sha`, and require the tree to equal
      `expected_tree`. Refresh the local ref with
      `git fetch origin +pull/<N>/head:refs/pr-sim/<run-id>/<N>` and require
      `git rev-parse refs/pr-sim/<run-id>/<N>` to equal `new_head` too. Only when all
      checks succeed, set `fetched_sha` to `new_head`, then re-run step 1a once
      using fresh reads so the scan includes the new commit message. Discard
      prior step 1a decisions and regenerate any message or PR body files from
      these reads. Apply all step 1a rules, including BLOCKED and SKIP outcomes.
      If still eligible, continue directly to sub-step 5, not back to step 1b
      sub-step 1. This rescan happens once per accepted update and never triggers
      another branch update by itself.
      On any parent, tree or local ref mismatch or failure reading the new head,
      parents, tree or local ref, apply the "head moved" rule from step 1.
      For any such entry (including a failed tree computation),
      first read the current `headRefOid` as `<new_sha>`; if that read fails or
      it still equals `fetched_sha`, SKIP with the verification error rather than
      requesting approval. An approved exception restarts at step 1a once, so
      all message and CI checks use the approved head.
   5. Without `--wait-ci`, DEFER only if just updated (point 3). Otherwise
      check the unchanged head once and proceed to 1c only on `CLEAR`. With `--wait-ci`: poll `gh pr checks <N> --json name,bucket` immediately, then at a fixed
      interval under two separate limits. While no check is listed yet, poll
      every 10 s for at most 18 attempts. Once any check is listed, poll every
      30 s for at most 60 further attempts, because a CI run needs longer to
      finish than to appear. Capture stdout, stderr and exit status even
      when nonzero; do not let a shell error setting abort the loop. Pending
      checks exit 8, failures exit nonzero, and no checks produces an error.
      Read valid JSON buckets rather than interpreting every nonzero exit as
      failure. Before accepting a passing result, re-read `headRefOid` with
      `gh pr view <N> --json headRefOid`; if it differs from `fetched_sha`,
      apply the "head moved" rule from step 1; a read failure means BLOCKED.
      - A nonempty list containing only `pass` or `skipping`: proceed to step 2.
        Under `--unattended`, proceed instead as **Wave 2A route under
        `--unattended`** says: to step 1c after the first pass, to step 2
        after the second.
      - Any `fail` or `cancel`: move to BLOCKED with reason "checks failed on
        current base at <fetched_sha>" and the failing or cancelled check names.
      - An empty list or the explicit no checks error: retry within the 18
        attempt limit. At the limit, SKIP with reason "no checks appeared on
        <fetched_sha> after 18 attempts" and go to the next PR.
      - Any `pending` with no `fail` or `cancel`: retry within the 60 attempt
        limit. At the limit, SKIP with reason "checks still pending on
        <fetched_sha> after 60 attempts" and go to the next PR.
      - Any other error, malformed JSON or unknown bucket: BLOCKED with the
        error text; never merge on an unreadable result.
1c. **CI-on-current-base guard.** (Its update and poll follow points 2 and 3 of **Nonblocking CI decisions** without `--wait-ci`.) Even when step 1b did not trigger a branch update (the PR touched no ratchet/baseline paths and no sibling merged earlier), the PR's CI may have run against a base that has since moved — exactly the failure mode in issue #5079. Guard against this for every PR regardless of which paths it touches.
   - Fetch the latest base tip: `git fetch origin <base> && base_tip=$(git rev-parse origin/<base>)`.
   - Find the base commit the PR was actually tested against: `ci_base=$(git merge-base refs/pr-sim/<run-id>/<N> origin/<base>)`.
   - If `ci_base == base_tip`: the PR's CI ran against the current base; proceed to step 2.
   - If `ci_base != base_tip`: the last CI run predates the current tip of `origin/<base>` by at least one commit. **Do not merge.**
     - Report: "CI for #<N> ran against <ci_base7> but origin/<base> is now at <base_tip7> — the green check is stale (<age> commits behind)." where `<age>` is `git rev-list --count <ci_base>..<base_tip>`.
     - Without `--auto-merge` (and always for Light route PRs), inform the operator and move the PR to **SKIP** with reason "CI is stale (<ci_base7> → <base_tip7>); update the branch and re-triage to get a fresh run." Do not merge; do not trigger CI on behalf of the operator without an explicit instruction.
     - Under `--auto-merge`: treat as a ratchet-path case — invoke `gh pr update-branch <N>` to merge the current base into the PR branch (inheriting the `--auto-merge` bypass from step 1b sub-step 4), wait for CI to pass using the sub-step 5 poll loop, and only then proceed to step 2. If the update or the CI poll fails, move to BLOCKED with the error text. Record "#<N> branch updated for stale-CI guard at <base_tip7>" in the terminal summary.
     - Under `--unattended`, the `--auto-merge` branch above runs the update as step 1b sub-step 4, with that sub-step's fetch, two-parent and tree verification and step 1a rescan, then the second sub-step 5 poll pass, as **Wave 2A route under `--unattended`** says; every failure is SKIP `needs-human: <reason>`.
     - Skip this check entirely when `base_check_count` is 0 (repo has no CI); proceed to step 2.
2. Unless `--auto-merge` is set, confirm with operator:
   `"Merge #<N> '<title>' into <base>? (y/n)"`
   When step 1a rewrote the message, use this prompt instead, followed by the
   rewritten subject, the body file contents and the PR body edit (if any):
   `"Merge #<N> '<rewritten subject from merge-subject file>' into <base> with a rewritten message (closing keywords for partial issues <#I list> changed to Refs)? (y/n)"`
   `--auto-merge` does not cover PRs on the Light route: always confirm those
   individually, since they were reviewed on a cheaper model.
3. Under `--unattended`, run the **Pre-merge re-check** (Unattended mode)
   first; merge only when it gives "Run the merge command".
   Merge through the guard, with `<guard>` from Wave 0 step 2b:

   ```bash
   python3 "<guard>" --repo <repo> --pr <N> --head-sha <fetched_sha> --base '<base>' --base-sha <validated_base_sha> --strategy merge
   ```

   (Use `--strategy merge` not `squash` unless the PR is single-commit; respect
   repo's merge strategy if detectable from `gh api repos/{owner}/{repo}` settings.)
   When step 1a rewrote the message, run the `gh pr edit` from step 1a first if
   it applies, then use `--strategy squash` and add
   `--subject-file <run-dir>/merge-subject-<N>.txt --body-file <run-dir>/merge-body-<N>.md`.
   Use `--strategy merge` in that same command, keeping the explicit
   subject and body file, when squash is disabled and no commit message holds a
   closing reference to a partial issue, or when no such commit reference exists
   and the repo strategy calls for merge commits.

   The guard waits up to 120 s (`--wait`) for the lock on `<repo>`, re-checks
   that the PR is open at `<fetched_sha>` and targets `<base>`, and that the
   `<base>` tip is `<validated_base_sha>`. It then runs
   `gh pr merge --delete-branch --match-head-commit <fetched_sha>` and reads the
   PR back. GitHub still refuses the merge if the head moves after the re-check.

   - Run it with a `bash` timeout of 600000 ms, so the tool does not kill it.
     Raise `--wait` only in a script that has no such limit.
   - One guard call per merge. Do every CI wait before or after the call, never
     while a lock is held.
   - A generated script calls this same command and branches on its exit code.
     It never retries exit 76 with the same values or fills in
     `--head-sha` or `--base-sha` from a fresh read: both must come from the
     checks above.
   - Never delete the lock files. The kernel frees a lock when its holder dies.

   | Guard exit | Meaning | Do |
   |------------|---------|----|
   | 0 | Merged, confirmed from GitHub, even if `gh` printed an error | Step 4 |
   | 75 | Another merge into this repo held the lock for the whole wait; not merged | SKIP with reason "merge lock busy for <wait> s; re-run pr-triage to retry"; continue to the next PR |
   | 76 | PR state, head, base branch or base tip changed since it was checked; not merged | Go back through the checks, as below |
   | 77 or 137, any other code above 128 except 129, 130 and 143, or the guard was killed or gave no exit code | The merge may have happened: `gh` can finish it after the guard is killed (137 is SIGKILL) | Read `gh pr view <N> --json state,mergeCommit`. `MERGED`: treat as exit 0. Anything else: BLOCKED with reason "merge outcome not confirmed; check the PR before retrying"; continue to the next PR |
   | 64, 69 or 70 | The guard rejected its input or could not run; not merged | Stop the merge loop with the error text. Never fall back to a direct merge |
   | Any other, including 74, 129, 130 and 143 | A read or the merge failed, or a signal stopped the guard before the merge command; not merged. A `gh` exit code equal to one of the guard's own codes (64, 69, 70, 74 to 77) is reported as 1 | BLOCKED with the error text; continue to the next PR |

   **After exit 76**, repeat the base check from "Before the first merge" on
   the current tip of `<base>`, with its stop rules, except that a pending base
   is polled before the loop stops. If the check passes, set
   `base_check_count` and `validated_base_sha` from it and restart this PR at
   step 1, including the step 2 confirm where one applies. Step 1 handles a
   closed PR or a moved head. If the PR now targets a branch other than
   `<base>`, SKIP with reason "base branch is <actual>, not <base>" without
   polling. Every exit 76, and every tip move seen by the poll below, uses one
   restart. Allow at most two restarts per PR per run; a third such event means
   SKIP with reason
   "PR or base kept changing before merge; re-run pr-triage to retry".

   **Pending base poll.** Runs only with `--wait-ci`; otherwise point 5 of
   **Nonblocking CI decisions** applies. When another run's merge moved the base, CI on the new
   tip is normally still running. Poll with the intervals and the two attempt
   limits of step 1b sub-step 5, counting check runs and commit statuses on the
   tip as its listed checks. The guard has already exited, so no lock is held;
   never run this poll inside a guard call or while any lock is held. On each
   attempt read the tip of `<base>` again, then both check endpoints for it:
   - The tip moved: stop polling the old tip. If a restart is left, use it and
     repeat the base check on the new tip, with fresh poll limits. Otherwise
     SKIP as above and continue to the next PR.
   - Failing: stop the merge loop at once, even if other checks are pending.
   - Green: the base check has passed; continue as above.
   - Still pending or with no checks listed at the limit, or a read fails: stop
     the merge loop under the rules of "Before the first merge".

   Under `--unattended`, every SKIP and BLOCKED in this step is written as SKIP
   `needs-human: <reason>`. On any outcome but a merge, note any PR body edit
   already made in the terminal summary, and do not run step 4.
4. **After each merge**, add the PR's changed paths from step 1b sub-step 1
   to `merged_paths`. Then verify the base branch CI before proceeding:
   First, obtain and record `new_base_sha`:
   `gh api repos/{owner}/{repo}/git/ref/heads/<base> --jq .object.sha`
   Without `--wait-ci`, apply point 6 of **Nonblocking CI decisions** instead of
   the wait below. Wait 5 s for CI to pick up the new base SHA, then check
   `gh api repos/{owner}/{repo}/commits/<new_base_sha>/check-runs` and
   `gh api repos/{owner}/{repo}/commits/<new_base_sha>/status --jq '{state, total_count}'`.
   On either read failure, stop the merge loop with the error text; do not merge
   further. For each read or retry, compute `new_base_check_count` as the sum
   of both `total_count` values. When status `total_count` is above 0, treat
   `state` of `failure` or `error` as failing and `pending` as pending in the
   rule below; ignore status `state` when its `total_count` is 0.
   - `new_base_check_count` is 0 and `base_check_count` is 0: the repo has no CI.
     Treat the new base as green and proceed to the next PR.
   - `new_base_check_count` is 0 but `base_check_count` was above 0: CI has not
     registered the new SHA yet. Read both endpoints again every 10 s, up to
     3 minutes (18 attempts). If the sum becomes positive, apply the rule below.
     If it is still 0 at the limit, **stop the merge loop** and inform the
     operator: "No check runs or commit statuses appeared on <base> at
     <new_base_sha7> after merging #<N>; not merging further until CI reports."
     Resume only after the operator confirms that CI has reported on the base
     or will not run for this commit.
   - Otherwise, if any required workflow is failing or still pending on the new
     base SHA, or the combined status is failing or pending by the rule above,
     **stop the merge loop** and inform the operator: "Base branch
     <base> is red or pending at <new_base_sha7> after merging #<N>; not merging
     further until it is green." Resume only after the operator confirms the
     base is clean.
   After a green result, set `base_check_count` to `new_base_check_count` and
   `validated_base_sha` to `<new_base_sha>` before proceeding to the next PR.

Whenever the merge loop stops, retain the PRs not yet merged, SKIPped or BLOCKED
for a possible resume. If the run ends without resuming, list them as not
attempted or not finished in the terminal summary; do not silently count them as merged,
SKIPped or BLOCKED.

**Every resume, whatever stopped the loop**, first repeats the "Before the first
merge" base check on the current tip of `<base>`, with its stop rules, and sets
`base_check_count` and `validated_base_sha` from it. An operator's confirmation
never replaces this check; the only one it accepts is the answer to its own
**Confirmed no CI run** question. Only when it passes, continue at step 1 with the
first retained PR. An `--unattended` run never resumes.

#### 2B — Fix Blocked PRs

Under `--unattended`, skip this section: post nothing, dispatch nothing, and
report each BLOCKED PR with its top blocking finding. For each PR whose review
returned `Decision: DO NOT MERGE`, record it in the **Review memory**. Write
the entry to a file with a quoted heredoc, on one line, the finding with any
line breaks replaced by spaces and the date from `date -u +%Y-%m-%d`:

```bash
cat > <run-dir>/memory-<N>.txt <<'EOF'
<N> <fetched_sha> <YYYY-MM-DD> <top blocking finding>
EOF
git check-ignore -q .afk/tmp/pr-triage-memory.txt && cat <run-dir>/memory-<N>.txt >> .afk/tmp/pr-triage-memory.txt
```

If the second command exits nonzero, follow the write failure row of the
**Review memory** table (`git check-ignore` exit 1 means the reason is
`.afk/tmp/pr-triage-memory.txt is not git-ignored`).

**Before dispatching `/fix-pr`, post the blocking findings as a PR comment.**
`/review` is read-only and never posts to GitHub, so the blocking findings exist
only in the coordinator's context. `/fix-pr` builds its fix spec from GitHub
stores (inline review comments, issue-level comments, CI checks); without this
post, fix agents fly blind on the actual blockers. This is the same pattern
`/land` uses in Phase 1e.

For each BLOCKED PR:

1. Write the blocking findings from the Wave 1 review result to `<run-dir>/findings-<N>.md`. Use `write_file`
   or a quoted heredoc — never inline `--body` or double-quoted shell strings.
   The heading must be:
   `pr-triage: <n> blocking findings @ <reviewed_sha7>`
   followed by one numbered item per finding: severity, `file:line`, finding
   sentence, suggestion. (`<reviewed_sha7>` is the first 7 chars of the
   `headRefOid` captured in Wave 1.)
2. Post the comment:
   `gh pr comment <N> --body-file <run-dir>/findings-<N>.md`
3. Then dispatch `/fix-pr`:

**Note:** For 3+ blocked PRs, posting comments sequentially before any fix dispatch adds N × round-trip latency. At typical scale (≤5 PRs) this is acceptable; for larger batches, post all comments first as a group before dispatching any fix agents. **For batches above 5, complete step 2 for all PRs before beginning any step 3 dispatches** — this overrides the per-PR loop ordering above *(latency reduction — independent of the Wave 1 rate-limit cap of 5)*.

- If only 1 blocked PR: dispatch a single `agent` call: `skill fix-pr <N>`
- If 2+ blocked PRs: dispatch parallel `agent` calls, each calling `skill fix-pr <N>`.
  `/fix-pr` handles its own worktree creation internally, so no `isolation: "worktree"` is needed on the dispatch.
- Max 3 concurrent fix agents (narrower than review wave — fixes are heavier).
- The PR marked **aged**: its branch is at least a week behind a moving base, so
  add this to its fix agent's instructions: if a conflict cannot be resolved
  without choosing between what the PR intends and behaviour the base branch has
  since changed or removed, publish nothing for that conflict, stop, and report
  the decision that is needed. A wrong resolution can pass CI while silently
  dropping one side's intent.
- PRs moved here only because a sibling merge made them conflict: dispatch them
  after 2A has finished, once, so each is rebased onto the final base rather than
  once per sibling merge. Tell the fix agent: resolve code conflicts first, then,
  if the repo documents a regenerate command for generated or baseline files (check
  AFK.md / CLAUDE.md / CONTRIBUTING / `.gitattributes`; agent-afk has
  `pnpm regen:generated`), run it instead of hand-merging those files.

`/fix-pr` handles its own worktree creation, test gate, push, and cleanup.
After all fix agents return, present results:

```
## Fix Results

| # | Title | Status | Summary |
|---|-------|--------|---------|
| 102 | Add dark mode | ✅ Fixed + pushed | Added error handling + test |
| 107 | Migrate config | ❌ Blocked | Needs upstream API change (worktree kept) |
```

#### 2C — Track Advisory Findings from Merged GREEN PRs

Under `--unattended`, the batch approval and the comment on an existing issue
are replaced by the rules in **Unattended mode**; titles, labels, body files and
the two dedup searches are unchanged.

After merging GREEN PRs (Wave 2A), create tracking issues for any non-blocking
findings (low, advisory, nit) that the review surfaced. These findings were not
severe enough to block merge but represent real improvement opportunities that
will otherwise be lost in the triage session transcript.

**Skip when:** a GREEN PR's review had zero non-blocking findings (truly clean).

For each GREEN PR with non-blocking findings, draft a GitHub issue:
- **Title:** `review: advisory findings from #<N> — <PR title summary> [triage:<run-id>]`
  where `<run-id>` is the unique suffix of the run dir recorded in Wave 0 step 3
  (e.g. `20240101-120000-a1b2c3`). Within a single run, sequential filing order
  is the dedup mechanism — each issue is filed one at a time, so a duplicate can
  be detected before the next is created. The `[triage:<run-id>]` tag makes each
  run's issue titles distinct; the recent-issue search below catches
  concurrent-run duplicates regardless of the tag.
- **Body:** the non-blocking findings list (severity, file/line, description,
  suggestion), the merged PR link, and a note that these were reviewed and
  accepted at merge time.
- **Labels:** apply the first label the repo has in this order: `review-followup`, `follow-up`, `tech-debt`.

Batch-present all drafted issues to the operator for approval:

```
## Advisory Follow-ups from Merged PRs

### Issue for PR #101 — Fix auth timeout
**Title:** review: advisory findings from #101 — fix auth timeout [triage:20240101-120000-a1b2c3]
**Findings:** 2 low (missing null check in fallback path, stale comment)

### Issue for PR #103 — Bump deps
**Title:** review: advisory findings from #103 — bump deps [triage:20240101-120000-a1b2c3]
**Findings:** 1 nit (changelog entry formatting)

Create these issues? (y/n/edit/skip)
```

On approval, **deduplicate before creating.** For each drafted issue, run two
searches and skip creation if either finds a match:

1. **Exact-title search** — open issues with this PR's base prefix:
   `gh issue list --state open --search "\"review: advisory findings from #<N>\" in:title" --limit 5 --json number,title,createdAt`.
   Confirm an exact title-prefix match: the returned issue title must begin with
   `review: advisory findings from #<N>`. A loose keyword match is not sufficient.

2. **Recent-issue search** — issues created in the last hour (catches a concurrent
   run that filed the same issue moments ago). First, compute the cutoff time in
   a standalone bash call:
   `date -u -v-1H +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u --date='1 hour ago' +%Y-%m-%dT%H:%M:%SZ`
   If the command outputs an empty string (e.g. on Alpine/busybox where neither
   BSD nor GNU date flags are available), skip search 2 entirely rather than
   issuing a malformed query. Otherwise, substitute the result into the search:
   `gh issue list --state open --search "\"review: advisory findings from #<N>\" in:title created:><CUTOFF>" --limit 5 --json number,title,createdAt`
   where `<CUTOFF>` is the literal datetime string from the previous command.
   If any issue is returned, treat it as a duplicate regardless of whether the
   `[triage:…]` tag matches — a concurrent run used a different run-id.

Write every body file with the `write_file` tool, or with a quoted heredoc
redirected to the file (`cat > <run-dir>/issue-<N>.txt <<'EOF'`). Never place a
markdown body inside double quotes in a shell command (for example
`printf '%s' "<body>"` or `echo "<body>"`): the shell expands `$` and backticks
in the body and silently corrupts the code spans.
If a confirmed match exists, write the non-duplicate findings to
`<run-dir>/comment-<N>.txt`, then post:
`gh issue comment <existing> --body-file <run-dir>/comment-<N>.txt`
and note `existing #<existing>` in the terminal summary. Otherwise write the
draft body to `<run-dir>/issue-<N>.txt`, then create:
`gh issue create --title "..." --body-file <run-dir>/issue-<N>.txt`.
Write all issue body drafts and comment body files to `<run-dir>/` so they
are cleaned up with the rest of the run's scratch files.
On "skip": omit without creating. Advisory issues are optional — the operator
may reasonably skip all of them.

### Wave 3 — Re-review Fixed PRs (conditional)

Waves 3 and 4 never run under `--unattended`.

If any fixes were pushed in Wave 2B AND `--skip-fix` is not set:

1. For each pushed fix, dispatch `/review <pr-url>` (single agent, not parallel —
   there are typically 1-2 fixed PRs).
2. If the re-review returns GREEN, inform operator and offer to merge. An
   accepted merge runs these in order:
   1. Set `fetched_sha` to the re-reviewed head. Set `<base>` with the **Base
      name rule** (Wave 0 step 4); a PR that fails it is SKIP.
   2. Repeat the "Before the first merge" base check, with its stop rules.
   3. Run `git fetch origin +pull/<N>/head:refs/pr-sim/<run-id>/<N>` and require
      `git rev-parse refs/pr-sim/<run-id>/<N>` to equal `fetched_sha`. If either command
      fails, do not merge: BLOCKED with the error text. If the SHAs differ, do
      not merge: SKIP with reason "head moved after re-review (<old_sha7> →
      <new_sha7>); re-triage needed".
   4. Run Wave 2A steps 1 to 4, merge guard included.
   5. When this merge attempt is over (merged and step 4 finished, SKIP, BLOCKED,
      declined, or stopped and not resumed), delete the ref:
      `git update-ref -d refs/pr-sim/<run-id>/<N>`.
3. If still BLOCKED, report findings and stop — do not loop.

**Aged PR status (every run that marked a PR aged, with or without Wave 3).**
When the aged PR is still open and unmerged at this point, whatever the reason
(still BLOCKED after re-review, the fix agent stopped, `--skip-fix`, or the
operator excluded it), record where it stands on the PR itself. Without that
record, a later run cannot tell a PR that is waiting on someone from one that
was simply never picked up again.

1. Re-fetch it: `gh pr view <N> --json state,headRefOid`. If it is now MERGED or
   CLOSED, skip the rest.
2. Decide the single next action and who owns it. The owner is `maintainer` when
   the next action is a decision only a human can make (answer a question, or
   split, supersede or close the PR). Otherwise the owner is `agent`.
3. Write `<run-dir>/aged-<N>.md` with `write_file` or a quoted heredoc redirected
   to the file. Its first line must be exactly
   `pr-triage: aged PR status @ <sha7> (next: agent)` or
   `pr-triage: aged PR status @ <sha7> (next: maintainer)`, where `<sha7>` is the
   first 7 characters of the head just fetched. Below it, give the exact blocker
   (the finding with its `file:line`, the failing check, or the unresolved
   conflict) and the next action.
4. Post it: `gh pr comment <N> --body-file <run-dir>/aged-<N>.md`. This is the
   comment the operator approved as **Aged status** at the Wave 1.5 gate. If
   that approval was not given, do not post; print the file's contents in the
   terminal summary instead.

The first line is the marker Wave 0 step 4a reads. A later run passes over this
PR while it is waiting and takes the next longest-open one. This skill never
closes, splits or supersedes an aged PR: those stay with the maintainer and are
only ever named as a next action.

### Wave 4 — Release (conditional, `--release` only)

If `--release` is set and at least one PR was merged in this session (Wave 2A or
Wave 3; `--skip-fix` suppresses Wave 3 but not Wave 4, so Wave 2A merges alone
satisfy this condition):

1. Collect all PRs merged this session: number, title, and author.
2. Fetch the latest existing version tag from GitHub using the git refs API
   (catches bare tags pushed by CI as well as tags backed by a GitHub Release):
   ```bash
   gh api repos/{owner}/{repo}/git/refs/tags --paginate -q '.[].ref' | sed 's|refs/tags/||' | grep -E '^v[0-9]' | sort -V | tail -1
   ```
   If the output is empty, note "(no prior version tag)".
   Record `<default-branch>` via
   `gh repo view --json defaultBranchRef -q .defaultBranchRef.name`.
3. Draft release notes to `<run-dir>/release-notes.md` using `write_file`:
   - Resolve the post-merge remote tip SHA now:
     `gh api repos/{owner}/{repo}/git/ref/heads/<default-branch> -q .object.sha`
     → record as `<resolved-sha>`.
     **`<resolved-sha>` must be the post-merge remote tip**, not the local HEAD
     (which may be stale), so that `--target` in step 7 and the changelog URL in
     the release notes point at the correct commit.
   - Heading: `## What's Changed`
   - One bullet per merged PR: `- <title> (#<N>) @<author>`
   - If a prior tag exists, footer:
     `**Full Changelog**: https://github.com/<repo>/compare/<prior-tag>...<resolved-sha>`
   (`<resolved-sha>` is snapshotted here at draft time; the drift window lasts
   however long the operator review takes and is accepted. If commits land on
   the default branch during steps 4 and 5, only the changelog URL is affected
   by that drift because the release itself is pinned to the reviewed commit
   via `--target <resolved-sha>` in step 7. Resolving the SHA again immediately
   before step 7 would risk releasing commits the operator never reviewed and
   that the drafted notes do not describe.)
4. Preview to the operator:

   ```
   ## Release Preview

   Latest tag: <prior-tag> (or "none")
   Merged this session: #101, #103, #112

   ### Draft release notes:
   <contents of release-notes.md>

   Enter the tag for this release (e.g. v1.5.0), or "skip":
   ```

5. Prompt the operator for the tag via `ask_question` (type: text). If the
   operator replies "skip", the question is declined, or the surface is
   non-interactive, skip release creation and note "release: skipped" in the
   terminal summary. **This gate is mandatory** — `--auto-merge` does not
   bypass it because tags are permanent and visible to downstream consumers.
6. Verify the tag does not already exist on GitHub (as a release OR a bare
   git tag):
   ```bash
   GH_ERR=$(gh api repos/{owner}/{repo}/git/refs/tags/<tag> --silent 2>&1 >/dev/null); TAG_STATUS=$?
   # --silent suppresses response body only; stderr is captured into GH_ERR
   # TAG_STATUS: 0 = ref exists; non-zero + "HTTP 404" in GH_ERR = tag absent; non-zero otherwise = API/network error
   ```
   If `TAG_STATUS` is 0 (ref found), inform the operator and re-prompt once.
   On second collision, skip with "release: tag exists".
   If `TAG_STATUS` is non-zero and `GH_ERR` does not contain "HTTP 404",
   surface `GH_ERR` to the operator and re-prompt (do not silently treat as
   "tag absent" — this is an API or network error, not a missing tag).
   (Using `gh api .../git/refs/tags/` queries the underlying git ref, catching
   both bare tags pushed by CI and tags with an associated GitHub Release object.)
7. Create the release:
   `gh release create <tag> --title "<tag>" --notes-file <run-dir>/release-notes.md --target <resolved-sha>`
   If `gh release create` exits non-zero, surface the error output to the
   operator and note "release: failed" in the terminal summary. Do not retry.
8. Record in the terminal summary: `Release: <tag> (<release-url>)`.

If `--release` is set but no PRs were merged, note "release: skipped (no merges)"
in the terminal summary.

### Terminal State

Report Done with a structured summary:

```
## PR Triage Complete — <repo>

| Action | PRs | Result |
|--------|-----|--------|
| Merged | #101, #103 | ✅ |
| Fixed + pushed | #102, #104 | ✅ (re-review: GREEN) |
| Issue (advisory) | #101, #103 | gh#552, gh#553 |
| Skipped | — | — |
| Deferred (pre-filter) | #108 | Not reviewed |
| Still blocked | #107 | Needs upstream API change |
| Aged slot | #87 | merged / fixed + pushed / status posted (next: agent or maintainer) / none eligible / skipped |
| Release | — | <tag> (<url>) / skipped / not requested |

Notes:
1. Rewritten merge messages: <PR, rewritten references, subject and full body contents, or none>.
2. PR body edits: <PR, yes/no; include edits already made when a merge failed>.
3. Branch updates: <PR, base and base SHA, or none>.
4. Merges without a fresh-base run: <PR and matched paths, or none>.
5. Base treated as green with zero check runs and commit statuses: <base and base SHA, plus "operator confirmed no CI run" where that applies, or none>.
6. Merged unreviewed SHA: <PR and approved SHA, or none>.
7. PRs not attempted or not finished after a stopped merge loop: <PRs and stop reason, or none>.
8. Another pr-triage session may have been running: <session id, or none>.

Session closed <N> of <M> PRs. Pre-filter: <on: X light, Y deferred | off: reason>.
```

Under `--unattended`, report this instead, compact enough to send as one chat
message, followed by the Notes above when any is not none (another session
seen in Wave 0 step 2a is only a Note, never a reason to stop), and by the Notes
`review memory not written: <reason>` and `open PR list may be truncated at
1000` when they apply:

```
pr-triage --unattended <repo>: <L> landed, <H> need you, <B> blocked, <R> not reached
Landed: #101 (a1b2c3d)
Landed: #103 (e4f5a6b)
Needs you, guarded path: #102, #110
Needs you, size over 300: #108, #109, #111
Blocked, CI failing on head: #95, #97
Blocked, no checks on head: #92
Blocked, unchanged since review: #88, #90, #91
Blocked by review: #104 (high: missing null check in auth.ts:41), #105 (critical: token logged)
Follow-ups: gh#552 for #101 / not filed (advisory or nit only): #103
```

| Line | Rule |
|------|------|
| `Landed` | One line per merged PR, with its merge commit SHA7 |
| `Needs you, <reason>` | One line per reason, listing PR numbers only. The reason is the SKIP reason without its per PR detail: no path, line count, SHA, check name or command text |
| `Blocked, <reason>` | One line per Wave 0 step 4b reason (`CI failing on head`, `no checks on head`, `unchanged since review`), listing PR numbers only. Every PR dropped by the **Review memory** is on the one `unchanged since review` line, with no date, so the summary does not grow with the memory |
| `Deferred, <reason>` | One line per **Nonblocking CI decisions** defer reason, listing PR numbers and the SHA7 waited on; the next run re-enters them |
| `Blocked by review` | One line for the PRs blocked by this run's reviews (at most `<limit>` plus the aged PR), each with its top blocking finding cut to 60 characters |
| `<R> not reached` | The count only, never the numbers |

Delete the run dir after reporting: `rm -r <run-dir>`, using the literal path
recorded at run start. Only proceed with deletion if the path starts with
`.afk/tmp/pr-triage-`; never delete `.afk/tmp/` itself or any other run's
directory. Under `--unattended`, the **Review memory** file
`.afk/tmp/pr-triage-memory.txt` also starts with that prefix but is not a run
dir: never delete it. This cleanup runs regardless of whether Wave 0.5 ran.
