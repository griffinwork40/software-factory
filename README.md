# software-factory

An [agent-afk](https://github.com/griffinwork40/agent-afk) plugin that turns a GitHub backlog into merged PRs.

It is three skills that form one loop:

| Skill | What it does | Gates |
|-------|--------------|-------|
| [`/tackle-issues`](skills/tackle-issues/SKILL.md) | Burns down N open issues in parallel, one worktree-isolated subagent and one PR per issue. | None. PRs are proposals, not mutations. |
| [`/pr-triage`](skills/pr-triage/SKILL.md) | Reviews open PRs in parallel, triages them into merge / fix / follow-up buckets, then merges and fixes. | A human gate on every irreversible action, except under the opt-in `--auto-merge` or `--unattended`. |
| [`/land`](skills/land/SKILL.md) | Takes one PR all the way to merged: review, fix, re-review until nothing blocks (bounded), merge the exact reviewed SHA, file follow-up issues. | Typing `/land <PR>` is the merge approval; when a model routes it, the merge needs a confirm unless `--auto-merge` is passed. |

`/tackle-issues` produces PRs cheaply; `/pr-triage` is the safety net that decides what actually lands across the queue; `/land` drives a single PR to convergence when one needs more than one fix pass.

## Install

```bash
afk plugin install griffinwork40/software-factory
```

## Usage

```
/tackle-issues 3                         # Tackle 3 open issues, one PR each
/tackle-issues 5 --label bug             # Only issues labelled "bug"
/tackle-issues --issues 101,104 --draft  # Specific issues, open as draft PRs
/tackle-issues 5 --sort oldest            # Clear the backlog, oldest issues first
/tackle-issues 5 --screen                # Skip underspecified issues
/tackle-issues 5 --max-open-prs 20       # Stop at 20 or more open PRs; otherwise tackle at most 20 minus the open count

/pr-triage                               # Review and triage open PRs: the newest 10, plus the oldest stalled one
/pr-triage --prs 101,102,105             # Triage specific PRs
/pr-triage --skip-fix                    # Triage and merge only
/pr-triage --sort oldest                 # Oldest PRs first
/pr-triage --no-aged-slot                # Newest PRs only; do not add the oldest stalled PR
/pr-triage --release                     # Triage, merge, then draft a GitHub release
/pr-triage --wait-ci                     # Wait (bounded) for pending CI instead of deferring
/pr-triage --unattended                  # No operator: land only eligible PRs, skip the rest as needs-human
/pr-triage --unattended --max-lines 150 --guard-paths 'infra/**,db/**'  # Tighter size limit, extra guarded paths

/land 101                                # Review, fix, re-review, merge, file follow-ups
/land 101 --no-merge                     # Converge, then stop at READY
/land 101 --max-rounds 2 --nits          # Tighter round cap; file nit follow-ups too
/land 101 --dry-run                      # First review only, print planned actions
/land 101 --repo ../other --auto-merge --no-issues  # Other checkout, no confirm, no issues
```

See each skill's `SKILL.md` for the full flag reference.

## Running it as a factory

Both skills run fine on demand. To run them unattended, schedule them with the agent-afk daemon: for example an hourly `/tackle-issues 1` job against a repo with well-scoped issues, plus a periodic `/pr-triage` sweep, with a human doing the final merge. Choose the gates you are comfortable with; `/pr-triage` keeps every merge human-approved unless you pass `--auto-merge` or `--unattended`.

`/pr-triage --unattended` is for a scheduled sweep with no one watching. It never prompts. It reviews and lands only PRs that pass a fixed eligibility rule: not a draft or a fork, at most `--max-lines` changed lines (default 300), no guarded path (CI config, release and publish scripts, package manifests and lockfiles, auth, secret, credential, permission, sandbox and security paths, agent instruction files, plus any `--guard-paths` globs), and either a test file changed or a docs-only or comment-only diff. Each lands only on a full review verdict of MERGE and green CI. Every other PR is left untouched and listed as needing you. On a schedule, `--limit` counts PRs taken forward to review after these filters, not PRs fetched, so a backlog of large PRs cannot starve the run. A PR with a failed or cancelled check on its head is not reviewed, and a PR the review blocked is not reviewed again until its head changes: the run remembers it in `.afk/tmp/pr-triage-memory.txt`, which must be git-ignored in the target repo. The summary groups skipped and blocked PRs by reason, so it fits in one chat message. It posts no comments, dispatches no fixes, never releases, and files a follow-up issue only for a merged PR with a finding of severity low or above. CI handling is nonblocking by default for every batch run, including `--unattended`: a [CI decision helper](skills/pr-triage/scripts/ci_decision.py) classifies each exact head and base SHA, and a PR with pending CI is deferred (not counted toward `--limit`, listed in the summary, picked up by the next run) instead of waited on. A pending base after a merge pauses only further merges into that base. Pass `--wait-ci` to keep the old bounded waits. Without `--unattended`, `/pr-triage` behaves exactly as before and never merges without its existing human gates.

Two `/pr-triage` runs on the same machine can overlap safely: each merge goes through a small [merge guard](skills/pr-triage/scripts/merge_guard.py) that takes a per-repository lock under `~/.local/state/software-factory/`, checks that the PR and the base branch are still what the run validated, and only then merges. If the lock stays busy for two minutes, that PR is skipped and the run continues. Another session that mentions `pr-triage` only causes a warning. The lock does not cover other machines, merges made by hand, or `/land`.

`/tackle-issues --max-open-prs <cap>` keeps a scheduled issue burner from outrunning review: it stops when `<cap>` or more PRs are open and otherwise tackles only the remaining headroom (`<cap>` minus the open count). With an explicit `--issues` list it takes the first issues in the order given and lists the rest as skipped for the open-PR cap. An absent flag and `0` both mean no cap.

## Requirements

- [agent-afk](https://github.com/griffinwork40/agent-afk) installed and configured
- `gh` CLI authenticated (`gh auth status`)
- `python3` 3.7 or later on macOS or Linux, for `/pr-triage`'s merge guard and CI decision helper
- Sibling skills used by `/pr-triage` and `/land`: `/review`, `/fix-pr`, `/contract` (from [agent-workflow-amplifiers](https://github.com/griffinwork40/agent-workflow-amplifiers)). `/land` recommends `/diagnose` or `/pivot-gate` when it stalls.
- Optional: a `jev` MCP server (for example [`jev-mcp`](https://www.npmjs.com/package/jev-mcp)) with `TYPESAFE_API_KEY` set, for `/pr-triage`'s pre-filter wave. It is on by default for public repos and off for private ones, because PR diffs are sent to TypeSafe's API.

## History

The skills were previously published as separate repos, [`pr-triage`](https://github.com/griffinwork40/pr-triage) and [`tackle-issues`](https://github.com/griffinwork40/tackle-issues). Their full commit history is preserved here under `skills/`.

## License

MIT
