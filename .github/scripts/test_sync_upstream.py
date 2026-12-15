import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError

import sync_upstream as sync


REPOSITORY = "telia-actions/reviewdog-eslint"


class PreflightTests(unittest.TestCase):
    def test_requires_manually_disabled_release_workflow(self):
        api = Mock()
        api.request.return_value = {"state": "disabled_manually"}
        sync.check_release_workflow(api, REPOSITORY)
        api.request.assert_called_once_with(
            "GET", f"/repos/{REPOSITORY}/actions/workflows/release.yml"
        )
        for state in ("active", "disabled_inactivity"):
            with self.subTest(state=state):
                api.request.return_value = {"state": state}
                with self.assertRaisesRegex(RuntimeError, "Disable the fork's release"):
                    sync.check_release_workflow(api, REPOSITORY)

    def test_failed_preflight_prevents_all_publishing(self):
        with (
            patch.dict(os.environ, {
                "GH_TOKEN": "test-token", "GITHUB_REPOSITORY": REPOSITORY,
                "DEFAULT_BRANCH": "master",
            }),
            patch.object(sync, "check_release_workflow",
                         side_effect=RuntimeError("workflow active")),
            patch.object(sync, "sync_code") as code,
            patch.object(sync, "sync_releases") as releases,
        ):
            with self.assertRaisesRegex(RuntimeError, "workflow active"):
                sync.main()
        code.assert_not_called()
        releases.assert_not_called()


class ReleaseTests(unittest.TestCase):
    def test_release_without_notes_is_created_with_empty_body(self):
        source = {
            "id": 1, "tag_name": "v1.1.2", "name": "Release v1.1.2",
            "body": None, "draft": False, "prerelease": False,
            "published_at": "2019-12-04",
        }
        api = Mock()
        api.paginate.side_effect = [[source], []]
        api.request.side_effect = [{"tag_name": "v2"}, {"id": 10}]
        with patch.object(sync, "sync_assets"):
            sync.sync_releases(api, REPOSITORY)
        self.assertEqual(api.request.call_args.args[2]["body"], "")

    def test_api_error_reports_response_details_and_preserves_http_error(self):
        error = HTTPError(
            "https://api.github.com/repos/o/r/releases", 422,
            "Unprocessable Entity", {},
            io.BytesIO(b'{"message":"Validation Failed","errors":[{"field":"body"}]}'),
        )
        with (
            patch.object(sync, "urlopen", side_effect=error),
            patch.object(sync.time, "sleep"),
            patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            with self.assertRaises(HTTPError) as raised:
                sync.GitHub("test-token").request("POST", "/repos/o/r/releases", {})
        self.assertIs(raised.exception, error)
        self.assertIn("HTTP 422", stderr.getvalue())
        self.assertIn('"field":"body"', stderr.getvalue())

    def test_backfills_releases_and_updates_existing_metadata(self):
        source = [
            {"id": 3, "tag_name": "v3", "name": "Draft", "body": "",
             "draft": True, "prerelease": False, "published_at": None},
            {"id": 2, "tag_name": "v2-rc", "name": "Preview", "body": "Preview notes",
             "draft": False, "prerelease": True, "published_at": "2026-02-01"},
            {"id": 1, "tag_name": "v1", "name": "Stable", "body": "Stable notes",
             "draft": False, "prerelease": False, "published_at": "2026-01-01"},
        ]
        api = Mock()
        api.paginate.side_effect = [
            source, [{"id": 10, "tag_name": "v1"}],
        ]
        api.request.side_effect = [
            {"tag_name": "v1"}, {"id": 10}, {"id": 20},
        ]
        with patch.object(sync, "sync_assets") as assets:
            sync.sync_releases(api, REPOSITORY)
        requests = api.request.call_args_list
        self.assertEqual(requests[1].args[:2], (
            "PATCH", f"/repos/{REPOSITORY}/releases/10"
        ))
        self.assertEqual(requests[1].args[2], {
            "tag_name": "v1", "name": "Stable", "body": "Stable notes",
            "draft": False, "prerelease": False, "make_latest": "true",
        })
        self.assertEqual(requests[2].args[:2], (
            "POST", f"/repos/{REPOSITORY}/releases"
        ))
        self.assertTrue(requests[2].args[2]["prerelease"])
        self.assertEqual(requests[2].args[2]["make_latest"], "false")
        self.assertEqual(assets.call_count, 2)

    def test_no_stable_release_and_api_errors(self):
        api = Mock()
        api.paginate.side_effect = [[], []]
        api.request.side_effect = HTTPError("", 404, "Not Found", {}, None)
        sync.sync_releases(api, REPOSITORY)
        api.paginate.side_effect = [[], []]
        api.request.side_effect = HTTPError("", 403, "Forbidden", {}, None)
        with self.assertRaises(HTTPError):
            sync.sync_releases(api, REPOSITORY)

    def test_unchanged_historical_releases_are_not_republished(self):
        source = [
            {"id": 1, "tag_name": "v1", "name": "Stable", "body": "Notes",
             "draft": False, "prerelease": False, "published_at": "2026-01-01"},
            {"id": 2, "tag_name": "v2", "name": "Latest", "body": "New notes",
             "draft": False, "prerelease": False, "published_at": "2026-02-01"},
        ]
        api = Mock()
        api.paginate.side_effect = [source, source]
        api.request.side_effect = [{"tag_name": "v2"}, source[1]]
        with patch.object(sync, "sync_assets") as assets:
            sync.sync_releases(api, REPOSITORY)
        self.assertEqual(api.request.call_count, 2)
        self.assertEqual(api.request.call_args.args[:2], (
            "PATCH", f"/repos/{REPOSITORY}/releases/2"
        ))
        self.assertEqual(assets.call_count, 2)

    def test_reconciles_assets_and_detects_changed_digest(self):
        source = {
            "id": 1, "name": "bundle +.zip", "label": "Download +",
            "size": 3, "content_type": "application/zip", "digest": "sha256:new",
            "updated_at": "2026-01-01", "browser_download_url": "https://example.com/a",
        }
        target = dict(source, id=2, digest="sha256:old", updated_at="2026-02-01")
        obsolete = dict(source, id=3, name="obsolete")
        api = Mock()
        api.paginate.side_effect = [[source], [target, obsolete]]
        api.download.return_value = b"new"
        sync.sync_assets(api, REPOSITORY, {"id": 10}, {"id": 20})
        self.assertEqual(api.request.call_args_list, [
            call("DELETE", f"/repos/{REPOSITORY}/releases/assets/2"),
            call("POST", f"/repos/{REPOSITORY}/releases/20/assets"
                 "?name=bundle%20%2B.zip&label=Download%20%2B",
                 b"new", "application/zip"),
            call("DELETE", f"/repos/{REPOSITORY}/releases/assets/3"),
        ])
        api.reset_mock()
        api.paginate.side_effect = [[source], [dict(source, id=4)]]
        sync.sync_assets(api, REPOSITORY, {"id": 10}, {"id": 20})
        api.request.assert_not_called()
        api.download.assert_not_called()

    def test_upload_uses_upload_host_and_pagination_reads_all_pages(self):
        response = Mock()
        response.read.return_value = b'{"id": 1}'
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        with patch.object(sync, "urlopen", return_value=response) as urlopen:
            sync.GitHub("test-token").request(
                "POST", "/repos/o/r/releases/1/assets?name=a.zip",
                b"zip", "application/zip",
            )
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url,
                         "https://uploads.github.com/repos/o/r/releases/1/assets?name=a.zip")
        self.assertEqual(request.data, b"zip")
        api = sync.GitHub("test-token")
        with patch.object(api, "request", side_effect=[list(range(100)), [100]]) as request:
            self.assertEqual(list(api.paginate("/releases")), list(range(101)))
        self.assertEqual(request.call_args_list, [
            call("GET", "/releases?per_page=100&page=1"),
            call("GET", "/releases?per_page=100&page=2"),
        ])


class GitTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.previous_cwd = Path.cwd()
        self.addCleanup(os.chdir, self.previous_cwd)
        self.upstream = self.root / "upstream"
        self.origin = self.root / "origin.git"
        self.fork = self.root / "fork"
        self.run_git("init", "--initial-branch=master", str(self.upstream))
        os.chdir(self.upstream)
        self.run_git("config", "user.name", "Test")
        self.run_git("config", "user.email", "test@example.com")
        (self.upstream / "action.yml").write_text("initial\n")
        self.run_git("add", ".")
        self.run_git("commit", "-m", "initial")
        self.initial = self.run_git("rev-parse", "HEAD")
        self.run_git("tag", "v1.0.0")
        self.run_git("tag", "v1")
        self.run_git("clone", "--bare", str(self.upstream), str(self.origin))
        self.run_git("clone", str(self.origin), str(self.fork))
        os.chdir(self.fork)
        self.run_git("config", "user.name", "Test")
        self.run_git("config", "user.email", "test@example.com")
        (self.fork / "automation").write_text("keep fork automation\n")
        self.run_git("add", ".")
        self.run_git("commit", "-m", "fork automation")
        self.api = Mock()
        self.api.request.return_value = {"default_branch": "master"}
        self.real_git = sync.git
        self.git_patch = patch.object(sync, "git", side_effect=self.local_git)
        self.git_mock = self.git_patch.start()
        self.addCleanup(self.git_patch.stop)

    def run_git(self, *args):
        return subprocess.run(
            ["git", *args], check=True, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ).stdout.strip()

    def local_git(self, *args, **kwargs):
        args = [
            str(self.upstream) if arg == f"https://github.com/{sync.UPSTREAM}.git" else arg
            for arg in args
        ]
        return self.real_git(*args, **kwargs)

    def test_preserves_fork_and_mirrors_exact_historical_and_moving_tags(self):
        os.chdir(self.upstream)
        (self.upstream / "action.yml").write_text("upstream update\n")
        self.run_git("commit", "-am", "update")
        self.run_git("tag", "-a", "v1.1.0", "-m", "annotated release")
        self.run_git("tag", "-f", "v1")
        expected = {
            tag: self.run_git("rev-parse", f"refs/tags/{tag}")
            for tag in ("v1", "v1.0.0", "v1.1.0")
        }
        os.chdir(self.fork)
        sync.sync_code(self.api, REPOSITORY, "master")
        sync.sync_code(self.api, REPOSITORY, "master")
        tag_pushes = [
            entry for entry in self.git_mock.call_args_list
            if entry.args[:2] == ("push", "--atomic")
        ]
        self.assertEqual(len(tag_pushes), 2)
        self.assertEqual(tag_pushes[0].kwargs, {})
        self.assertEqual((self.fork / "automation").read_text(), "keep fork automation\n")
        self.assertEqual((self.fork / "action.yml").read_text(), "upstream update\n")
        for tag, sha in expected.items():
            self.assertEqual(self.run_git(
                "--git-dir", str(self.origin), "rev-parse", f"refs/tags/{tag}"
            ), sha)

    def test_merge_conflict_does_not_publish_branch_or_tags(self):
        os.chdir(self.upstream)
        (self.upstream / "action.yml").write_text("upstream change\n")
        self.run_git("commit", "-am", "upstream change")
        self.run_git("tag", "v2")
        os.chdir(self.fork)
        (self.fork / "action.yml").write_text("fork change\n")
        self.run_git("commit", "-am", "fork change")
        with self.assertRaises(subprocess.CalledProcessError):
            sync.sync_code(self.api, REPOSITORY, "master")
        self.assertEqual(self.run_git(
            "--git-dir", str(self.origin), "rev-parse", "master"
        ), self.initial)
        self.assertEqual(self.run_git(
            "--git-dir", str(self.origin), "tag", "--list", "v2"
        ), "")


if __name__ == "__main__":
    unittest.main()
