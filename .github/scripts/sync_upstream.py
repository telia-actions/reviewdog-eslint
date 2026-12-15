import json
import os
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen


UPSTREAM = "reviewdog/action-eslint"


class GitHub:
    def __init__(self, token):
        self.token = token

    def request(self, method, path, data=None, content_type="application/json"):
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": content_type,
        }
        if data is not None and not isinstance(data, bytes):
            data = json.dumps(data).encode()
        upload = path.split("?", 1)[0].endswith("/assets") and method == "POST"
        host = "https://uploads.github.com" if upload else "https://api.github.com"
        request = Request(host + path, data=data, headers=headers, method=method)
        if method != "GET":
            # Space writes to avoid GitHub's secondary limits during backfills.
            time.sleep(1)
        try:
            with urlopen(request, timeout=120) as response:
                body = response.read()
                return json.loads(body) if body else None
        except HTTPError as error:
            details = error.read().decode("utf-8", errors="replace")
            print(
                f"GitHub API {method} {path} failed (HTTP {error.code}): {details}",
                file=sys.stderr,
            )
            raise

    def paginate(self, path):
        page = 1
        while True:
            items = self.request("GET", f"{path}?per_page=100&page={page}")
            yield from items
            if len(items) < 100:
                break
            page += 1

    def download(self, url):
        # Upstream assets are public; do not send the fork's token to asset hosts.
        with urlopen(url, timeout=120) as response:
            return response.read()


def git(*args):
    subprocess.run(["git", *args], check=True)


def check_release_workflow(api, repository):
    workflow = api.request(
        "GET", f"/repos/{repository}/actions/workflows/release.yml"
    )
    if workflow["state"] != "disabled_manually":
        raise RuntimeError(
            "Disable the fork's release workflow before syncing tags: "
            f"https://github.com/{repository}/actions/workflows/release.yml "
            "> ... > Disable workflow. Historical tags contain upstream release "
            "automation that must not run on this fork."
        )


def sync_code(api, repository, branch):
    upstream_branch = api.request("GET", f"/repos/{UPSTREAM}")["default_branch"]
    git("config", "user.name", "github-actions[bot]")
    git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    git(
        "fetch", "--no-tags", f"https://github.com/{UPSTREAM}.git",
        f"+refs/heads/{upstream_branch}:refs/remotes/upstream/{upstream_branch}",
        "+refs/tags/*:refs/upstream-tags/*",
    )
    # A conflict fails before publishing anything; never force-push the branch.
    git("merge", "--no-edit", f"refs/remotes/upstream/{upstream_branch}")
    git("push", "origin", f"HEAD:refs/heads/{branch}")
    # Both pushes use checkout's PAT: historical tags also require Workflows write.
    git("push", "--atomic", "origin", "+refs/upstream-tags/*:refs/tags/*")
    print(f"Synced {UPSTREAM} commits and tags to {repository}", flush=True)


def sync_assets(api, repository, source_release, target_release):
    source_assets = list(api.paginate(
        f"/repos/{UPSTREAM}/releases/{source_release['id']}/assets"
    ))
    target_path = f"/repos/{repository}/releases/{target_release['id']}/assets"
    target_assets = {
        asset["name"]: asset for asset in api.paginate(target_path)
    }
    for source in source_assets:
        target = target_assets.pop(source["name"], None)
        if target is not None:
            if source.get("digest") and target.get("digest"):
                same_content = source["digest"] == target["digest"]
            else:
                same_content = source["updated_at"] <= target["updated_at"]
            if (
                source["size"] == target["size"]
                and source.get("label") == target.get("label")
                and source["content_type"] == target["content_type"]
                and same_content
            ):
                continue
        data = api.download(source["browser_download_url"])
        if target is not None:
            api.request("DELETE", f"/repos/{repository}/releases/assets/{target['id']}")
        query = f"?name={quote(source['name'], safe='')}"
        if source.get("label"):
            query += f"&label={quote(source['label'], safe='')}"
        api.request("POST", target_path + query, data, source["content_type"])
    for target in target_assets.values():
        api.request("DELETE", f"/repos/{repository}/releases/assets/{target['id']}")


def sync_releases(api, repository):
    releases = [
        release for release in api.paginate(f"/repos/{UPSTREAM}/releases")
        if not release["draft"]
    ]
    existing = {
        release["tag_name"]: release
        for release in api.paginate(f"/repos/{repository}/releases")
    }
    try:
        latest_tag = api.request("GET", f"/repos/{UPSTREAM}/releases/latest")["tag_name"]
    except HTTPError as error:
        if error.code != 404:
            raise
        latest_tag = None

    # Publish oldest first, and explicitly preserve upstream's latest release.
    for source in sorted(releases, key=lambda release: release["published_at"]):
        tag = source["tag_name"]
        fields = {
            "tag_name": tag,
            "name": source["name"],
            "body": source["body"] or "",
            "draft": False,
            "prerelease": source["prerelease"],
            "make_latest": "true" if tag == latest_tag else "false",
        }
        target = existing.get(tag)
        if target is None:
            target = api.request("POST", f"/repos/{repository}/releases", fields)
        elif tag == latest_tag or any(
            target.get(key) != value
            for key, value in fields.items() if key != "make_latest"
        ):
            target = api.request(
                "PATCH", f"/repos/{repository}/releases/{target['id']}", fields
            )
        sync_assets(api, repository, source, target)
        print(f"Synced release {tag}", flush=True)


def main():
    api = GitHub(os.environ["GH_TOKEN"])
    repository = os.environ["GITHUB_REPOSITORY"]
    if repository != "telia-actions/reviewdog-eslint":
        raise RuntimeError("This sync is only intended for telia-actions/reviewdog-eslint")
    check_release_workflow(api, repository)
    sync_code(api, repository, os.environ["DEFAULT_BRANCH"])
    sync_releases(api, repository)


if __name__ == "__main__":
    main()
