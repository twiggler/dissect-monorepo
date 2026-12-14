#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["PyGithub>=2.1"]
# ///
"""Migrate a PR from a per-project repo to the dissect monorepo.

Usage:
    uv run utils/migrate_pr.py <pr-url> [--target URL] [--monorepo-path PATH] [--dry-run]

The PR is squashed into one commit holding the changes GitHub shows under "Files changed",
with the paths rewritten to the monorepo layout. The commit is made on top of the target's
main branch without touching the working tree of the checkout.

The branch is pushed to the `origin` remote of the checkout, normally your fork of the
monorepo, and the PR is opened on the target (--target, default: the monorepo).

Always run with --dry-run first: it shows the commit and the draft PR body and checks that
the changes apply, without pushing or creating anything.
"""

# ── How it works ──────────────────────────────────────────────────────────────
#
# 1. Read the PR from the GitHub API (load_pr): title, body, author, its non-merge commits,
#    and its merge base, the commit GitHub diffs the PR head against under "Files changed".
#
# 2. Turn the PR into one patch with monorepo paths (squash_pr).
#
#    The merge base and the head are fetched into a throwaway bare repository with
#    --depth 1. Only these two snapshots are needed, not the history in between, and a
#    separate repository keeps the legacy objects out of the user's clone. Being bare,
#    nothing is checked out, so no LFS file is downloaded.
#
#    git diff-tree between the two snapshots is the whole PR as a single patch. It is
#    written with the monorepo paths in place (squash_patch): git prefixes every path in a
#    diff with --src-prefix/--dst-prefix, so one diff covers dissect/ with one prefix and
#    a second diff covers everything else, except the paths in DROP_PATHS, with another:
#
#        dissect/...  ->  projects/<package>/src/dissect/...
#        <other>      ->  projects/<package>/<other>        (tests/, README.md, ...)
#
# 3. Commit the patch on top of the target's main (commit_onto_target). main is fetched
#    into the user's clone and read into a temporary index file, and the patch is applied
#    to that index with git apply --3way. Where main changed a file since the PR's merge
#    base, the change is merged the way GitHub merges; the merge base's version of the
#    file is in the monorepo's history, which was imported from the legacy repos. write-tree
#    and commit-tree turn the index into a commit. The working tree, the real index and
#    the current branch of the clone are never touched.
#
# 4. Copy the LFS files the PR adds or changes, and only those, from the legacy repo into
#    the clone's LFS store (fetch_lfs_objects).
#
# 5. Push the commit to origin as migrate/<package>/pr-<N>, LFS objects first
#    (push_branch). Open a draft PR on the target (open_draft_pr), then comment on the
#    original PR and close it (close_original), so that the legacy PRs that are still open
#    are the ones left to migrate.
#
# References such as #123 in the title, description and commit messages would point at an
# unrelated issue in the monorepo, so they get the legacy repo's name in front
# (qualify_refs), as migrate/migrate.sh does for the imported history.
#
# Why squash: replaying the PR's commits one by one breaks for PRs that merged the legacy
# default branch into their branch, about a third of them. The merged commits would be
# replayed too, and conflict resolutions in merge commits would be lost. The legacy repos
# squash-merge, so the individual commits would not have survived anyway; the commit
# message lists them.

import argparse
import base64
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from github import Auth, Github, GithubException
from github.Commit import Commit as GithubCommit

GITHUB_API = "https://api.github.com"

MONOREPO_URL = "https://github.com/fox-it/dissect"
# Owner of the legacy per-project repositories. A migration shows up on the original PR: the
# new PR's body and commit message link it, the body mentions people, and the script
# comments on it and closes it. So a real run from a legacy PR is only allowed when it targets the real
# monorepo; test runs against a copy use --dry-run, or a PR in a sandbox copy of a legacy repo.
LEGACY_OWNER = "fox-it"
# The repository migrated PRs are opened on. Switch to MONOREPO_URL at go-live; until then
# that is still the legacy meta-package repo.
DEFAULT_TARGET = "https://github.com/twiggler/dissect-monorepo-test"
# The monorepo's only branch (see migrate/overwrite_remote.sh).
MONOREPO_BRANCH = "main"

# Paths of the old per-project repos that migrate/migrate.sh does not carry over, or that the
# monorepo replaced. Changes to them are dropped and noted in the PR body.
#
# tox.ini                — superseded by the `just` recipes.
# .github                — CI lives in the monorepo root.
# .gitignore             — consolidated into the monorepo root .gitignore.
# .git-blame-ignore-revs — merged into the monorepo root file, with rewritten commit ids.
# tests/_docs/Makefile   — the monorepo calls sphinx-build directly.
# pyproject.toml         — kept, but heavily edited during migration (build backend, dependency
#                          groups, tool config); old per-project changes would conflict or be wrong.
DROP_PATHS = ("tox.ini", ".github", ".gitignore", ".git-blame-ignore-revs", "tests/_docs/Makefile", "pyproject.toml")

# migrate/migrate.sh moves the package into src/ (--path-rename dissect/:src/dissect/); the
# rest of the repository stays at the project root. squash_patch applies the same layout.
PACKAGE_DIR = "dissect"
SRC_DIR = "src"

# git lfs ls-files --json, see changed_lfs_objects, was added in this version.
MIN_GIT_LFS = (3, 2, 0)

# A reference to an issue or PR in the same repo, or code, in which GitHub doesn't link them.
REF_OR_CODE_RE = re.compile(r"```.*?```|`[^`\n]+`|(?<![\w/&])#(\d+)\b", re.DOTALL)
CO_AUTHOR_RE = re.compile(r"^co-authored-by:\s*(.+?)\s*<([^>]+)>\s*$", re.IGNORECASE | re.MULTILINE)


# ── Data ──────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Repo:
    owner: str
    name: str

    def __str__(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def url(self) -> str:
        return f"https://github.com/{self.owner}/{self.name}.git"

    def same_as(self, other: "Repo") -> bool:
        """Compare case-insensitively, as GitHub does."""
        return str(self).lower() == str(other).lower()


@dataclass(frozen=True)
class PullRequest:
    url: str
    repo: Repo
    number: int
    title: str
    body: str
    author: str  # GitHub login
    base_ref: str
    head_sha: str
    merge_base: str
    commits: list[GithubCommit]  # the PR's own commits, oldest first; merges of the base branch are left out
    stacked: bool  # based on another PR's branch instead of the default branch
    archived: bool  # the legacy repository is archived
    is_open: bool


@dataclass(frozen=True)
class Squash:
    patch: str  # the whole PR as one patch, with monorepo paths
    changed: dict[str, str]  # {legacy path: status letter (A, M, D, ...)}
    lfs_objects: dict[str, str]  # {legacy path: LFS object id} for LFS files the PR adds or changes

    @property
    def dropped(self) -> list[str]:
        return sorted(path for path in self.changed if classify_path(path) == "drop")

    @property
    def warnings(self) -> list[str]:
        return sorted(path for path in self.changed if classify_path(path) == "warn")


# ── Auth ──────────────────────────────────────────────────────────────────────


def resolve_token() -> str:
    if shutil.which("gh"):
        status = subprocess.run(["gh", "auth", "status"], capture_output=True)
        if status.returncode == 0:
            result = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, check=True)
            token = result.stdout.strip()
            if token:
                return token

    token = os.environ.get("GITHUB_TOKEN", "")
    if token:
        return token

    sys.exit(
        "error: no GitHub token found.\n"
        "  Option 1: run `gh auth login` (gh CLI)\n"
        "  Option 2: set the GITHUB_TOKEN environment variable to a classic token with `repo` scope\n"
        "            (fine-grained tokens cannot open PRs on repositories owned by someone else)"
    )


def git_auth_env(token: str) -> dict[str, str]:
    """Return environment variables that make git and git-lfs authenticate to GitHub with the token.

    The token travels in an HTTP header set through GIT_CONFIG_* variables instead of in a
    URL, so it never appears in command lines, error messages or remote configuration.
    """
    credentials = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {credentials}",
    }


# ── GitHub API ────────────────────────────────────────────────────────────────


def github_error(exc: GithubException) -> str:
    """Return GitHub's error message and details for a failed API call."""
    data = exc.data if isinstance(exc.data, dict) else {}
    detail = " ".join(filter(None, [data.get("message"), str(data.get("errors") or "")]))
    return f"error: GitHub API returned {exc.status}: {detail or exc}"


# ── Path classification ───────────────────────────────────────────────────────


def classify_path(path: str) -> str:
    """Return 'rewrite', 'drop', or 'warn' for a file path from the old repo."""
    if any(path == dropped or path.startswith(f"{dropped}/") for dropped in DROP_PATHS):
        return "drop"
    if path.startswith(("dissect/", "tests/")):
        return "rewrite"
    return "warn"


# ── Git helpers ───────────────────────────────────────────────────────────────


def git(
    args: list[str],
    *,
    cwd: str | Path,
    env: dict | None = None,
    input: str | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess:
    """Run git; if check is set and git fails, exit with the command and git's error output.

    Input and output are passed as bytes and converted with surrogateescape rather than in
    text mode, which would turn CRLF into LF: patches survive the round trip from one git
    command to the next unchanged, including CRLF lines and bytes that are not UTF-8.
    """
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**os.environ, **(env or {})},
        input=None if input is None else input.encode("utf-8", "surrogateescape"),
        capture_output=True,
    )
    stdout = proc.stdout.decode("utf-8", "surrogateescape")
    stderr = proc.stderr.decode("utf-8", "surrogateescape")
    if check and proc.returncode != 0:
        sys.exit(f"error: `git {shlex.join(args)}` failed:\n{stderr.rstrip()}")
    return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)


def get_remote_url(cwd: str | Path) -> str:
    return git(["remote", "get-url", "origin"], cwd=cwd).stdout.strip()


def parse_remote_url(url: str) -> Repo:
    m = re.match(r"git@github\.com:([^/]+)/(.+?)(?:\.git)?$", url)
    if m:
        return Repo(m.group(1), m.group(2))
    m = re.match(r"https://(?:[^@]+@)?github\.com/([^/]+)/(.+?)(?:\.git)?/?$", url)
    if m:
        return Repo(m.group(1), m.group(2))
    sys.exit(f"error: cannot parse GitHub repository URL: {url!r}")


# ── Step 1: read the PR ───────────────────────────────────────────────────────


def qualify_refs(text: str, repo: Repo) -> str:
    """Turn #123 into owner/repo#123, so that it still points at the legacy repository."""
    return REF_OR_CODE_RE.sub(lambda m: f"{repo}#{m[1]}" if m[1] else m[0], text)


def load_pr(gh: Github, url: str) -> PullRequest:
    repo, number = parse_pr_url(url)
    print(f"Fetching PR data for {url} ...", file=sys.stderr)
    gh_repo = gh.get_repo(str(repo))
    gh_pr = gh_repo.get_pull(number)
    if gh_pr.merged:
        sys.exit(f"error: {url} is already merged, so its changes are part of the monorepo.")

    base_ref = gh_pr.base.ref
    stacked = base_ref != gh_repo.default_branch
    if stacked:
        print(
            f"warning: the PR is based on {base_ref}, not {gh_repo.default_branch}. Its changes only "
            f"apply once those on {base_ref} are in the monorepo.",
            file=sys.stderr,
        )

    print("Fetching commit list ...", file=sys.stderr)
    # Merges of the base branch into the PR branch bring in no changes of the PR's own.
    commits = [c for c in gh_pr.get_commits() if len(c.parents) == 1]
    if not commits:
        sys.exit(f"error: {url} consists of merge commits only; there is nothing to migrate.")

    return PullRequest(
        url=url,
        repo=repo,
        number=number,
        title=qualify_refs(gh_pr.title, repo),
        body=qualify_refs(gh_pr.body or "", repo),
        author=gh_pr.user.login,
        base_ref=base_ref,
        head_sha=gh_pr.head.sha,
        merge_base=gh_repo.compare(base_ref, gh_pr.head.sha).merge_base_commit.sha,
        commits=commits,
        stacked=stacked,
        archived=gh_repo.archived,
        is_open=gh_pr.state == "open",
    )


# ── Step 2: turn the PR into one patch with monorepo paths ────────────────────


def fetch_source(tmp_dir: str, pr: PullRequest, auth: dict[str, str]) -> None:
    """Fetch just the merge base and the head of the PR into a bare throwaway repository."""
    git(["init", "--bare", tmp_dir], cwd=tmp_dir)
    git(["remote", "add", "source", pr.repo.url], cwd=tmp_dir)
    git(["fetch", "--depth", "1", "source", pr.merge_base, pr.head_sha], cwd=tmp_dir, env=auth)


def squash_patch(pr: PullRequest, package_name: str, cwd: str) -> str:
    """Return the diff between the PR's merge base and its head as a patch with monorepo paths.

    Each path gets the prefix of its place in the monorepo: dissect/ moves under
    projects/<package>/src/, everything else under projects/<package>/. --no-renames
    because git writes "rename from/to" lines without the prefix; a renamed file becomes a
    deletion and an addition instead, which applies the same.
    """
    project = f"projects/{package_name}"

    def diff(prefix: str, *pathspec: str) -> str:
        return git(
            [
                "diff-tree",
                "-p",
                "--binary",
                "--full-index",  # git apply --3way needs unambiguous blob ids
                "--no-renames",
                f"--src-prefix=a/{prefix}/",
                f"--dst-prefix=b/{prefix}/",
                pr.merge_base,
                pr.head_sha,
                "--",
                *pathspec,
            ],
            cwd=cwd,
        ).stdout

    rest = [f":(exclude){path}" for path in (PACKAGE_DIR, *DROP_PATHS)]
    return diff(f"{project}/{SRC_DIR}", PACKAGE_DIR) + diff(project, *rest)


def changed_files(base: str, head: str, cwd: str) -> dict[str, str]:
    """Return {path: status letter (A, M, D, ...)} for the files that differ between two commits."""
    fields = git(["diff-tree", "-r", "-z", "--no-renames", "--name-status", base, head], cwd=cwd).stdout.split("\0")
    return dict(zip(fields[1::2], fields[0::2], strict=False))


def changed_lfs_objects(head: str, changed: dict[str, str], cwd: str) -> dict[str, str]:
    """Return {path: LFS object id} for the LFS files the PR adds or modifies."""
    listing = json.loads(git(["lfs", "ls-files", "--json", head], cwd=cwd).stdout)
    return {f["name"]: f["oid"] for f in listing["files"] or [] if changed.get(f["name"], "D") != "D"}


def squash_pr(pr: PullRequest, package_name: str, tmp_dir: str, auth: dict[str, str]) -> Squash:
    print("Fetching the PR's merge base and head ...", file=sys.stderr)
    fetch_source(tmp_dir, pr, auth)
    changed = changed_files(pr.merge_base, pr.head_sha, tmp_dir)
    patch = squash_patch(pr, package_name, tmp_dir)
    squash = Squash(patch, changed, changed_lfs_objects(pr.head_sha, changed, tmp_dir))
    if not patch:
        sys.exit(f"error: nothing to migrate; the PR only changes {', '.join(squash.dropped)}.")
    if squash.warnings:
        print(f"warning: unrecognised root-level files will be placed under projects/{package_name}/:", file=sys.stderr)
        for path in squash.warnings:
            print(f"  {path}", file=sys.stderr)
    return squash


# ── Step 3: commit the patch on top of the target's main ──────────────────────


def author_login(commit: GithubCommit) -> str | None:
    """Return the GitHub login of the commit's author, or None if the commit is not linked to an account.

    GitHub links commits by email address. Without a match it sends null, but for a commit
    without an email address it sends an empty object, and reading its login makes PyGithub
    try to fetch it, which fails.
    """
    try:
        return commit.author.login if commit.author else None
    except GithubException:
        return None


def squash_commit_metadata(pr: PullRequest) -> tuple[str, dict[str, str]]:
    """Return the message and the author environment variables for the squashed commit.

    The author is the PR author, with the name and email from their own commits. Everyone
    else with commits in the PR, or credited in a Co-authored-by trailer, becomes a
    co-author. The body lists the original commit messages, as GitHub's squash merge does.
    """
    author = next((c for c in pr.commits if author_login(c) == pr.author), pr.commits[0]).commit.author

    co_authors: dict[str, str] = {}
    entries = []
    for c in pr.commits:
        commit_author = c.commit.author
        if commit_author.email:  # a trailer needs an email address
            co_authors.setdefault(commit_author.email.lower(), f"{commit_author.name} <{commit_author.email}>")
        text = qualify_refs(c.commit.message, pr.repo)
        for name, email in CO_AUTHOR_RE.findall(text):
            co_authors.setdefault(email.lower(), f"{name} <{email}>")
        subject, _, body = CO_AUTHOR_RE.sub("", text).strip().partition("\n")
        entries.append(f"* {subject}" + (f"\n\n{body.strip()}" if body.strip() else ""))
    co_authors.pop(author.email.lower(), None)

    separator = "\n\n" if any("\n" in entry for entry in entries) else "\n"
    trailers = [f"Co-authored-by: {co_author}" for co_author in co_authors.values()]
    trailers.append(f"Migrated-from: {pr.url}")
    message = f"{pr.title}\n\n{separator.join(entries)}\n\n" + "\n".join(trailers) + "\n"
    author_env = {
        "GIT_AUTHOR_NAME": author.name,
        "GIT_AUTHOR_EMAIL": author.email,
        "GIT_AUTHOR_DATE": pr.commits[-1].commit.author.date.isoformat(),
    }
    return message, author_env


def commit_onto_target(
    squash: Squash,
    pr: PullRequest,
    package_name: str,
    target: Repo,
    monorepo_path: Path,
    tmp_dir: str,
    auth: dict[str, str],
) -> str:
    """Apply the patch to the target's main in a temporary index, commit it and return the commit.

    The commit is not on any branch yet. If the patch does not apply, save it and exit.
    """
    print(f"Fetching {MONOREPO_BRANCH} from {target} ...", file=sys.stderr)
    git(["fetch", target.url, MONOREPO_BRANCH], cwd=monorepo_path, env=auth)
    parent = git(["rev-parse", "FETCH_HEAD"], cwd=monorepo_path).stdout.strip()

    index = {"GIT_INDEX_FILE": str(Path(tmp_dir) / "index")}
    git(["read-tree", parent], cwd=monorepo_path, env=index)
    applied = git(
        ["apply", "--cached", "--3way", "--whitespace=nowarn"],
        cwd=monorepo_path,
        env=index,
        input=squash.patch,
        check=False,
    )
    if applied.returncode != 0:
        patch_file = Path(tempfile.gettempdir()) / f"migrate_pr_{package_name}_pr-{pr.number}.patch"
        patch_file.write_bytes(squash.patch.encode("utf-8", "surrogateescape"))
        if pr.stacked:
            hint = f"The PR is based on {pr.base_ref}; migrate it once the changes on {pr.base_ref} are merged."
        else:
            hint = (
                "The PR conflicts with main. Merge main into the original PR, resolve the conflicts and\n"
                "retry, or apply the patch below yourself with `git apply --3way` and resolve them there."
            )
        sys.exit(
            f"error: the PR's changes do not apply to {target}@{MONOREPO_BRANCH}:\n"
            f"{applied.stderr.rstrip()}\n\n{hint}\nThe patch is saved as {patch_file}."
        )

    tree = git(["write-tree"], cwd=monorepo_path, env=index).stdout.strip()
    message, author_env = squash_commit_metadata(pr)
    return git(
        ["commit-tree", tree, "-p", parent, "-F", "-"], cwd=monorepo_path, env=author_env, input=message
    ).stdout.strip()


# ── Steps 4 and 5: copy LFS files, push, open the PR ──────────────────────────


def fetch_lfs_objects(squash: Squash, pr: PullRequest, monorepo_path: Path, tmp_dir: str, auth: dict[str, str]) -> None:
    """Download the LFS files the PR adds or changes straight into the clone's LFS store."""
    if not squash.lfs_objects:
        return
    print(f"Fetching {len(squash.lfs_objects)} LFS file(s) from {pr.repo} ...", file=sys.stderr)
    git_dir = git(["rev-parse", "--git-common-dir"], cwd=monorepo_path).stdout.strip()
    lfs_storage = (monorepo_path / git_dir / "lfs").resolve()
    git(
        [
            *("-c", f"lfs.storage={lfs_storage}", "lfs", "fetch"),
            *(f"--include={','.join(squash.lfs_objects)}", "source", pr.head_sha),
        ],
        cwd=tmp_dir,
        env=auth,
    )


def push_branch(branch_name: str, commit: str, squash: Squash, monorepo_path: Path, auth: dict[str, str]) -> None:
    git(["branch", branch_name, commit], cwd=monorepo_path)
    if squash.lfs_objects:
        git(["lfs", "push", "--object-id", "origin", *squash.lfs_objects.values()], cwd=monorepo_path, env=auth)
    # --no-verify skips the git-lfs pre-push hook. The PR's LFS files were pushed above,
    # and the hook would also look for those of commits on main that origin lacks (a fork
    # that lags behind), which this clone does not necessarily have.
    git(["push", "--no-verify", "--set-upstream", "origin", branch_name], cwd=monorepo_path, env=auth)


def build_pr_body(pr: PullRequest, squash: Squash, package_name: str, migrated_by: str) -> str:
    if migrated_by == pr.author:
        origin_note = f"> Migrated from {pr.url} by its author, @{pr.author}.\n"
    else:
        origin_note = f"> Migrated from {pr.url} by @{migrated_by}.\n> Original author: @{pr.author}\n"

    notes = [f"- Project: `{package_name}`", f"- Original base branch: `{pr.base_ref}`"]
    if len(pr.commits) > 1:
        notes.append(f"- The {len(pr.commits)} original commits were squashed into one, which lists their messages.")
    if squash.dropped:
        files = ", ".join(f"`{f}`" for f in squash.dropped)
        notes.append(f"- Changes to these files were not migrated; the monorepo dropped or replaced them: {files}")
    if squash.warnings:
        files = ", ".join(f"`{f}`" for f in squash.warnings)
        notes.append(
            f"- The following root-level files were placed under `projects/{package_name}/` and require "
            f"maintainer review: {files}"
        )

    body = pr.body.strip() or "_No description provided._"
    notes_text = "\n".join(notes)
    return f"> [!NOTE]\n{origin_note}\n---\n\n{body}\n\n---\n\n**Migration notes**\n\n{notes_text}\n"


def open_draft_pr(gh: Github, pr: PullRequest, body: str, target: Repo, origin: Repo, branch_name: str) -> str:
    """Open the draft PR on the target and return its URL."""
    print(f"Opening draft PR on {target} ...", file=sys.stderr)
    options = {}
    # "Allow edits by maintainers" only applies to PRs from a fork, and only to forks owned by a user.
    if not origin.same_as(target) and gh.get_user(origin.owner).type == "User":
        options["maintainer_can_modify"] = True
    new_pr = gh.get_repo(str(target), lazy=True).create_pull(
        base=MONOREPO_BRANCH,
        head=f"{origin.owner}:{branch_name}",  # GitHub also accepts owner:branch when origin is the target
        title=f"[migrated] {pr.title}",
        body=body,
        draft=True,
        **options,
    )
    return new_pr.html_url


def close_original(gh: Github, pr: PullRequest, new_pr_url: str) -> None:
    """Point the original PR to the new one and close it.

    Not everyone may close it: that takes the PR's author or write access to the legacy repo.
    The migration itself is done by now, so a failure is only a warning.
    """
    action = "comment on"
    try:
        original = gh.get_repo(str(pr.repo), lazy=True).get_pull(pr.number)
        original.create_issue_comment(
            f"This PR has been migrated to the dissect monorepo and continues there: {new_pr_url}"
        )
        if pr.is_open:
            action = "close"
            original.edit(state="closed")
    except GithubException as exc:
        reason = github_error(exc).removeprefix("error: ")
        print(
            f"warning: could not {action} {pr.url}: {reason}\n"
            f"Please close it yourself, or ask a maintainer to, so that it is not migrated twice.",
            file=sys.stderr,
        )
    else:
        print("Original PR: comment posted" + (", closed." if pr.is_open else "."), file=sys.stderr)


def print_dry_run(squash: Squash, commit: str, body: str, target: Repo, monorepo_path: Path) -> None:
    print("\n=== FILES ===\n")
    for path in sorted(squash.changed):
        print(f"  [{classify_path(path):7}] {path}")
    if squash.lfs_objects:
        print("\n=== LFS FILES ===\n")
        for path in squash.lfs_objects:
            print(f"  {path}")
    print("\n=== COMMIT ===\n")
    print(git(["show", "--stat", "--no-color", "--format=fuller", commit], cwd=monorepo_path).stdout)
    print("=== DRAFT PR BODY ===\n")
    print(body)
    print(f"Dry run: the changes apply to {target}@{MONOREPO_BRANCH}. Nothing was pushed.")


# ── Input parsing ─────────────────────────────────────────────────────────────


def parse_pr_url(url: str) -> tuple[Repo, int]:
    m = re.match(r"https://github\.com/([^/]+)/([^/]+)/pull/(\d+)", url)
    if not m:
        sys.exit(f"error: not a valid GitHub PR URL: {url!r}")
    return Repo(m.group(1), m.group(2)), int(m.group(3))


def normalize_package_name(repo: str) -> str:
    """dissect-util → dissect.util; dissect.util → dissect.util"""
    return repo.replace("-", ".")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Migrate a GitHub PR from a per-project repo to the dissect monorepo. "
            "Run from a clone of your fork of the monorepo; the branch is pushed to its origin. "
            "Always run with --dry-run first."
        )
    )
    parser.add_argument("pr_url", metavar="PR_URL", help="Full GitHub URL of the PR to migrate")
    parser.add_argument(
        "--target",
        default=DEFAULT_TARGET,
        help=f"GitHub URL of the repository to open the PR on (default: {DEFAULT_TARGET})",
    )
    parser.add_argument(
        "--monorepo-path",
        default=".",
        help="Path to a clone of the monorepo or of your fork of it (default: current directory)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the commit and draft PR body and check that the changes apply; push and create nothing",
    )
    return parser.parse_args()


# ── Main ──────────────────────────────────────────────────────────────────────


def main() -> None:
    args = parse_args()
    try:
        migrate(args)
    except GithubException as exc:
        sys.exit(github_error(exc))


def check_git_lfs() -> None:
    """Exit unless git-lfs is installed and recent enough."""
    required = ".".join(map(str, MIN_GIT_LFS))
    proc = subprocess.run(["git", "lfs", "version"], capture_output=True, text=True)
    if proc.returncode != 0:
        sys.exit(f"error: git-lfs {required} or newer is required but not installed. See https://git-lfs.com.")
    # For example: git-lfs/3.7.1 (GitHub; linux amd64; go 1.26.5)
    version = re.match(r"git-lfs/(\d+)\.(\d+)\.(\d+)", proc.stdout)
    if version and tuple(map(int, version.groups())) < MIN_GIT_LFS:
        sys.exit(
            f"error: git-lfs {required} or newer is required, but {version[0]} is installed. To upgrade, see\n"
            f"https://github.com/git-lfs/git-lfs/blob/main/INSTALLING.md."
        )


def migrate(args: argparse.Namespace) -> None:
    check_git_lfs()
    monorepo_path = Path(args.monorepo_path).resolve()
    source, pr_number = parse_pr_url(args.pr_url)
    package_name = normalize_package_name(source.name)
    origin = parse_remote_url(get_remote_url(monorepo_path))
    target = parse_remote_url(args.target)
    if source.owner.lower() == LEGACY_OWNER and not target.same_as(parse_remote_url(MONOREPO_URL)) and not args.dry_run:
        sys.exit(
            f"error: {target} is not the monorepo, but a real run would comment on {args.pr_url}\n"
            f"and close it, link it from the new PR, and mention people. Use --dry-run, or test with a PR\n"
            f"from a copy of {source.name} outside {LEGACY_OWNER}."
        )

    branch_name = f"migrate/{package_name}/pr-{pr_number}"
    if git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch_name}"], cwd=monorepo_path, check=False).stdout:
        sys.exit(
            f"error: branch {branch_name} already exists, probably from an earlier run.\n"
            f"Delete it (git branch -D {branch_name}) to migrate the PR again."
        )

    token = resolve_token()
    auth = git_auth_env(token)
    gh = Github(auth=Auth.Token(token), per_page=100)
    pr = load_pr(gh, args.pr_url)

    # Closed PRs and archived repositories can still be migrated: everything the script
    # reads stays available. Archived repositories are read-only, so the original PR stays as it is.
    if pr.archived:
        print(f"Note: {pr.repo} is archived; the original PR will not be commented on or closed.", file=sys.stderr)
    print(f"Pushing to {origin}, opening PR on {target}", file=sys.stderr)

    with tempfile.TemporaryDirectory(prefix="migrate_pr_") as tmp_dir:
        squash = squash_pr(pr, package_name, tmp_dir, auth)
        commit = commit_onto_target(squash, pr, package_name, target, monorepo_path, tmp_dir, auth)
        body = build_pr_body(pr, squash, package_name, gh.get_user().login)
        if args.dry_run:
            print_dry_run(squash, commit, body, target, monorepo_path)
            if pr.is_open and not pr.archived:
                print(f"A real run also comments on {pr.url} and closes it.")
            return
        fetch_lfs_objects(squash, pr, monorepo_path, tmp_dir, auth)

    print(f"Pushing {branch_name} to {origin} ...", file=sys.stderr)
    push_branch(branch_name, commit, squash, monorepo_path, auth)
    new_pr_url = open_draft_pr(gh, pr, body, target, origin, branch_name)
    print(f"Draft PR created: {new_pr_url}", file=sys.stderr)

    if not pr.archived:
        close_original(gh, pr, new_pr_url)

    print(f"\nDone! Review the draft and un-draft when ready: {new_pr_url}")


if __name__ == "__main__":
    main()
