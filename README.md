# review-scheduler

Run cold reviews of published Git revisions with Claude Code on Linux.<br>
For maintainers who want a reviewer to work from committed evidence, away from their local drafts.<br>
Try `python3 -m unittest discover -v` with Python 3.11+ and Git. No provider account is needed.

A reviewer can agree with a project’s story without checking the evidence. This scheduler
gives Claude Code a read-only copy of a published Git revision and a review method.
The author’s checkout, other home directories and unpublished notes stay outside the
reviewer’s filesystem. Fresh sessions reduce anchoring. They cannot guarantee independent judgment.

The host follows published review rounds and writes reports. A successful process alone
doesn’t count as delivery. Scheduler checks the result envelope, session identity and
nonblank answer before creating a new file. That is what counts as delivery. Checking the review’s
conclusions still takes evidence. [hekswerk-assured](https://github.com/libardo667/hekswerk-assured)
adds a separate measurement step to interactive coding sessions.

## Try it without an account

Use Python 3.11+ and Git. The second command also requires Linux, Bubblewrap with
`--disable-userns` support and permission to create user namespaces.

```bash
python3 -m unittest discover -v
TEST_BWRAP=1 python3 -m unittest -v test_isolation
```

The native probe launches a stand-in through the production container path. It checks
that a committed file is visible, a dirty edit and host-only file are hidden, writes
to the snapshot fail, and a fresh session cannot see an earlier session’s marker.
The tests use disposable local repositories without contacting a model or remote.

## What the boundary covers

| Resource | Reviewer access |
| --- | --- |
| Published revision | Committed Git blobs mounted read-only at `/review`. No `.git`, untracked files or local edits |
| Standing brief | Its contents, via one read-only file |
| Additional evidence | Only explicitly registered `context_repos`, as separate read-only snapshots. Queue requests cannot add host paths |
| Session state | A dedicated writable home per UUID. Resuming reuses that session’s state |
| Runtime | Standalone Claude executable, system binaries, libraries, shared runtime data, certificate and resolver files, private temporary space and process namespace |
| Network and credentials | Host network access and a single selected provider credential. No inherited shell environment or host credential directory |
| Report and Git | Host-owned operations. Automatic publication is opt-in and limited to automatic rounds |

[Bubblewrap](https://github.com/containers/bubblewrap) supplies the filesystem boundary.
If launch fails there is no fallback to an ordinary host process. The host network
is shared, including access to local network services. The provider receives review
inputs. Use a trusted CLI and trusted host, registry, queue and repositories. This
design provides neither network isolation nor a general defense against hostile code.

The [Claude invocation](https://code.claude.com/docs/en/cli-reference) limits built-ins
to Read, Glob and Grep, excludes MCP tools and uses `dontAsk`. Reviewers can recompute
from supplied records but cannot run arbitrary project scripts through Bash. Publish
the raw inputs and record anything that needs a separate executable check. Report
content is untrusted. Inspect it before using it as evidence.

## How it was built

I’m Levi Banks. I wanted to know what a reviewer could reconstruct from a
published revision alone. I designed the review process and chose what the
host must keep out of reach. Claude Code and Codex wrote most of the code.
Codex worked on the filesystem boundary. The second opinions were in private
agent sessions. The [isolation tests](test_isolation.py) give you a way to
challenge that boundary yourself, including an attempt to write to the snapshot.

## Configure

1. Install Bubblewrap and standalone Claude Code on Linux. Supply a short-lived
   `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY` through the process environment.
   The former takes precedence. Keep credentials out of Git and project files.
2. Copy `projects.example.json` to `projects.json` and replace the example projects.
   Use an absolute brief path, a unique project name and a fixed relative directory
   with a filename pattern such as `research/review-bundle/*`. Git submodules and
   symlinks outside the snapshot are unsupported. The default model alias is `opus`.
3. Use a single dispatcher per state directory. Keep `clones/`, `reviewer-sessions/`,
   `logs/`, `requests/` and `state.json` private. Keep `auto_push_review` false unless
   you intend to publish model output without inspecting it first.

```bash
python3 scheduler.py --seed        # record existing rounds, no reviewer
python3 scheduler.py --dry-run     # preview, may clone or fast-forward
python3 scheduler.py --once        # process the queue and new rounds
python3 scheduler.py --watch       # repeat at poll_seconds intervals
```

Older configurations must replace `bypassPermissions` with `dontAsk` and run `--seed`
once. Existing records survive. Repeating seed for the same project, remote, branch
and pattern leaves newly arrived rounds pending. A queued request cannot enable
automatic review. Inspect diverged or modified clones before continuing. Use a new
project name if you change the repository.

## Request a review or amendment

Save this as `requests/recheck.json` with a registered project name and target.

```json
{
  "project": "example-project",
  "continuity": "fresh",
  "target": "Recompute the reported success rates from research/runs/."
}
```

```bash
python3 scheduler.py --requests --dry-run
python3 scheduler.py --requests
```

To request an amendment, use another filename, set `continuity` to `resume` and
add `"resume_of": "recheck"`. A resumed reviewer inherits prior session context.
Only successful deliveries with private reviewer state can be resumed.

The filename stem defaults to the request ID. Keep IDs unique. Each launch reserves
a job in state before spending. Successful requests move to `requests/done/`, failures
to `requests/failed/`. Identical redelivery of a completed request is acknowledged
without another model call. One-shot commands exit nonzero on failures in that pass.

After interruption, inspect the log, state, report and clone before deliberately
queuing another request with a new ID. Failed publication can leave a local commit.
Review delivery and publication are recorded separately. Watch mode continues after
failures but does not redispatch reserved jobs.
