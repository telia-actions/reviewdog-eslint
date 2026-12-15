# Upstream synchronization

This internal fork follows [reviewdog/action-eslint](https://github.com/reviewdog/action-eslint).
The [sync workflow](workflows/sync-upstream.yml) runs every Monday at 05:23 UTC
and can also be started from **Actions > Sync upstream > Run workflow**.

## Setup

1. Create a fine-grained personal access token with access to
   `telia-actions/reviewdog-eslint` and **Contents: Read and write** and
   **Workflows: Read and write** permissions. Obtain organization approval if required.
2. Save it as the repository Actions secret `UPSTREAM_SYNC_TOKEN`.
   The standard `GITHUB_TOKEN` cannot push upstream workflow-file changes.
3. In **Actions > release > ... > Disable workflow**, manually disable the
   upstream `release.yml` workflow on the fork. Keep it disabled: historical
   tags contain upstream workflows without the fork guards, and PAT tag pushes
   can trigger them. The sync checks this setting before publishing anything.
4. Enable GitHub Actions and scheduled workflows on this fork. Commit the
   automation to the repository's default branch, then run it manually once to
   backfill existing versions and releases.
5. Ensure branch rules allow the personal token's owner to push to the default
   branch, and tag rules allow that same owner to create/update upstream tags.
   Otherwise the workflow fails; it does not bypass repository rules.

## Behavior

- Merges upstream's default branch into this fork's default branch, preserving
  fork-specific commits, including this automation. Merge conflicts fail the run
  and must be resolved manually before retrying.
- Copies **all upstream tags**, including historical versions and moving major
  and minor aliases such as `v1` and `v1.37`. Existing matching tag names are
  overwritten to point at the exact upstream objects. Tags are pushed as one
  atomic batch after updating the branch, without force-pushing the branch.
- Creates or updates every published upstream release, copying its title, notes,
  prerelease status, latest designation, and uploaded assets. Draft upstream
  releases are skipped. GitHub generates source archives from the mirrored tags.
  Missing upstream release notes are sent as an empty string, as required by
  GitHub's release creation API.
- Reconciles assets on matching releases, removing assets absent upstream.
  Extra fork-only tags/releases are not deleted. Original release authors,
  publication timestamps, download counts, and asset URLs cannot be preserved.
- Git updates happen before release copying. If a later API call fails, rerun
  the workflow to finish synchronization. API failures log GitHub's response
  details as well as the HTTP status.
- Branch and tag pushes use checkout's `UPSTREAM_SYNC_TOKEN`. Historical tags
  contain workflow files too, so using `GITHUB_TOKEN` for tag pushes fails with
  "refusing to allow a GitHub App to create or update workflow ... without
  workflows permission", regardless of the PAT's permissions.
- Release API calls use the workflow's `GITHUB_TOKEN` to prevent recursive
  release events. It has **Contents: write** and **Actions: read** (for the
  release-workflow preflight check); the PAT needs no Actions permission.
- Upstream dependency-update, automatic-versioning, and npm-publishing jobs are
  restricted to the upstream repository so they cannot publish independent fork
  versions or require upstream publishing credentials.

Consumers can use, for example, `telia-actions/reviewdog-eslint@v1` or an exact
upstream version tag. Version tags contain the exact upstream code; fork-only
automation lives on the default branch.

GitHub may disable scheduled workflows in inactive public repositories after
60 days. Monitor failed runs and token expiration, and re-enable schedules if
needed. Upstream changes to the same workflow guards may require manual conflict
resolution.

Run the automation tests locally with:

```shell
python3 -m unittest discover -s .github/scripts -p 'test_*.py'
```
