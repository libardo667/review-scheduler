# review-scheduler — a project-agnostic cold-review dispatcher

A standalone scheduler that watches registered repos for **newly-published review rounds** and, for each
one, dispatches a **fresh cold reviewer agent** that re-derives the round from raw evidence and writes its
review back into the repo's history. It knows nothing about the projects it serves — only the registry.

It exists to turn the cold-read from a discipline you must remember into a **property of the filesystem**.

## The loop

```
registered repo's research/review-bundle/<new round> appears
        │  (git fetch into an isolated clone)
        ▼
scheduler detects a round not in state.json
        │  builds a cold-reviewer prompt + injects the project's standing brief as the system prompt
        ▼
claude -p  (fresh, headless, scoped to the clone only)
        │  reviewer re-derives from research/runs/, runs the recompute scripts, writes its review
        ▼
research/mr-review-history/<date>-mr-review-feedback-N.md     (optionally committed + pushed)
```

## The marination boundary (the whole point — enforced by flags, not discipline)

A reviewer that reads the project's own story of itself becomes a loyalist, not a skeptic. This dispatcher
makes that structurally impossible:

- **Working dir = an isolated clone of the PUBLIC repo only.** `cwd` + `--add-dir` scope every tool the
  reviewer can run to that clone. The project's marinated cognition tree (interpretations, memory) lives
  in a *different* repo the reviewer's process is never granted.
- **The standing brief is injected as a system prompt** (`--append-system-prompt-file`), read by the
  *scheduler* from outside the clone. The reviewer gets the method as text; it gets no filesystem path to
  the tree that method lives in.
- **Cold per round.** Every dispatch is a fresh `claude -p` — never a resumed session — so no loyalty
  accumulates across rounds.

The scheduler is project-agnostic by construction: onboarding a project is one entry in `projects.json`.

## Continuity — a fresh stranger, or the same skeptic amending its standing read

A cold read is sometimes the asset and sometimes the hindrance. A brand-new reviewer each round can't
say *"this contradicts what I concluded last round"* — it has no last round. So every dispatch is now
stamped with a `--session-id` recorded in `state.json`, which makes a round's reviewer **resumable**.
You choose per review:

- **`fresh`** (default) — a new `claude -p`, no memory of prior rounds. Maximal adversarial naivety;
  no loyalty accumulates. This is the auto-detected-round behavior, unchanged.
- **`resume`** — reopen a *particular round's* reviewer session (`claude -p --resume <session-id>`) so
  **that same skeptic files an amendment to its standing cold read** — the delta since its last
  review, not a fresh re-derivation.

Both stay cold against the project: a resumed reviewer remembers only **its own** prior cold reads,
never the marinated cognition tree (still off its filesystem; the brief is injected only on a fresh
start, and already lives in the resumed session). Only dispatches made *after* session-id capture are
resumable (older rounds in `state.json` have no session yet).

### Putting a request down (`requests/`)

Drop a JSON file in `requests/` (the queue is gitignored — runtime, not source):

```jsonc
// requests/amend-post-maturation.json
{
  "project":     "worldweaver",
  "continuity":  "resume",                                  // or "fresh"
  "resume_of":   "2026-06-09-pen-vs-substrate-post-maturation",  // round/request whose reviewer to reopen
  "target":      "research/runs/2026-06-09-pen-vs-substrate-grow/",
  "note":        "Gates A–D closed since your last read; amend your standing position.",
  "model":       "claude-haiku-4-5-20251001"               // optional per-request model override
}
```
For a **`fresh`** request, omit `resume_of`; give either `round` (a specific bundle round) or a
free-form `target` + `note`. Then:

```bash
python3 scheduler.py --requests --dry-run   # show the exact fresh/resume command, no spend
python3 scheduler.py --requests             # process: dispatch fresh, or resume + amend
```

Processed requests move to `requests/done/`; the dispatch (incl. its `session_id`, `mode`,
`amends`, `console_released`, exit code) is recorded in `state.json` under
`<project>::request::<id>`. Amendments write to `…-mr-review-amendment-of-<resume_of>-<k>.md`.

## Use

```bash
python3 scheduler.py --seed           # ONE-TIME: baseline — mark all existing rounds handled (no dispatch)
python3 scheduler.py --dry-run        # detect new rounds, print the exact dispatch — no LLM spend
python3 scheduler.py --once           # one pass: dispatch any new rounds, then exit
python3 scheduler.py --watch          # poll forever (poll_seconds), dispatching as rounds appear
```

### The "from-now" mechanic (why `--seed` is required first)

A round is dispatched iff it is **not in `state.json`**. The historical backlog is already reviewed, so
**`--seed` is the baseline**: it records every round currently present as handled, *without* dispatching,
so the scheduler only ever acts on rounds that appear **after** you start watching. Until you seed, real
dispatch refuses (it would re-review the backlog).

This is deliberately *not* a "pick the latest by name" heuristic: same-day round labels
(`...-mid-run` vs `...-v5`) don't sort chronologically, and a shallow clone has no commit timestamps. The
seed baseline is correct regardless of naming, and it naturally handles a burst of several new rounds.

To have the scheduler do a **live review of one specific already-present round** (e.g. the latest, as a
first real test), remove just that round's key from `state.json` and run `--once`.

State (`state.json`), isolated clones (`clones/`), and captured reviewer logs (`logs/`) are gitignored.

## Registering a project (`projects.json`)

```json
{
  "name":            "worldweaver",
  "repo_url":        "https://github.com/libardo667/worldweaver.git",
  "branch":          "main",
  "rounds_glob":     "research/review-bundle/*",
  "brief_path":      "/abs/path/to/<project>/durable/standing-brief.md",
  "review_out_dir":  "research/mr-review-history",
  "auto_push_review": false
}
```

- `brief_path` is **absolute and outside the clone** — the method, kept off the reviewer's filesystem.
- `auto_push_review: false` writes the review into the clone for the operator to inspect + commit. Flip to
  `true` to close the loop fully (the reviewer's output is its own — publishing it is low-risk — but the
  default leaves a human gate).
