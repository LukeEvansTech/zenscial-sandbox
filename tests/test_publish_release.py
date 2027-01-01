"""The published release must survive every failure while it is being replaced.

GitHub is an in-memory fake that rejects a second published release on one tag;
nothing here touches the network.
"""
import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import publish_release as P  # noqa: E402


class FakeGitHub:
    def __init__(self):
        self.releases: dict[int, dict] = {}
        self.assets: dict[int, list[dict]] = {}
        self.tags: dict[str, str] = {}
        self.next_id = 1
        # (method, regex, times, applied): fail matching calls; applied=True
        # means the server acted on the request but the response was lost.
        self.faults: list[list] = []

    def fail(self, method, pattern, times=1, applied=False, when=lambda body: True):
        self.faults.append([method, pattern, times, applied, when])

    def __call__(self, method, endpoint, body=None, upload=None):
        for fault in self.faults:
            m, pattern, times, applied, when = fault
            if times and m == method and re.search(pattern, endpoint) and when(body):
                fault[2] -= 1
                if applied:
                    self.handle(method, endpoint, body, upload)
                raise P.PublishError(f"injected: {method} {endpoint}")
        return self.handle(method, endpoint, body, upload)

    def handle(self, method, endpoint, body, upload):
        path = re.sub(r"^.*repos/o/r/", "", endpoint)
        if path == "git/refs/tags/latest":
            if "latest" not in self.tags:
                raise P.PublishError("no such ref")
            self.tags["latest"] = body["sha"]
            return None
        if path.startswith("releases?"):
            return [dict(r) for r in self.releases.values()]
        if path == "releases":
            rid, self.next_id = self.next_id, self.next_id + 1
            self.releases[rid] = {"id": rid, **body}
            self.assets[rid] = []
            return dict(self.releases[rid])
        rid = int(re.match(r"releases/(\d+)", path).group(1))
        if "/assets" in path:
            if method == "GET":
                return list(self.assets[rid])
            asset = {"name": path.split("name=")[1], "size": upload.stat().st_size,
                     "state": "uploaded"}
            self.assets[rid].append(asset)
            return asset
        if method == "DELETE":
            del self.releases[rid], self.assets[rid]
            return None
        new = {**self.releases[rid], **body}
        if not new["draft"]:
            if any(r["id"] != rid and not r["draft"] and r["tag_name"] == new["tag_name"]
                   for r in self.releases.values()):
                raise P.PublishError("tag_name already_exists")
            self.tags.setdefault(new["tag_name"], new["target_commitish"])
        self.releases[rid] = new
        return dict(new)

    def published(self):
        return [(r["name"], sorted(a["name"] for a in self.assets[r["id"]]))
                for r in self.releases.values()
                if r["tag_name"] == "latest" and not r["draft"]]


NAMES = ["vol1.pdf", "vol2.pdf", "zensical-manual.pdf"]
OLD, NEW = [("old", NAMES)], [("new", NAMES)]


class PublishTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for n in NAMES:
            (self.dir / n).write_bytes(n.encode())
        self.files = [self.dir / n for n in NAMES]
        self.gh = FakeGitHub()
        self.publish("old", "sha-old")
        self.assertEqual(self.gh.published(), OLD)

    def publish(self, name="new", sha="sha-new"):
        with contextlib.redirect_stdout(io.StringIO()):
            P.Publisher("o/r", sha, api=self.gh, sleep=lambda _: None).publish(
                self.files, name, "notes")

    def assert_retry_publishes_new(self):
        self.gh.faults.clear()
        self.publish()
        self.assertEqual(self.gh.published(), NEW)
        self.assertEqual(len(self.gh.releases), 1)  # no leftovers
        self.assertEqual(self.gh.tags, {"latest": "sha-new"})

    def assert_failure_keeps_old(self):
        with self.assertRaises(P.PublishError):
            self.publish()
        self.assertEqual(self.gh.published(), OLD)
        self.assertEqual(self.gh.tags, {"latest": "sha-old"})

    def test_success_replaces_release_and_moves_tag(self):
        self.assert_retry_publishes_new()

    def test_failure_before_creation(self):
        self.gh.fail("POST", r"/releases$")
        self.assert_failure_keeps_old()
        self.assert_retry_publishes_new()

    def test_failure_during_volume_upload(self):
        self.gh.fail("POST", r"name=vol2\.pdf")
        self.assert_failure_keeps_old()
        self.assertEqual(len(self.gh.releases), 1)  # partial draft removed
        self.assert_retry_publishes_new()

    def test_failed_upload_whose_draft_cannot_be_deleted(self):
        self.gh.fail("POST", r"name=vol2\.pdf")
        self.gh.fail("DELETE", r"/releases/")
        self.assert_failure_keeps_old()
        self.assertEqual(len(self.gh.releases), 2)
        self.assert_retry_publishes_new()

    def test_truncated_asset_is_not_published(self):
        real = self.gh.handle

        def truncate(method, endpoint, body, upload):
            result = real(method, endpoint, body, upload)
            if upload and upload.name == "vol2.pdf":
                result["size"] = 1
            return result
        with mock.patch.object(self.gh, "handle", truncate):
            self.assert_failure_keeps_old()

    def test_failure_demoting_old_release(self):
        for applied in (False, True):
            with self.subTest(applied=applied):
                self.gh.faults.clear()
                self.gh.fail("PATCH", "/releases/", applied=applied,
                             when=lambda b: b["draft"])
                self.assert_failure_keeps_old()
        self.assert_retry_publishes_new()

    def test_failure_promoting_new_release(self):
        self.gh.fail("PATCH", "/releases/", when=lambda b: not b["draft"])
        self.assert_failure_keeps_old()
        self.assert_retry_publishes_new()

    def test_lost_response_to_promotion_counts_as_published(self):
        self.gh.fail("PATCH", "/releases/", applied=True, when=lambda b: not b["draft"])
        self.publish()
        self.assertEqual(self.gh.published(), NEW)
        self.assertEqual(len(self.gh.releases), 1)

    def test_interrupted_switch_is_recovered_before_staging(self):
        # Promotion and every restore attempt fail, as if the runner had died.
        self.gh.fail("PATCH", "/releases/", times=99, when=lambda b: not b["draft"])
        with self.assertRaisesRegex(P.PublishError, "re-run to restore"):
            self.publish()
        self.assertEqual(self.gh.published(), [])
        # The next run fails while staging, yet the old release is back.
        self.gh.faults.clear()
        self.gh.fail("POST", r"name=vol1\.pdf")
        self.assert_failure_keeps_old()
        self.assert_retry_publishes_new()

    def test_problems_after_the_switch_are_not_fatal(self):
        self.gh.fail("PATCH", "git/refs")
        self.gh.fail("DELETE", "/releases/")
        self.publish()
        self.assertEqual(self.gh.published(), NEW)
        self.assert_retry_publishes_new()


class ExpectedFilesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.manifest = self.dir / "manifest.json"
        self.manifest.write_text(json.dumps(
            [{"url": ""}, {"url": "section-01/"}, {"url": "section-01/page-01/"},
             {"url": "section-02/"}]))
        for n in NAMES:
            (self.dir / n).write_bytes(b"pdf")

    def test_complete_set(self):
        self.assertEqual([f.name for f in P.expected_files(self.manifest, self.dir)], NAMES)

    def test_missing_empty_or_unexpected_volume(self):
        (self.dir / "vol3.pdf").write_bytes(b"pdf")
        with self.assertRaisesRegex(P.PublishError, "vol3.pdf"):
            P.expected_files(self.manifest, self.dir)
        (self.dir / "vol2.pdf").write_bytes(b"")
        with self.assertRaisesRegex(P.PublishError, "missing or empty PDFs: vol2.pdf"):
            P.expected_files(self.manifest, self.dir)
        (self.dir / "vol2.pdf").unlink()
        with self.assertRaisesRegex(P.PublishError, "missing or empty PDFs: vol2.pdf"):
            P.expected_files(self.manifest, self.dir)


class GhApiTests(unittest.TestCase):
    def test_command_error_becomes_publish_error(self):
        with mock.patch.object(P.subprocess, "run", return_value=mock.Mock(
                returncode=1, stderr="HTTP 502", stdout="")):
            with self.assertRaisesRegex(P.PublishError, "HTTP 502"):
                P.gh_api("GET", "repos/o/r/releases")

    def test_pages_of_a_list_are_joined(self):
        with mock.patch.object(P.subprocess, "run", return_value=mock.Mock(
                returncode=0, stdout='[[{"id": 1}, {"id": 2}], [{"id": 3}]]')) as run:
            self.assertEqual(P.gh_api("GET", "x"), [{"id": 1}, {"id": 2}, {"id": 3}])
        self.assertEqual(run.call_args.args[0][-2:], ["--paginate", "--slurp"])

    def test_recover_option_needs_no_pdfs(self):
        env = {"GITHUB_SHA": "abc", "GITHUB_REPOSITORY": "o/r"}
        with mock.patch.dict(P.os.environ, env), \
                mock.patch.object(P.sys, "argv", ["publish_release.py", "--recover"]), \
                mock.patch.object(P, "expected_files") as files, \
                mock.patch.object(P.Publisher, "recover") as recover:
            P.main()
        recover.assert_called_once_with()
        files.assert_not_called()

    def test_json_body_goes_to_stdin(self):
        with mock.patch.object(P.subprocess, "run", return_value=mock.Mock(
                returncode=0, stdout='{"id": 1}')) as run:
            self.assertEqual(P.gh_api("PATCH", "x", {"draft": False}), {"id": 1})
        self.assertEqual(run.call_args.args[0][-2:], ["--input", "-"])
        self.assertEqual(run.call_args.kwargs["input"], '{"draft": false}')


if __name__ == "__main__":
    unittest.main()
