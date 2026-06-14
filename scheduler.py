#!/usr/bin/env python3
"""review-scheduler — dispatch cold reviewer agents on newly-published review rounds.

Project-agnostic: the only project knowledge lives in projects.json. For each registered repo the
scheduler keeps an isolated clone of the PUBLIC repo, detects review rounds it hasn't dispatched yet,
and for each one runs a `claude -p` reviewer scoped to that clone, with the project's standing brief
injected as a system prompt (method as text, never filesystem access to the cognition tree).

CONTINUITY (the fresh-vs-resumed reviewer choice)
-------------------------------------------------
Every cold dispatch is stamped with a `--session-id` stored in state.json. That makes a round's
reviewer *resumable*: a later review request can either start a **fresh** stranger (`continuity:
fresh`, the default — maximal adversarial naivety, no loyalty across rounds) OR **resume** a
particular round's reviewer (`continuity: resume`, `resume_of: <round>`) to file an **amendment to
its standing cold read** — the same skeptic evolving a position instead of a new stranger who can't
reference what it concluded last time. Both stay cold: a resumed reviewer remembers only its OWN
prior cold reads, never the project's marinated cognition tree. The brief is injected only on a fresh
start; on resume it is already in the session.

    python3 scheduler.py --dry-run            # detect rounds + print dispatch, no LLM spend
    python3 scheduler.py --once               # dispatch new rounds + process requests, then exit
    python3 scheduler.py --watch              # poll forever
    python3 scheduler.py --requests           # process the requests/ queue once (honors --dry-run)
    python3 scheduler.py --requests --dry-run # show fresh/resume commands, no spend
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "projects.json"
STATE = HERE / "state.json"
CLONES = HERE / "clones"
REQUESTS = HERE / "requests"
REQ_DONE = REQUESTS / "done"
STREAM = False  # set by --stream: tee a live, human-readable tool-use feed from the reviewer


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _run(cmd: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True, check=check)


def load_config() -> dict:
    return json.loads(CONFIG.read_text())


def load_state() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save_state(state: dict) -> None:
    STATE.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def ensure_clone(project: dict) -> Path:
    """Clone the public repo if missing, else hard-sync to origin/<branch>. The reviewer reads exactly
    what is public — a cold pull, never the operator's working tree. The clone PATH is stable across
    resets, so resumed reviewer sessions (keyed by cwd) survive a re-sync."""
    clone = CLONES / project["name"]
    branch = project.get("branch", "main")
    if not (clone / ".git").exists():
        CLONES.mkdir(parents=True, exist_ok=True)
        print(f"[{project['name']}] cloning {project['repo_url']} -> {clone}")
        _run(["git", "clone", "--depth", "1", "--branch", branch, project["repo_url"], str(clone)])
    else:
        _run(["git", "fetch", "--depth", "1", "origin", branch], cwd=clone)
        _run(["git", "reset", "--hard", f"origin/{branch}"], cwd=clone)
    return clone


def list_rounds(clone: Path, rounds_glob: str) -> list[str]:
    """Round identifiers = the directory names matched by rounds_glob (e.g. 2026-06-09-<label>)."""
    return sorted(p.name for p in clone.glob(rounds_glob) if p.is_dir())


def next_feedback_n(clone: Path, review_out_dir: str) -> int:
    out = clone / review_out_dir
    n = 0
    for f in out.glob("*mr-review-feedback-*.md") if out.exists() else []:
        try:
            n = max(n, int(f.stem.rsplit("-", 1)[-1]))
        except ValueError:
            pass
    return n + 1


def build_prompt(project: dict, round_name: str, review_rel: str) -> str:
    ctx = project.get("context_repos") or []
    ctx_note = (
        f"\n\nCONTEXT (read-only — do NOT review these as if they were the round): {ctx} are mounted as "
        "additional --add-dir so you can judge cross-project questions (e.g. is this round a genuine "
        "frontier of that parent program?). Review ONLY this repo's round; the context informs that "
        "judgment, it never substitutes for re-deriving this round.\n"
        if ctx else ""
    )
    return (
        "You are the cold reviewer ('Mr. Review') for this repository. You are starting COLD on purpose: "
        "your method is the standing brief in your system prompt; this project's own interpretations are "
        "kept off your desk deliberately, so you can only review what is in THIS repo plus that brief.\n\n"
        f"Review exactly ONE round: research/review-bundle/{round_name}/ (read its REVIEW-PROMPT / "
        "REVIEW-FOLLOWUP, any pre-registration, and the STANDING-BRIEF copy it shipped).\n\n"
        "Re-derive every number COLD from research/runs/ (and research/mr-review-history/ for prior "
        "method) — run the recompute scripts; never accept a figure on testimony. Hold yourself to the "
        "brief's falsifiers and correction principles. Claims and raw evidence only; no verdict language "
        "without a fresh adversarial check."
        + ctx_note +
        "\n\n"
        f"Write your review to {review_rel} (create it). That file is your only deliverable; when it is "
        "written and self-consistent with what you recomputed, you are done."
    )


def build_amendment_prompt(target: str, note: str, amend_rel: str) -> str:
    return (
        "You previously filed a cold review for this repository; it is in your conversation history. New "
        "evidence has been published and you are being RESUMED to file an AMENDMENT to your standing cold "
        "read — not a fresh review.\n\n"
        f"Amendment target: {target}\n" + (f"Operator note: {note}\n" if note else "") + "\n"
        "Re-derive any AFFECTED numbers COLD from the repo (run the recompute scripts; never accept a "
        "figure on testimony). Write ONLY the delta from your prior review: what changed, what you now "
        "retract or strengthen, any new falsifier. Do not restate your whole prior review. Stay inside "
        "the same skeptical standard you held before.\n\n"
        f"Write the amendment to {amend_rel} (create it). That file is your only deliverable."
    )


def _render_stream_event(line: str) -> str | None:
    """One stream-json event → a compact human line (tool calls + reasoning snippets), or None for
    events not worth showing. Defensive: a line that doesn't parse returns None (the raw is still logged)."""
    try:
        ev = json.loads(line)
    except Exception:
        return None
    t = ev.get("type")
    if t == "assistant":
        out = []
        for b in (ev.get("message") or {}).get("content") or []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                inp = b.get("input") or {}
                arg = inp.get("file_path") or inp.get("command") or inp.get("pattern") or inp.get("path") or inp.get("query") or inp.get("url") or ""
                out.append(f"  🔧 {b.get('name', 'tool')}  {str(arg)[:88]}")
            elif b.get("type") == "text":
                txt = " ".join(str(b.get("text") or "").split())
                if txt:
                    out.append(f"  💭 {txt[:140]}")
        return "\n".join(out) if out else None
    if t == "result":
        return f"  ✅ reviewer done ({ev.get('subtype', '')})"
    return None


def _invoke(cmd: list[str], prompt: str, clone: Path, log_name: str) -> subprocess.CompletedProcess:
    (HERE / "logs").mkdir(exist_ok=True)
    logf = HERE / "logs" / log_name
    if not STREAM:
        proc = _run(cmd, cwd=clone, check=False)
        logf.write_text((proc.stdout or "") + "\n--- stderr ---\n" + (proc.stderr or ""))
        return proc
    # --stream: ask the reviewer for stream-json + tee a readable feed live to the terminal AND the raw log.
    stream_cmd = cmd[:1] + ["--output-format", "stream-json", "--verbose"] + cmd[1:]
    print(f"  ── streaming reviewer (live) ── raw log: {logf}")
    with open(logf, "w", encoding="utf-8") as out:
        proc = subprocess.Popen(stream_cmd, cwd=str(clone), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        for line in proc.stdout:  # tee: raw → log, rendered → terminal, live
            out.write(line)
            rendered = _render_stream_event(line)
            if rendered:
                print(rendered, flush=True)
        proc.wait()
    return subprocess.CompletedProcess(stream_cmd, proc.returncode, "", "")


def _context_dirs(config: dict, project: dict) -> list[Path]:
    """Clones of OTHER registered projects this project may mount READ-ONLY as cross-project context
    (e.g. the parent research program a round claims to be a frontier of). Declared per-project as
    `context_repos: [<name>, ...]`; each is ensured (cold-pulled) and added via --add-dir alongside the
    round's own clone. The reviewer reviews only its own round — context informs judgment, not critique."""
    by_name = {p.get("name"): p for p in config.get("projects", [])}
    dirs: list[Path] = []
    for name in project.get("context_repos") or []:
        cp = by_name.get(name)
        if cp is None:
            print(f"[{project['name']}] context_repo {name!r} not registered — skipping")
            continue
        dirs.append(ensure_clone(cp))
    return dirs


def _fresh_cmd(prompt: str, brief: str, model: str, perm: str, clone: Path, session_id: str, context_dirs: list[Path] = []) -> list[str]:
    cmd = [
        "claude", "-p", prompt,
        "--append-system-prompt-file", brief,
        "--model", model,
        "--permission-mode", perm,
        "--add-dir", str(clone),
    ]
    for d in context_dirs:  # cross-project read-only context (the parent research program)
        cmd += ["--add-dir", str(d)]
    cmd += ["--session-id", session_id]
    return cmd


def _resume_cmd(prompt: str, model: str, perm: str, clone: Path, session_id: str, context_dirs: list[Path] = []) -> list[str]:
    # No brief on resume: the session already carries it. --resume reopens the same reviewer.
    cmd = [
        "claude", "-p", prompt,
        "--model", model,
        "--permission-mode", perm,
        "--add-dir", str(clone),
    ]
    for d in context_dirs:
        cmd += ["--add-dir", str(d)]
    cmd += ["--resume", session_id]
    return cmd


def dispatch(config: dict, project: dict, clone: Path, round_name: str, dry_run: bool) -> dict:
    """Fresh cold reviewer for an auto-detected round. Stamps a session_id so the round is amendable."""
    model = config.get("reviewer_model", "claude-opus-4-8")
    perm = config.get("reviewer_permission_mode", "bypassPermissions")
    brief = project["brief_path"]
    n = next_feedback_n(clone, project["review_out_dir"])
    today = dt.date.today().isoformat()
    review_rel = f"{project['review_out_dir']}/{today}-mr-review-feedback-{n}.md"
    prompt = build_prompt(project, round_name, review_rel)
    session_id = str(uuid.uuid4())
    cmd = _fresh_cmd(prompt, brief, model, perm, clone, session_id, context_dirs=_context_dirs(config, project))
    if dry_run:
        print(f"\n[{project['name']}] DRY-RUN would dispatch FRESH for round {round_name!r}:")
        print(f"  cwd: {clone}")
        print(f"  brief (system prompt): {brief}")
        print(f"  session-id: {session_id}  (stored, so a later request can resume this reviewer)")
        print(f"  review -> {review_rel}")
        print("  cmd: " + " ".join(("<prompt>" if c is prompt else c) for c in cmd))
        return {"dry_run": True, "review_file": review_rel, "session_id": session_id}

    if not Path(brief).exists():
        raise FileNotFoundError(f"brief_path missing (cold-read needs the method): {brief}")
    print(f"[{project['name']}] dispatching FRESH cold reviewer for {round_name} (session {session_id[:8]}) -> {review_rel}")
    proc = _invoke(cmd, prompt, clone, f"{project['name']}-{round_name}.log")
    wrote = (clone / review_rel).exists()
    print(f"[{project['name']}] reviewer exit={proc.returncode} review_written={wrote}")
    if wrote and project.get("auto_push_review"):
        _run(["git", "add", review_rel], cwd=clone)
        _run(["git", "commit", "-m", f"mr-review: {round_name} ({Path(review_rel).name})"], cwd=clone, check=False)
        _run(["git", "push"], cwd=clone, check=False)
        print(f"[{project['name']}] pushed review to origin")
    return {"status": "done", "mode": "fresh", "review_file": review_rel, "session_id": session_id, "exit": proc.returncode, "written": wrote, "console_released": True}


def _find_session(state: dict, project_name: str, resume_of: str) -> str | None:
    """Locate the stored session_id for a prior round or request lineage."""
    for key in (f"{project_name}::{resume_of}", f"{project_name}::request::{resume_of}"):
        rec = state.get(key)
        if rec and rec.get("session_id"):
            return rec["session_id"]
    return None


def dispatch_amendment(config: dict, project: dict, clone: Path, req: dict, state: dict, dry_run: bool) -> dict:
    """Resume a prior round's reviewer session to file an amendment to its standing cold read."""
    model = req.get("model") or config.get("reviewer_model", "claude-opus-4-8")
    perm = config.get("reviewer_permission_mode", "bypassPermissions")
    resume_of = req.get("resume_of", "")
    session_id = _find_session(state, project["name"], resume_of)
    today = dt.date.today().isoformat()
    out = clone / project["review_out_dir"]
    short = resume_of.replace("/", "-")[-40:]
    k = 1 + sum(1 for _ in (out.glob(f"*amendment-of-{short}*.md") if out.exists() else []))
    amend_rel = f"{project['review_out_dir']}/{today}-mr-review-amendment-of-{short}-{k}.md"
    prompt = build_amendment_prompt(req.get("target", ""), req.get("note", ""), amend_rel)
    if session_id is None:
        msg = f"no stored session_id for resume_of={resume_of!r} (only dispatches made after session-id capture are resumable)"
        if dry_run:
            print(f"[{project['name']}] DRY-RUN amendment NOT POSSIBLE: {msg}")
            return {"dry_run": True, "error": msg}
        raise RuntimeError(msg)
    cmd = _resume_cmd(prompt, model, perm, clone, session_id, context_dirs=_context_dirs(config, project))
    if dry_run:
        print(f"\n[{project['name']}] DRY-RUN would RESUME session {session_id} to amend {resume_of!r}:")
        print(f"  cwd: {clone}  (NO brief re-injected — already in the resumed session)")
        print(f"  amendment -> {amend_rel}")
        print("  cmd: " + " ".join(("<prompt>" if c is prompt else c) for c in cmd))
        return {"dry_run": True, "review_file": amend_rel, "session_id": session_id, "amends": resume_of}
    print(f"[{project['name']}] RESUMING reviewer session {session_id[:8]} to amend {resume_of} -> {amend_rel}")
    proc = _invoke(cmd, prompt, clone, f"{project['name']}-amendment-{short}-{k}.log")
    wrote = (clone / amend_rel).exists()
    print(f"[{project['name']}] amendment exit={proc.returncode} written={wrote}")
    return {"status": "done", "mode": "amendment", "amends": resume_of, "review_file": amend_rel, "session_id": session_id, "exit": proc.returncode, "written": wrote, "console_released": True}


def dispatch_fresh_request(config: dict, project: dict, clone: Path, req: dict, dry_run: bool) -> dict:
    """A fresh cold reviewer for an ad-hoc request (a specific round, or a free-form target)."""
    model = req.get("model") or config.get("reviewer_model", "claude-opus-4-8")
    perm = config.get("reviewer_permission_mode", "bypassPermissions")
    brief = project["brief_path"]
    today = dt.date.today().isoformat()
    rid = req["id"]
    review_rel = f"{project['review_out_dir']}/{today}-mr-review-request-{rid}.md"
    session_id = str(uuid.uuid4())
    if req.get("round"):
        prompt = build_prompt(project, req["round"], review_rel)
    else:
        prompt = (
            "You are the cold reviewer ('Mr. Review') for this repository, starting COLD: your method is "
            "the standing brief in your system prompt; review only what is in THIS repo plus that brief.\n\n"
            f"Review target: {req.get('target', '')}\n" + (f"Operator note: {req.get('note')}\n" if req.get("note") else "") + "\n"
            "Re-derive every number COLD from the repo (run the recompute scripts; never accept a figure on "
            "testimony). Hold yourself to the brief's falsifiers.\n\n"
            f"Write your review to {review_rel} (create it). That file is your only deliverable."
        )
    # Per-request extra mounts: a DECLARED exception to the clone-only marination boundary.
    # Each path is mounted read via --add-dir exactly as context_repos are; the request JSON is the
    # audit record of what the reviewer was allowed to see beyond the public clone. Missing paths fail
    # loudly rather than silently narrowing the reviewer's evidence.
    extra_dirs = [Path(p) for p in (req.get("extra_dirs") or [])]
    for p in extra_dirs:
        if not p.is_dir():
            raise FileNotFoundError(f"request {rid}: extra_dir missing or not a directory: {p}")
    cmd = _fresh_cmd(prompt, brief, model, perm, clone, session_id, context_dirs=_context_dirs(config, project) + extra_dirs)
    if dry_run:
        print(f"\n[{project['name']}] DRY-RUN FRESH request {rid!r} (model={model}):")
        print(f"  target: {req.get('round') or req.get('target')}")
        print(f"  session-id: {session_id}  review -> {review_rel}")
        print("  cmd: " + " ".join(("<prompt>" if c is prompt else c) for c in cmd))
        return {"dry_run": True, "review_file": review_rel, "session_id": session_id}
    if not Path(brief).exists():
        raise FileNotFoundError(f"brief_path missing: {brief}")
    print(f"[{project['name']}] dispatching FRESH cold reviewer for request {rid} (session {session_id[:8]}) -> {review_rel}")
    proc = _invoke(cmd, prompt, clone, f"{project['name']}-request-{rid}.log")
    wrote = (clone / review_rel).exists()
    print(f"[{project['name']}] reviewer exit={proc.returncode} written={wrote}")
    return {"status": "done", "mode": "fresh", "review_file": review_rel, "session_id": session_id, "exit": proc.returncode, "written": wrote, "console_released": True}


def _load_requests() -> list[dict]:
    """Top-level request files dropped in requests/ (not requests/done/). Each is one review request."""
    if not REQUESTS.exists():
        return []
    out = []
    for f in sorted(REQUESTS.glob("*.json")):
        try:
            req = json.loads(f.read_text())
        except json.JSONDecodeError:
            print(f"[requests] skipping unparseable {f.name}", file=sys.stderr)
            continue
        req.setdefault("id", f.stem)
        req["_path"] = str(f)
        out.append(req)
    return out


def process_requests(config: dict, dry_run: bool) -> int:
    reqs = _load_requests()
    if not reqs:
        return 0
    by_name = {p["name"]: p for p in config.get("projects", [])}
    state = load_state()
    handled = 0
    for req in reqs:
        rid = req["id"]
        project = by_name.get(req.get("project"))
        if project is None:
            print(f"[requests] {rid}: unknown project {req.get('project')!r}", file=sys.stderr)
            continue
        continuity = (req.get("continuity") or "fresh").lower()
        key = f"{project['name']}::request::{rid}"
        try:
            clone = ensure_clone(project)
        except subprocess.CalledProcessError as e:
            print(f"[requests] {rid}: clone/fetch failed: {e.stderr or e}", file=sys.stderr)
            continue
        try:
            if continuity == "resume":
                result = dispatch_amendment(config, project, clone, req, state, dry_run)
            else:
                result = dispatch_fresh_request(config, project, clone, req, dry_run)
        except Exception as exc:  # one bad request must not kill the pass
            print(f"[requests] {rid}: dispatch failed: {exc.__class__.__name__}: {exc}", file=sys.stderr)
            continue
        handled += 1
        if not dry_run and not result.get("error"):
            state[key] = {"dispatched_at": _now(), "continuity": continuity, **result}
            save_state(state)
            REQ_DONE.mkdir(parents=True, exist_ok=True)
            (REQ_DONE / f"{rid}.json").write_text(json.dumps({k: v for k, v in req.items() if k != "_path"}, indent=2) + "\n")
            Path(req["_path"]).unlink(missing_ok=True)
    print(f"\n{'(dry-run) ' if dry_run else ''}requests this pass: {handled}")
    return handled


def seed() -> int:
    """Baseline: mark every round CURRENTLY present as already-handled, WITHOUT dispatching. Run once at
    setup so the scheduler acts only on rounds that appear afterward — never re-reviews the backlog."""
    config = load_config()
    state = load_state()
    marked = 0
    now = _now()
    for project in config.get("projects", []):
        clone = ensure_clone(project)
        for round_name in list_rounds(clone, project["rounds_glob"]):
            key = f"{project['name']}::{round_name}"
            if key not in state:
                state[key] = {"seeded": True, "at": now}
                marked += 1
    save_state(state)
    print(f"seeded {marked} existing round(s) as already-handled — watching starts fresh from the next one")
    return marked


def run_once(dry_run: bool) -> int:
    config = load_config()
    state = load_state()
    if not dry_run and not STATE.exists():
        print("[scheduler] no baseline — run `python3 scheduler.py --seed` once to mark existing rounds handled, then --once/--watch", file=sys.stderr)
        return 0
    dispatched = 0
    for project in config.get("projects", []):
        try:
            clone = ensure_clone(project)
        except subprocess.CalledProcessError as e:
            print(f"[{project['name']}] clone/fetch failed: {e.stderr or e}", file=sys.stderr)
            continue
        for round_name in list_rounds(clone, project["rounds_glob"]):
            key = f"{project['name']}::{round_name}"
            if key in state:
                continue
            result = dispatch(config, project, clone, round_name, dry_run)
            dispatched += 1
            if not dry_run:
                state[key] = {"dispatched_at": _now(), **result}
                save_state(state)
    print(f"\n{'(dry-run) ' if dry_run else ''}new rounds this pass: {dispatched}")
    return dispatched


def main() -> int:
    ap = argparse.ArgumentParser(description="Dispatch cold reviewers on new review rounds (fresh or resumed).")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="detect + print the dispatch, no LLM spend, no state change")
    g.add_argument("--once", action="store_true", help="dispatch new rounds + process requests once, then exit")
    g.add_argument("--watch", action="store_true", help="poll forever")
    g.add_argument("--seed", action="store_true", help="mark all current rounds handled (no dispatch) — run once at setup")
    ap.add_argument("--requests", action="store_true", help="process the requests/ queue (fresh or resume); honors --dry-run")
    ap.add_argument("--stream", action="store_true", help="tee a live human-readable tool-use feed from the reviewer (stream-json); use with --once/--watch")
    args = ap.parse_args()
    global STREAM
    STREAM = args.stream

    if args.seed:
        seed()
        return 0
    if args.requests:
        process_requests(load_config(), dry_run=args.dry_run)
        return 0
    if args.watch:
        interval = load_config().get("poll_seconds", 600)
        print(f"[scheduler] watching every {interval}s — Ctrl-C to stop")
        while True:
            try:
                process_requests(load_config(), dry_run=False)
                run_once(dry_run=False)
            except Exception as exc:  # never let one bad pass kill the watch
                print(f"[scheduler] pass error (continuing): {exc.__class__.__name__}: {exc}", file=sys.stderr)
            time.sleep(interval)
    else:
        process_requests(load_config(), dry_run=args.dry_run)
        run_once(dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
