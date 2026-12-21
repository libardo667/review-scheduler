"""Linux reviewer boundary. The host owns Git, the queue, reports and publication."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path


def export_tree(repo: Path, destination: Path) -> None:
    """Materialize committed blobs only. No .git, filters, working edits or untracked files."""
    listing = subprocess.check_output(["git", "ls-tree", "-rz", "HEAD"], cwd=repo)
    destination.mkdir()
    with subprocess.Popen(
        ["git", "cat-file", "--batch"], cwd=repo, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as git:
        assert git.stdin and git.stdout
        for record in listing.split(b"\0"):
            if not record:
                continue
            meta, name = record.split(b"\t", 1)
            mode, kind, oid = meta.split()
            relative = Path(os.fsdecode(name))
            if kind != b"blob" or relative.is_absolute() or ".." in relative.parts:
                raise ValueError(f"unsupported tree entry: {relative}")
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            git.stdin.write(oid + b"\n")
            git.stdin.flush()
            received, objtype, size = git.stdout.readline().split()
            if received != oid or objtype != b"blob":
                raise ValueError("unexpected Git object")
            remaining = int(size)
            if mode == b"120000":
                link = Path(os.fsdecode(git.stdout.read(remaining)))
                if link.is_absolute() or not (target.parent / link).resolve().is_relative_to(
                    destination
                ):
                    raise ValueError("symlink leaves published tree")
                target.symlink_to(link)
            else:
                with target.open("xb") as out:
                    while remaining:
                        chunk = git.stdout.read(min(remaining, 65536))
                        if not chunk:
                            raise ValueError("truncated blob")
                        out.write(chunk)
                        remaining -= len(chunk)
                if mode == b"100755":
                    target.chmod(0o755)
            if git.stdout.read(1) != b"\n":
                raise ValueError("invalid Git object boundary")
        git.stdin.close()
        if git.wait():
            raise RuntimeError("could not export published tree")


@contextmanager
def isolated(command: list[str], clone: Path, sessions: Path, *, network: bool = True):
    """Provide a minimal mount namespace and scrub the inherited process environment."""
    bwrap = shutil.which("bwrap")
    reviewer = shutil.which("claude")
    if not bwrap or not reviewer:
        raise RuntimeError("Linux Bubblewrap and standalone Claude Code are required")
    args = command[1:].copy()
    resume = "--resume" in args
    session_id = args[args.index("--resume" if resume else "--session-id") + 1]
    if str(uuid.UUID(session_id)) != session_id:
        raise ValueError("invalid reviewer session")
    sessions.mkdir(mode=0o700, exist_ok=True)
    home = sessions / session_id
    if resume:
        if not home.is_dir() or home.is_symlink():
            raise ValueError("private reviewer session unavailable")
    else:
        home.mkdir(mode=0o700)
    env = {
        "HOME": "/home/reviewer",
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }
    if network:
        for key in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"):
            if os.environ.get(key):
                env[key] = os.environ[key]
                break
        else:
            raise RuntimeError("supply CLAUDE_CODE_OAUTH_TOKEN or ANTHROPIC_API_KEY")
    with tempfile.TemporaryDirectory(prefix="cold-review-") as directory:
        root = Path(directory)
        export_tree(clone, root / "repo")
        box = [
            bwrap,
            "--unshare-all",
            "--unshare-user",
            "--die-with-parent",
            "--new-session",
            "--disable-userns",
            "--cap-drop",
            "ALL",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--bind",
            str(home),
            "/home/reviewer",
            "--ro-bind",
            str(root / "repo"),
            "/review",
            "--ro-bind",
            str(Path(reviewer).resolve()),
            "/opt/claude",
        ]
        for path in ("/usr/bin", "/usr/lib", "/usr/lib64", "/usr/share", "/etc/ssl/certs"):
            if Path(path).exists():
                box += ["--ro-bind", path, path]
        for name in ("bin", "lib", "lib64"):
            if Path("/usr", name).exists():
                box += ["--symlink", "usr/" + name, "/" + name]
        if network:
            box += ["--share-net"]
            for path in ("/etc/resolv.conf", "/etc/nsswitch.conf"):
                if Path(path).is_file():
                    box += ["--ro-bind", str(Path(path).resolve()), path]
        if "--append-system-prompt-file" in args:
            i = args.index("--append-system-prompt-file") + 1
            brief = Path(args[i])
            if not brief.is_absolute() or not brief.is_file():
                raise ValueError("expected an absolute brief path")
            box += ["--ro-bind", str(brief.resolve()), "/brief.md"]
            args[i] = "/brief.md"
        for i, arg in enumerate(args):
            if arg == "--add-dir":
                snapshot = root / f"context-{i}"
                export_tree(Path(args[i + 1]), snapshot)
                args[i + 1] = f"/context/{i}"
                box += ["--ro-bind", str(snapshot), args[i + 1]]
        yield box + ["--chdir", "/review", "--", "/opt/claude", *args], env
