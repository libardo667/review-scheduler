"""Probe the same namespace and launch path used by a real queued review."""

import os
import shutil
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import isolation
import scheduler as s


class Isolation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = self.base = Path(temp.name)
        repo = self.repo = base / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "source").write_text("committed")
        subprocess.run(["git", "add", "source"], cwd=repo, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-qm",
                "evidence",
            ],
            cwd=repo,
            check=True,
        )
        (repo / "source").write_text("dirty")
        (repo / "untracked").write_text("draft")
        (base / "brief").write_text("method")
        (base / "outside").write_text("private")
        self.sid = str(uuid.uuid4())
        self.enterContext(patch.object(s, "HERE", base))

    def test_snapshot_uses_only_committed_blobs(self):
        target = self.base / "export"
        isolation.export_tree(self.repo, target)
        self.assertEqual(list(target.iterdir()), [target / "source"])
        self.assertEqual((target / "source").read_text(), "committed")

    def test_missing_isolation_never_falls_back_to_host(self):
        with (
            patch.object(shutil, "which", return_value=None),
            patch.object(subprocess, "run") as run,
        ):
            with self.assertRaises(RuntimeError):
                s._invoke(["claude"], "", self.repo, "probe.log")
            run.assert_not_called()

    @unittest.skipUnless(os.environ.get("TEST_BWRAP") == "1", "enable native Linux isolation probe")
    def test_real_container_boundary_and_session_resume(self):
        # A standalone probe takes the place of the model. It makes no network requests.
        probe = self.base / "claude"
        probe.write_text("""#!/usr/bin/python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
resume = '--resume' in args
session = args[args.index('--resume' if resume else '--session-id') + 1]
assert Path.cwd() == Path('/review')
assert Path('source').read_text() == 'committed'
assert not Path('untracked').exists() and not Path('.git').exists()
assert not Path(args[args.index('-p')+1]).exists()
assert 'SCHEDULER_PRIVATE' not in os.environ
assert not Path('/proc/1/root' + args[args.index('-p')+1]).exists()
assert Path.home() == Path('/home/reviewer')
assert not Path('/home/reviewer/.ssh').exists()
try:
    Path('source').write_text('overwrite')
except OSError:
    pass
else:
    raise AssertionError('snapshot is writable')
marker = Path.home() / 'marker'
if resume:
    assert marker.read_text() == session
else:
    assert not marker.exists() and Path('/brief.md').read_text() == 'method'
    marker.write_text(session)
print(json.dumps(dict(type='result', subtype='success', is_error=False,
                      session_id=session, result='checked boundary')))
""")
        probe.chmod(0o755)
        env = dict(
            PATH=str(self.base) + os.pathsep + os.environ["PATH"],
            SCHEDULER_PRIVATE="never pass",
            CLAUDE_CODE_OAUTH_TOKEN="fixture",
        )
        with patch.dict(os.environ, env):
            for index in range(3):
                sid = self.sid if index < 2 else str(uuid.uuid4())
                prompt = str(self.base / "outside")
                brief = str(self.base / "brief")
                with patch.object(s, "STREAM", index == 1):
                    cmd = s._command(prompt, "opus", "dontAsk", sid, [], brief, resume=index == 1)
                    name = f"reports/review-{index}.md"
                    result = s.deliver(cmd, prompt, self.repo, "probe.log", name, sid)
                self.assertTrue(result["delivered"], (self.base / "logs/probe.log").read_text())
                self.assertEqual((self.repo / name).read_text().strip(), "checked boundary")
        self.assertEqual((self.repo / "source").read_text(), "dirty")
