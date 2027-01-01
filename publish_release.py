#!/usr/bin/env python3
"""Refresh the "latest" GitHub Release without losing the previous download.

  1. stage    create a draft and upload every expected PDF to it
  2. verify   the draft holds exactly the expected files, with the right sizes
  3. switch   demote the old release to a draft, publish the staged one as `latest`
  4. clean up move the `latest` tag to this commit, delete the old release

A failure in 1-2 never touches the published release. A failure in 3 puts it
back; if the runner dies there, the next run restores it before building (the
workflow calls this script with --recover first) and again before staging. The
old release is deleted only once its replacement is live.

GitHub cannot swap two releases atomically, so the download is unavailable for
the moment between the two requests in step 3.

Run by .github/workflows/docs-pdf.yml. Needs `gh`, GH_TOKEN, GITHUB_REPOSITORY
and GITHUB_SHA.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent
TAG = "latest"
STAGING = "latest-staging"    # draft being filled (drafts create no git tag)
PREVIOUS = "latest-previous"  # draft holding the old release during the switch


class PublishError(RuntimeError):
    pass


def gh_api(method: str, endpoint: str, body: dict | None = None,
           upload: Path | None = None):
    cmd = ["gh", "api", "--method", method, endpoint]
    stdin = None
    if upload is not None:
        cmd += ["-H", "Content-Type: application/pdf", "--input", str(upload)]
    elif body is not None:
        cmd += ["--input", "-"]
        stdin = json.dumps(body)
    elif method == "GET":
        cmd += ["--paginate", "--slurp"]  # one array of pages, flattened below
    done = subprocess.run(cmd, input=stdin, capture_output=True, text=True)
    if done.returncode:
        raise PublishError(f"{method} {endpoint} failed: {done.stderr.strip()}")
    result = json.loads(done.stdout) if done.stdout.strip() else None
    if method == "GET":  # every GET here reads a list
        return [item for page in result or [] for item in page]
    return result


def expected_files(manifest: Path, pdf_dir: Path) -> list[Path]:
    """The manual plus one volume per section, all present and nothing extra."""
    names = {"zensical-manual.pdf"}
    for item in json.loads(manifest.read_text()):
        if m := re.fullmatch(r"section-(\d+)/", item["url"]):
            names.add(f"vol{int(m.group(1))}.pdf")
    bad = sorted(n for n in names
                 if not (pdf_dir / n).is_file() or not (pdf_dir / n).stat().st_size)
    if bad:
        raise PublishError(f"missing or empty PDFs: {', '.join(bad)}")
    extra = sorted({p.name for p in pdf_dir.glob("vol*.pdf")} - names)
    if extra:
        raise PublishError(f"PDFs with no matching section: {', '.join(extra)}")
    return [pdf_dir / n for n in sorted(names)]


class Publisher:
    def __init__(self, repo: str, sha: str, api=gh_api, sleep=time.sleep) -> None:
        self.base = f"repos/{repo}"
        self.uploads = f"https://uploads.github.com/repos/{repo}"
        self.sha = sha
        self.api = api
        self.sleep = sleep

    def _releases(self) -> list[dict]:
        return self.api("GET", f"{self.base}/releases?per_page=100")

    def _edit(self, release_id: int, **fields) -> None:
        self.api("PATCH", f"{self.base}/releases/{release_id}", fields)

    def _delete(self, release_id: int) -> None:
        self.api("DELETE", f"{self.base}/releases/{release_id}")

    def _try_delete(self, release_id: int) -> None:
        try:
            self._delete(release_id)
        except PublishError as e:  # leftovers are drafts; the next run removes them
            print(f"::warning::could not delete draft release {release_id}: {e}")

    def _restore(self, release_id: int) -> None:
        for attempt in range(3):
            try:
                self._edit(release_id, tag_name=TAG, draft=False, make_latest="true")
                return
            except PublishError:
                if attempt == 2:
                    raise
                self.sleep(2 * (attempt + 1))

    def recover(self) -> dict | None:
        """Undo an interrupted run; return the currently published release."""
        releases = self._releases()
        live = next((r for r in releases if r["tag_name"] == TAG and not r["draft"]), None)
        previous = [r for r in releases if r["tag_name"] == PREVIOUS and r["draft"]]
        if live is None and previous:
            live = previous.pop(0)
            print("restoring the release left behind by an interrupted run")
            self._restore(live["id"])
        for r in previous + [r for r in releases if r["tag_name"] == STAGING and r["draft"]]:
            self._try_delete(r["id"])
        return live

    def stage(self, files: list[Path], title: str, notes: str) -> int:
        draft = self.api("POST", f"{self.base}/releases", {
            "tag_name": STAGING, "target_commitish": self.sha,
            "name": title, "body": notes, "draft": True})
        try:
            for f in files:
                self.api("POST", f"{self.uploads}/releases/{draft['id']}/assets"
                                 f"?name={quote(f.name)}", upload=f)
            assets = self.api("GET", f"{self.base}/releases/{draft['id']}/assets?per_page=100")
            got = {a["name"]: a["size"] for a in assets if a["state"] == "uploaded"}
            want = {f.name: f.stat().st_size for f in files}
            if got != want or len(assets) != len(files):
                wrong = sorted(n for n in got.keys() | want.keys() if got.get(n) != want.get(n))
                raise PublishError(f"staged assets do not match the build: {', '.join(wrong)}")
        except PublishError:
            self._try_delete(draft["id"])
            raise
        return draft["id"]

    def _is_live(self, release_id: int) -> bool:
        try:
            return any(r["id"] == release_id and r["tag_name"] == TAG and not r["draft"]
                       for r in self._releases())
        except PublishError:
            return False

    def switch(self, staged_id: int, old: dict | None) -> None:
        try:
            if old:
                self._edit(old["id"], tag_name=PREVIOUS, draft=True)
            self._edit(staged_id, tag_name=TAG, target_commitish=self.sha,
                       draft=False, make_latest="true")
        except PublishError as e:
            # The request may have been applied even though its response was lost.
            if self._is_live(staged_id):
                return
            if old:
                try:
                    self._restore(old["id"])
                except PublishError as again:
                    raise PublishError(
                        f"{e}; restoring the previous release also failed ({again}). "
                        f"It is kept as draft {old['id']}; re-run to restore it.") from e
            raise

    def publish(self, files: list[Path], title: str, notes: str) -> None:
        old = self.recover()
        staged_id = self.stage(files, title, notes)
        self.switch(staged_id, old)
        # The complete set is live from here on, so nothing below is fatal.
        try:  # an existing tag stays on its old commit when a release reuses it
            self.api("PATCH", f"{self.base}/git/refs/tags/{TAG}",
                     {"sha": self.sha, "force": True})
        except PublishError as e:
            print(f"::warning::PDFs published, but the {TAG} tag was not moved: {e}")
        if old:
            self._try_delete(old["id"])


def main() -> None:
    sha = os.environ["GITHUB_SHA"]
    if sys.argv[1:] == ["--recover"]:
        try:
            Publisher(os.environ["GITHUB_REPOSITORY"], sha).recover()
        except PublishError as e:
            sys.exit(f"::error::{e}")
        return
    stamp = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime())
    try:
        files = expected_files(ROOT / "docs" / "manifest.json", ROOT / "pdfs")
        Publisher(os.environ["GITHUB_REPOSITORY"], sha).publish(
            files, "Latest docs PDFs",
            f"Auto-generated from {sha} on {stamp}. zensical-manual.pdf is the whole "
            "site as one document; vol1..volN are one standalone document per section.")
    except PublishError as e:
        sys.exit(f"::error::{e}")
    print(f"published {len(files)} PDFs to the {TAG} release")


if __name__ == "__main__":
    main()
