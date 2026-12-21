"""Offline user paths. No network, Claude account, or real publication."""

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import scheduler as s


def response(cmd, code, body, **overrides):
    flag = "--resume" if "--resume" in cmd else "--session-id"
    envelope = dict(
        type="result",
        subtype="success",
        is_error=False,
        result=body,
        session_id=cmd[cmd.index(flag) + 1],
    )
    return subprocess.CompletedProcess(cmd, code, json.dumps({**envelope, **overrides}))


class Delivery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.clone = self.root / "clone"
        self.out = self.clone / "reviews"
        self.out.mkdir(parents=True)
        self.requests = self.root / "requests"
        self.requests.mkdir()
        brief = self.root / "brief"
        brief.write_text("Test the claims.")
        self.project = dict(
            name="lab", brief_path=str(brief), review_out_dir="reviews", rounds_glob="rounds/*"
        )
        self.config = dict(projects=[self.project])
        self.enterContext(
            patch.multiple(
                s,
                REQUESTS=self.requests,
                REQ_DONE=self.requests / "done",
                STATE=self.root / "state.json",
                CLONES=self.root / "clones",
                CONFIG=self.root / "projects.json",
            )
        )
        s.CONFIG.write_text(json.dumps(self.config))
        self.launch = self.enterContext(patch.object(s, "_invoke"))
        self.enterContext(patch.object(s, "ensure_clone", return_value=self.clone))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def request(self, name="first", **extra):
        path = self.requests / (name + ".json")
        path.write_text(json.dumps(dict(project="lab", target="fixture", **extra)))
        return path

    def reviewer(self, code, body=None):
        def fake(cmd, prompt, clone, log_name):
            return response(cmd, code, body)

        self.launch.side_effect = fake

    def cli(self, *args):
        with patch.object(sys, "argv", ["scheduler.py", *args]):
            return s.main()

    def test_delivery_and_resume(self):
        self.reviewer(0, "observed result")
        self.request()
        self.assertEqual(self.cli("--requests"), 0)
        self.assertTrue((s.REQ_DONE / "first.json").is_file())
        state = s.load_state()["lab::request::first"]
        self.assertEqual(state["status"], "done")
        cmd = self.launch.call_args.args[0]
        self.assertNotIn("bypassPermissions", cmd)
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Read,Glob,Grep")
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("--strict-mcp-config", cmd)
        self.request("second", continuity="resume", resume_of="first")
        self.assertEqual(self.cli("--requests"), 0)
        resume = self.launch.call_args.args[0]
        self.assertEqual(resume[resume.index("--resume") + 1], state["session_id"])
        self.assertNotIn("bypassPermissions", resume)

    def test_failure_is_visible_and_not_retried_on_watch(self):
        self.reviewer(7, "partial output")
        self.request()
        self.assertNotEqual(self.cli("--requests"), 0)
        self.assertFalse((s.REQ_DONE / "first.json").exists())
        self.assertEqual(s.load_state()["lab::request::first"]["status"], "failed")
        self.assertTrue((self.requests / "failed/first.json").is_file())
        self.cli("--requests")
        self.launch.assert_called_once()

    def test_no_report_and_empty_report_fail(self):
        for name, body in (("absent", None), ("empty", " \n")):
            with self.subTest(name=name):
                self.request(name)
                self.reviewer(0, body)
                self.assertNotEqual(self.cli("--requests"), 0)
                self.assertFalse((s.REQ_DONE / (name + ".json")).exists())

    def test_preexisting_report_cannot_count_as_delivery(self):
        self.request()
        old = self.out / f"{s.dt.date.today().isoformat()}-mr-review-request-first.md"
        old.write_text("old")
        self.reviewer(0)
        self.assertNotEqual(self.cli("--requests"), 0)
        self.launch.assert_not_called()
        self.assertEqual(old.read_text(), "old")

    def test_round_failure_cannot_publish_or_resume(self):
        self.enterContext(patch.object(s, "list_rounds", return_value=["a"]))
        self.project["auto_push_review"] = True
        s.CONFIG.write_text(json.dumps(self.config))
        s.save_state({"baseline:lab": s._baseline(self.project)})
        self.reviewer(2, "partial output")
        with patch.object(
            s, "_run", return_value=subprocess.CompletedProcess([], 0, "x\nx\n")
        ) as git:
            self.assertNotEqual(self.cli("--once"), 0)
            self.assertEqual([call.args[0][1] for call in git.call_args_list], ["rev-parse"])
        self.assertIsNone(s._find_session(s.load_state(), "lab", "a"))
        self.cli("--once")
        self.launch.assert_called_once()

    def test_success_subtype_can_carry_an_api_error(self):
        for i, overrides in enumerate(
            [
                {"is_error": True},
                {"session_id": "different"},
                {"earlier_results": ["other"]},
                {"type": "assistant"},
            ]
        ):
            self.request(str(i))
            self.launch.side_effect = lambda cmd, *_args, **kw: response(
                cmd, 0, "Looks successful", **kw
            )
            from functools import partial

            self.launch.side_effect = partial(self.launch.side_effect, **overrides)
            self.assertEqual(self.cli("--requests"), 1)
        self.assertFalse(list(self.out.iterdir()))

    def test_bad_requests_do_not_fall_back_to_fresh(self):
        for i, kwargs in enumerate(
            (
                dict(id="../invalid"),
                dict(continuity="reume"),
                dict(continuity="resume", resume_of="missing"),
            )
        ):
            self.request(str(i), **kwargs)
        (self.requests / "broken.json").write_text("[")
        self.assertEqual(self.cli("--requests", "--dry-run"), 1)
        self.assertFalse(s.STATE.exists())
        self.assertEqual(self.cli("--requests"), 1)
        self.assertEqual(len(list((self.requests / "failed").glob("*.json"))), 4)
        self.launch.assert_not_called()

    def test_interrupted_request_never_automatically_replayed(self):
        self.launch.side_effect = KeyboardInterrupt
        self.request()
        with self.assertRaises(KeyboardInterrupt):
            self.cli("--requests")
        self.assertEqual(s.load_state()["lab::request::first"]["status"], "started")
        self.assertEqual(self.cli("--requests"), 1)
        self.launch.assert_called_once()

    def test_output_must_stay_in_clone(self):
        outside = self.root / "elsewhere"
        outside.mkdir()
        (self.clone / "linked").symlink_to(outside, target_is_directory=True)
        for directory in ("linked", "../elsewhere", str(outside)):
            with self.assertRaises(ValueError):
                s._report_path(self.clone, directory + "/a.md")

    def test_failed_publication_is_separate_from_delivery(self):
        def git(command, cwd):
            if "push" in command:
                raise subprocess.CalledProcessError(1, command)
            return subprocess.CompletedProcess(command, 0, "x\nx\n" if len(command) > 3 else "x\n")

        self.project.update(auto_push_review=True, repo_url="x")
        self.reviewer(0, "report")
        with patch.object(s, "_run", side_effect=git):
            result = s.dispatch({}, self.project, self.clone, "abc", False)
        self.assertTrue(result["delivered"])
        self.assertFalse(result["published"])
        self.assertEqual(result["status"], "failed")

    def test_legacy_or_failed_record_does_not_authorize_resume(self):
        for state in (dict(status="done", exit=0), dict(status="failed", delivered=True)):
            state["session_id"] = "old"
            self.assertIsNone(s._find_session({"lab::request::one": state}, "lab", "one"))

    def test_old_permission_bypass_requires_migration(self):
        with self.assertRaises(ValueError):
            s.permission_mode({"reviewer_permission_mode": "bypassPermissions"})

    def test_request_does_not_seed_backlog(self):
        self.enterContext(patch.object(s, "list_rounds", return_value=["past", "older"]))
        self.reviewer(0, "delivered")
        self.request()
        self.assertEqual(self.cli("--once"), 1)
        self.launch.assert_called_once()
        s.seed()
        self.assertEqual(self.cli("--once"), 0)
        self.launch.assert_called_once()

    def test_ambiguous_lineage_is_not_silently_resumed(self):
        record = dict(status="done", delivered=True)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            s._find_session(
                {
                    "lab::a": dict(record, session_id="round"),
                    "lab::request::a": dict(record, session_id="request"),
                },
                "lab",
                "a",
            )

    def test_interrupted_archive_is_idempotent(self):
        self.reviewer(0, "delivered")
        self.request()
        with patch.object(Path, "rename", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.cli("--requests")
        self.assertEqual(self.cli("--requests"), 0)
        self.assertTrue((s.REQ_DONE / "first.json").is_file())
        self.launch.assert_called_once()
        self.request(note="changed")
        self.assertEqual(self.cli("--requests"), 1)
        self.launch.assert_called_once()


class LocalWorkflow(unittest.TestCase):
    def test_seed_fetch_publish_and_preserve_local_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin"
            env = {
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.invalid",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.invalid",
                "GIT_CONFIG_GLOBAL": str(root / "empty"),
            }
            self.enterContext(patch.dict("os.environ", env))
            self.enterContext(
                patch.multiple(
                    s,
                    CONFIG=root / "projects.json",
                    STATE=root / "state.json",
                    CLONES=root / "clones",
                    REQUESTS=root / "requests",
                )
            )
            source = root / "source"
            s._run(["git", "init", "-q", "--bare", "-b", "main", str(origin)])
            s._run(["git", "clone", str(origin), str(source)])
            brief = root / "brief"
            brief.write_text("method")
            project = dict(
                name="lab",
                repo_url=origin.as_uri(),
                rounds_glob="rounds/*",
                review_out_dir="reviews",
                auto_push_review=True,
                brief_path=str(brief),
            )
            s.CONFIG.write_text(json.dumps({"projects": [project]}))

            def publish_round(label):
                folder = source / "rounds" / label
                folder.mkdir(parents=True)
                (folder / "test").write_text("control")
                s._run(["git", "add", "."], cwd=source)
                s._run(["git", "commit", "-m", label], cwd=source)
                s._run(["git", "push"], cwd=source)

            def reviewer(cmd, prompt, clone, log_name):
                source_path = prompt.split("Review exactly ONE round: ")[1].split("/ (read")[0]
                body = (clone / source_path / "test").read_text()
                (clone / "unrelated").write_text("never publish")
                s._run(["git", "add", "unrelated"], cwd=clone)
                return response(cmd, 0, body)

            publish_round("before")
            s.seed()
            draft = s.CLONES / "lab/rounds/after"
            draft.mkdir()
            (draft / "private").write_text("unpublished")
            with patch.object(s, "_invoke") as launch:
                self.assertEqual(s.run_once(False), 0)
                launch.assert_not_called()
            self.assertNotIn("lab::after", s.load_state())
            publish_round("after")
            s.seed()  # a second seed must not mask a newly published round
            with patch.object(s, "_invoke", side_effect=reviewer) as launch:
                self.assertEqual(s.run_once(False), 0)
                launch.assert_called_once()
            record = s.load_state()["lab::after"]
            self.assertTrue(record["published"])
            tree = s._run(["git", "ls-tree", "-r", "--name-only", "main"], cwd=origin).stdout
            self.assertIn(record["review_file"], tree.splitlines())
            self.assertNotIn("unrelated", tree)
            self.assertEqual(
                s._run(["git", "show", "main:" + record["review_file"]], cwd=origin).stdout.strip(),
                "control",
            )
            with self.assertRaises(ValueError):
                s.ensure_clone(dict(project, repo_url=str(root / "different")))
            clone = s.CLONES / "lab"
            s._run(["git", "remote", "set-url", "--push", "origin", "wrong"], cwd=clone)
            with self.assertRaises(ValueError):
                s.ensure_clone(project)
            s._run(["git", "remote", "set-url", "--push", "origin", origin.as_uri()], cwd=clone)
            local = s.CLONES / "lab" / "rounds/after/test"
            local.write_text("operator edit")
            self.assertEqual(s.run_once(False), 1)
            self.assertEqual(local.read_text(), "operator edit")
