from __future__ import annotations

import dataclasses
import logging
import os
import re
import shutil
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import ClassVar

import requests
from django.conf import settings

@dataclass
class SnapshotData:
    """
    Typed return value for every RepoCollector.get_metadata() implementation.
    All fields match RepositorySnapshot model field names so the result can be
    passed directly to RepositorySnapshot.objects.create(**snap.to_model_kwargs()).
    """
    # Commit statistics
    commit_count:          int | None      = None
    last_commit_hash:      str             = ''
    last_commit_timestamp: datetime | None = None

    # Pull-request / merge-request statistics
    open_pr_count:      int             = 0
    merged_pr_count:    int             = 0
    last_pr_submitted_at: datetime | None = None
    last_pr_closed_at:    datetime | None = None

    # Issue statistics
    open_issue_count:      int             = 0
    closed_issue_count:    int             = 0
    last_issue_submitted_at: datetime | None = None
    last_issue_closed_at:    datetime | None = None

    # Branch statistics
    branch_count:        int | None  = None
    branch_default_name: str         = ''
    branch_names:        list[str]   = field(default_factory=list)

    # Popularity
    fork_count: int = 0
    star_count: int = 0

    # Contributor lists (up to 100 each)
    commit_authors: list[str] = field(default_factory=list)
    pr_authors:     list[str] = field(default_factory=list)
    issue_authors:  list[str] = field(default_factory=list)

    # Archival status (GitHub only; None means not archived or unknown)
    archival_timestamp: datetime | None = None

    # Errors accumulated during collection (never written to the model)
    errors: list[Exception] = field(default_factory=list)

    # ── convenience ───────────────────────────────────────────────────────

    @property
    def has_data(self) -> bool:
        """True if any substantive field was populated.
        Used to distinguish ERROR (partial data) from FAILED (nothing at all).
        """
        return any([
            self.star_count, self.fork_count, self.commit_count,
            self.last_commit_hash, self.last_commit_timestamp,
            self.open_pr_count, self.merged_pr_count,
            self.open_issue_count, self.closed_issue_count,
            self.commit_authors, self.pr_authors, self.issue_authors,
        ])

    def to_model_kwargs(self) -> dict:
        """Return all fields except 'errors', suitable for
        RepositorySnapshot.objects.create(**snap.to_model_kwargs()).
        """
        return {
            f.name: getattr(self, f.name)
            for f in dataclasses.fields(self)
            if f.name != 'errors'
        }


class RepoCollector(ABC):
    """
    Abstract base class for all repository metadata collectors.

    Subclasses must define:
        URL_PATTERN  – compiled regex that matches URLs for this host
        _make_session(token) – return an authenticated requests.Session
        get_metadata(repo_url) – fetch and return a SnapshotData

    Shared utilities available to all subclasses:
        _get(url, **params)      – sleep-then-GET with raise_for_status
        _parse_dt(s)             – ISO-8601 string → UTC datetime
        _link_last_page(r)       – parse Link header for last page number
        _collect_unique(items, key_fn) – deduplicated list from API objects
    """

    URL_PATTERN: ClassVar[re.Pattern]
    API_SLEEP:   ClassVar[int] = 10      # seconds to sleep before each request

    # Email suffixes to skip during get_author_emails(). Subclasses may
    # extend this list with host-specific noreply domains.
    IGNORED_EMAIL_SUFFIXES: ClassVar[tuple[str, ...]] = (
        # '@users.noreply.github.com',
    )

    # Branch name prefixes to skip during get_author_emails(). Refs whose
    # short name starts with any of these are excluded from the walk.
    IGNORED_BRANCH_PREFIXES: ClassVar[tuple[str, ...]] = (
        'dependabot',
    )

    @property
    def _CLONE_ROOT(self) -> str:
        return settings.DBDB_SOURCEREPO_DIRECTORY.rstrip('/')

    def __init__(self, token: str | None = None, *, delete_on_exit: bool = False) -> None:
        self.token = token
        self.delete_on_exit = delete_on_exit
        self.session = self._make_session(token)
        self.log = logging.getLogger(type(self).__module__)
        self._repo_dir: str | None = None
        self._repo = None  # git.Repo once clone_url() is called

    def __del__(self) -> None:
        repo_dir = getattr(self, '_repo_dir', None)
        if repo_dir and self.delete_on_exit and os.path.isdir(repo_dir):
            self.log.debug("__del__: removing cloned repository at %s", repo_dir)
            shutil.rmtree(repo_dir, ignore_errors=True)
            self._repo_dir = None

    @abstractmethod
    def _make_session(self, token: str | None) -> requests.Session: ...

    @abstractmethod
    def get_metadata(self, repo_url: str, all_branches: bool = False) -> SnapshotData: ...

    @abstractmethod
    def get_commit_url(self, branch: str, commit: str) -> str:
        """Return the web URL for a specific commit on this platform.

        *branch* is the branch the commit belongs to; some platforms
        include it in the URL path.  *commit* is the full commit SHA.
        """
        ...

    @classmethod
    def match_url(cls, url: str) -> bool:
        """Return True if this collector handles the given URL."""
        return bool(cls.URL_PATTERN.search(url))

    # ── git clone / local repo helpers ───────────────────────────────────

    def fetch_latest(self, all_branches: bool = True) -> None:
        """Fetch the latest commits from the origin remote.

        When all_branches is True (default), fetches all remotes and all refs.
        When False, fetches only the configured refspecs for origin (typically
        just the default branch), which is faster for large repositories.

        Both prune remote-tracking refs for branches deleted upstream; without
        that a deleted branch "a/b" blocks fetching a new branch "a/b/c".
        """
        if all_branches:
            self.log.debug("fetch_latest: fetching all remotes in %s", self._repo_dir)
            self._repo.git.fetch('--all', '--prune')
        else:
            self.log.debug("fetch_latest: fetching origin (default branch) in %s", self._repo_dir)
            self._repo.git.fetch('--prune', 'origin')
        self.log.debug("fetch_latest: fetch complete")
        self.sync_local_branch()

    def sync_local_branch(self) -> bool:
        """Move the checked-out branch and working tree to origin/<branch>.

        A fetch only updates the remote-tracking refs, so without this the
        local branch (and HEAD, and the files on disk such as the README)
        stays frozen at the original clone. When HEAD names a branch origin
        doesn't have (an unborn "master" after a fallback clone, or ".invalid"
        after a failed checkout), it switches to origin/HEAD's branch instead.
        The clones are ours alone, so any local divergence is discarded.
        Returns True if HEAD moved.
        """
        import git as gitpkg

        def resolve(rev):
            try:
                return self._repo.git.rev_parse('--verify', '--quiet', f'{rev}^{{commit}}')
            except gitpkg.GitCommandError:
                return None

        try:
            branch = self._repo.git.symbolic_ref('--quiet', '--short', 'HEAD')
        except gitpkg.GitCommandError:
            if resolve('HEAD'):     # detached HEAD (e.g. a single-commit fetch): leave it
                return False
            branch = '.invalid'     # HEAD names an invalid ref (a failed clone checkout)
        new = resolve(f'origin/{branch}')
        if new is None:
            try:
                remote_head = self._repo.git.symbolic_ref('--quiet', '--short', 'refs/remotes/origin/HEAD')
            except gitpkg.GitCommandError:
                return False
            new = resolve(remote_head)
            if new is None:
                return False
            branch = remote_head.removeprefix('origin/')
        old = resolve('HEAD')
        if old == new:
            return False
        self.log.debug("sync_local_branch: moving %s from %s to %s", branch, (old or 'unborn')[:12], new[:12])
        self._repo.git.checkout('--quiet', '--force', '-B', branch, f'origin/{branch}')
        return True

    def _clone_dir(self, url: str) -> str:
        """Local clone directory for *url*: <CLONE_ROOT>/org/repo, from the last two URL path components."""
        from urllib.parse import urlparse

        path_parts = [p for p in urlparse(url).path.strip('/').split('/') if p]
        if path_parts and path_parts[-1].endswith('.git'):
            path_parts[-1] = path_parts[-1][:-4]
        if len(path_parts) >= 2:
            name = '/'.join(path_parts[-2:])
        else:
            name = path_parts[-1] if path_parts else url.rstrip('/').split('/')[-1]
        return os.path.join(self._CLONE_ROOT, name)

    def clone_url(
        self,
        url: str,
        *,
        depth: int | None = None,
        commit: str | None = None,
        all_branches: bool = False,
        pull: bool = True,
    ) -> None:
        """Clone or fetch *url* into <CLONE_ROOT>/org/repo using gitpython.

        The local path uses the last two URL path segments as org/repo so that
        repos from different organizations with the same name don't collide
        (e.g. ClickHouse/ClickHouse vs Altinity/ClickHouse).

        If the directory already exists it is reused without re-cloning.
        Pass pull=True to fetch the latest commits when reusing an existing clone.
        Call with commit=<sha> to do a shallow fetch of a single commit.
        Call with all_branches=True to clone every branch (for email harvesting).
        The clone is only removed on instance destruction when delete_on_exit=True.
        """
        import git as gitpkg

        repo_dir = self._clone_dir(url)
        os.makedirs(os.path.dirname(repo_dir), exist_ok=True)

        self._repo_dir = repo_dir

        if os.path.isdir(repo_dir):
            try:
                self.log.debug("clone_url: reusing existing clone at %s", repo_dir)
                self._repo = gitpkg.Repo(repo_dir)
                # A single-commit fetch (commit=...) leaves a repo with no origin, and an
                # interrupted clone one with no refs; neither can ever be fetched into
                complete = 'origin' in {r.name for r in self._repo.remotes} and bool(self._repo.refs)
                if commit and not complete:
                    self._repo.git.update_environment(GIT_TERMINAL_PROMPT='0')
                    self._repo.git.fetch(f'--depth={depth or 1}', url, commit)
                    return
                if not complete:
                    self.log.warning("clone_url: %s is not a full clone; removing and re-cloning", repo_dir)
                    raise gitpkg.InvalidGitRepositoryError(repo_dir)
                if pull:
                    self.log.debug("clone_url: pulling latest commit into %s", repo_dir)
                    self.fetch_latest(all_branches=all_branches)
                return
            except gitpkg.InvalidGitRepositoryError:
                import shutil
                self.log.warning("clone_url: invalid repo at %s, removing and re-cloning", repo_dir)
                shutil.rmtree(repo_dir)

        self.log.debug(f"clone_url: cloning repo to {repo_dir}")

        # Disable all interactive credential prompts. Any URL that requires
        # authentication will cause git to exit non-zero immediately, which
        # gitpython raises as GitCommandError — treated as unavailable/dead.
        no_prompt = {'GIT_TERMINAL_PROMPT': '0'}
        if commit:
            self.log.debug("clone_url: bare init + shallow fetch commit %s from %s", commit, url)
            os.makedirs(repo_dir)
            self._repo = gitpkg.Repo.init(repo_dir)
            self._repo.git.update_environment(**no_prompt)
            depth_arg = f'--depth={depth}' if depth is not None else '--depth=1'
            self._repo.git.fetch(depth_arg, url, commit)
            self.log.debug("clone_url: fetched commit %s", commit)
        else:
            clone_kwargs: dict = {'env': no_prompt}
            if depth is not None:
                clone_kwargs['depth'] = depth
            if all_branches:
                clone_kwargs['no_single_branch'] = True
            self.log.debug("clone_url: cloning %s (all_branches=%s, depth=%s)", url, all_branches, depth)
            try:
                self._repo = gitpkg.Repo.clone_from(url, repo_dir, **clone_kwargs)
            except gitpkg.GitCommandError as exc:
                if 'multiple updates for ref' not in (exc.stderr or ''):
                    raise
                # Attempt 2: --single-branch creates only one remote-tracking
                # ref, avoiding case-insensitive name collisions on NAS/Samba
                # filesystems or repos with duplicate branch names.
                clone_kwargs.pop('no_single_branch', None)
                clone_kwargs['single_branch'] = True
                self.log.warning(
                    "clone_url: duplicate refs in %s; retrying with --single-branch", url,
                )
                shutil.rmtree(repo_dir, ignore_errors=True)
                try:
                    self._repo = gitpkg.Repo.clone_from(url, repo_dir, **clone_kwargs)
                except gitpkg.GitCommandError as exc2:
                    if 'multiple updates for ref' not in (exc2.stderr or ''):
                        raise
                    # Attempt 3: even --single-branch fails when the remote
                    # advertises a branch and a tag with the same name (e.g.
                    # "2026.05").  Fall back to bare init + direct HEAD fetch
                    # which creates zero remote-tracking refs.
                    self.log.warning(
                        "clone_url: --single-branch also failed for %s; "
                        "falling back to direct HEAD fetch", url,
                    )
                    shutil.rmtree(repo_dir, ignore_errors=True)
                    os.makedirs(repo_dir)
                    self._repo = gitpkg.Repo.init(repo_dir)
                    self._repo.git.update_environment(**no_prompt)
                    self._repo.create_remote('origin', url)
                    self._repo.git.fetch('origin', '+HEAD:refs/heads/fetched_default')
            self.log.debug("clone_url: clone complete, %d refs", len(list(self._repo.references)))

    def get_commit_metadata(self, commit_id: str) -> tuple[str, datetime]:
        """Return (message, timestamp) for a specific commit in self._repo."""
        self.log.debug("get_commit_metadata: resolving commit %s", commit_id)
        commit = self._repo.commit(commit_id)
        message = commit.message.rstrip()
        timestamp = datetime.fromtimestamp(commit.committed_date, tz=UTC)
        self.log.debug("get_commit_metadata: timestamp=%s message=%r", timestamp, message[:80])
        return message, timestamp

    def get_readme(self) -> str | None:
        """Return the contents of the README file from the root of the cloned repository, or None.

        Prefers README.md (case-insensitive); falls back to any file whose name
        starts with 'readme' regardless of extension (also case-insensitive).
        """
        if not self._repo_dir:
            return None
        try:
            entries = os.listdir(self._repo_dir)
        except OSError:
            return None
        # Prefer README.md (case-insensitive match)
        chosen = next(
            (e for e in entries if e.lower() == 'readme.md'),
            None,
        )
        # Fall back to any readme.* file
        if chosen is None:
            chosen = next(
                (e for e in entries if e.lower().startswith('readme.')),
                None,
            )
        if chosen is None:
            return None
        with open(os.path.join(self._repo_dir, chosen), encoding='utf-8', errors='replace') as fh:
            return fh.read()

    def get_first_commit_timestamp(self) -> datetime | None:
        """Return the timestamp of the earliest commit across all branches in self._repo."""
        refs = list(self._repo.references)
        self.log.debug("get_first_commit_timestamp: scanning %d refs", len(refs))
        seen: set[str] = set()
        earliest: datetime | None = None
        for ref in refs:
            for commit in self._repo.iter_commits(ref):
                if commit.hexsha in seen:
                    continue
                seen.add(commit.hexsha)
                ts = datetime.fromtimestamp(commit.committed_date, tz=UTC)
                if earliest is None or ts < earliest:
                    earliest = ts
        self.log.debug("get_first_commit_timestamp: earliest=%s (across %d unique commits)", earliest, len(seen))
        return earliest

    def _resolve_branch_ref(self, branch: str):
        """Return the best ref object for *branch*, or None if not found.

        Tries the remote-tracking name (origin/<branch>) first, since
        fetch_latest() updates it but never moves the local branch, then the
        local branch (refs/heads/<branch>).  Returns None when neither
        exists — callers should fall back to walking all refs.
        """
        for name in (f'origin/{branch}', branch):
            try:
                return self._repo.refs[name]
            except IndexError:
                pass
        return None

    def get_author_emails(self, branch: str | None = None) -> list[str]:
        """Return unique author emails from commits in the cloned repository.

        If *branch* is given, only commits reachable from that branch are
        walked. If *branch* is None, all refs are walked.
        Emails ending with any suffix in IGNORED_EMAIL_SUFFIXES are skipped.
        """
        if branch:
            if branch.startswith(self.IGNORED_BRANCH_PREFIXES):
                self.log.debug("get_author_emails: skipping ignored branch %r", branch)
                return []
            ref = self._resolve_branch_ref(branch)
            if ref is not None:
                refs = [ref]
                self.log.debug("get_author_emails: walking branch %r", branch)
            else:
                refs = [r for r in self._repo.references if not r.name.startswith(self.IGNORED_BRANCH_PREFIXES)]
                self.log.debug("get_author_emails: branch %r not found, walking %d refs", branch, len(refs))
        else:
            refs = [
                r for r in self._repo.references
                if not r.name.startswith(self.IGNORED_BRANCH_PREFIXES)
            ]
            self.log.debug("get_author_emails: walking %d refs", len(refs))
        seen: set[str] = set()
        result: list[str] = []
        ignored = 0
        for ref in refs:
            for commit in self._repo.iter_commits(ref):
                email = commit.author.email
                if not email or email in seen:
                    continue
                if email.endswith(self.IGNORED_EMAIL_SUFFIXES):
                    self.log.debug("get_author_emails: ignoring %s", email)
                    ignored += 1
                    continue
                seen.add(email)
                result.append(email)
        self.log.debug(
            "get_author_emails: found %d unique author emails (%d ignored)",
            len(result), ignored,
        )
        return result

    @property
    def _origin_url(self) -> str:
        """HTTPS URL of the origin remote, normalising SSH remote URLs.

        Converts ``git@github.com:owner/repo.git`` to
        ``https://github.com/owner/repo`` so subclasses can apply their
        URL_PATTERN uniformly regardless of how the repo was cloned.
        """
        url = self._repo.remotes.origin.url
        url = re.sub(r'^git@([^:]+):(.+?)(?:\.git)?$', r'https://\1/\2', url)
        return url.rstrip('/')

    @staticmethod
    def _commit_agents(rules, commit) -> dict:
        """{agent: rule} for the coding agents the CommitRules credit a gitpython commit to."""
        from dbdb.core.utils.repositories.rules import message_trailers
        return rules.agents(commit.author.name or '', commit.author.email or '',
                            message_trailers(commit.message), commit.hexsha)

    def get_coding_agent_commits(
        self,
        branch: str | None = None,
        since_hash: str | None = None,
        all_branches: bool = False,
    ) -> 'dict[AttributeOption, str]':
        """Scan commits for AI coding-agent co-authorship and return latest hits.

        A commit counts for an agent when one of that agent's enabled Coding
        Agent CommitRules matches its author or trailers (see
        dbdb/core/utils/repositories/rules.py; the rules are edited in the admin).

        Args:
            branch: If given, commits reachable from that branch are scanned.
                    If None and all_branches is False, HEAD is used.
            since_hash: If given, only commits newer than this hash are examined.
            all_branches: If True, walk all refs (--all) when branch is None or
                          not found. If False (default), fall back to HEAD.

        Returns:
            A dict mapping AttributeOption → hexsha of the latest commit where
            that agent appears as author or co-author.  Agents with no matching
            commit are omitted.
        """
        from dbdb.core.utils.repositories.rules import CommitRules

        rules = CommitRules.load()
        if not rules.agent_rules:
            return {}

        fallback = '--all' if all_branches else 'HEAD'
        if branch:
            ref = self._resolve_branch_ref(branch)
            if ref is not None:
                base_rev = ref
                self.log.debug("get_coding_agent_commits: scanning branch %r", branch)
            else:
                base_rev = fallback
                self.log.debug("get_coding_agent_commits: branch %r not found, scanning %s", branch, fallback)
        else:
            base_rev = fallback
            self.log.debug("get_coding_agent_commits: scanning %s", fallback)

        if since_hash and base_rev != '--all':
            try:
                self._repo.commit(since_hash)
                rev = f'{since_hash}..{base_rev}'
                self.log.debug("get_coding_agent_commits: incremental scan from %s", since_hash[:12])
            except Exception:
                rev = base_rev
                self.log.debug("get_coding_agent_commits: %s not found in repo, falling back to full scan", since_hash[:12])
        else:
            rev = base_rev

        # agent -> (committed_date, hexsha) for the best (latest) match found
        best: dict = {}

        for commit in self._repo.iter_commits(rev):
            for agent in self._commit_agents(rules, commit):
                date = commit.committed_date
                if agent not in best or date > best[agent][0]:
                    best[agent] = (date, commit.hexsha)

        result = {agent: hexsha for agent, (_, hexsha) in best.items()}
        self.log.debug(
            "get_coding_agent_commits: found %d agent(s): %s",
            len(result),
            ', '.join(a.slug for a in result),
        )
        return result

    def get_first_coding_agent_commit(
        self, since: datetime | None = None
    ) -> 'tuple[datetime, str, str] | None':
        """Return the earliest agent commit across all refs as (datetime, agent_name, hexsha).

        Uses the same CommitRules as get_coding_agent_commits().

        Args:
            since: If given, commits older than this date are not traversed.

        Returns:
            (timestamp, agent_name, commit_hexsha) for the earliest matching commit,
            or None if no agent commits are found.
        """
        from dbdb.core.utils.repositories.rules import CommitRules

        rules = CommitRules.load()
        if not rules.agent_rules:
            return None

        iter_kwargs: dict = {}
        if since is not None:
            iter_kwargs['since'] = since.strftime('%Y-%m-%d')

        # (committed_date, agent.name, hexsha) for the earliest match found
        earliest: tuple[int, str, str] | None = None

        for commit in self._repo.iter_commits('HEAD', **iter_kwargs):
            for agent in self._commit_agents(rules, commit):
                if earliest is None or commit.committed_date < earliest[0]:
                    earliest = (commit.committed_date, agent.name, commit.hexsha)
                break

        if earliest is None:
            return None
        return (datetime.fromtimestamp(earliest[0], tz=UTC), earliest[1], earliest[2])

    def get_coding_agent_stats(
        self, since: datetime | None = None
    ) -> 'tuple[int, dict[AttributeOption, tuple[int, datetime, str]]]':
        """Return (commits_examined, per-agent stats).

        commits_examined is the total number of unique commits walked. The stats
        dict maps each matched agent to (total_commits, first_commit_dt, first_hexsha).
        Walks all refs in a single pass (with optional --since cutoff).

        Args:
            since: If given, commits older than this date are not traversed.
        """
        from dbdb.core.utils.repositories.rules import CommitRules

        rules = CommitRules.load()
        if not rules.agent_rules:
            return 0, {}

        iter_kwargs: dict = {}
        if since is not None:
            iter_kwargs['since'] = since.strftime('%Y-%m-%d')

        # per agent: [count, earliest_committed_date_int, earliest_hexsha]
        stats: dict = {}
        examined = 0

        for commit in self._repo.iter_commits('HEAD', **iter_kwargs):
            examined += 1
            for agent in self._commit_agents(rules, commit):
                if agent not in stats:
                    stats[agent] = [1, commit.committed_date, commit.hexsha]
                else:
                    stats[agent][0] += 1
                    if commit.committed_date < stats[agent][1]:
                        stats[agent][1] = commit.committed_date
                        stats[agent][2] = commit.hexsha

        return examined, {
            agent: (vals[0], datetime.fromtimestamp(vals[1], tz=UTC), vals[2])
            for agent, vals in stats.items()
        }

    # ── shared request helper ─────────────────────────────────────────────

    def _get(self, url: str, **params) -> requests.Response:
        """Sleep (API_SLEEP seconds), then GET url, then raise on non-2xx."""
        if self.API_SLEEP:
            time.sleep(self.API_SLEEP)
        r = self.session.get(url, params=params or None, timeout=30)
        r.raise_for_status()
        return r

    # ── shared static utilities ───────────────────────────────────────────

    @staticmethod
    def _parse_dt(s: str | None) -> datetime | None:
        if not s:
            return None
        dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
        # API timestamps without a zone (SourceForge's) are UTC, not the server's local time
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)

    @staticmethod
    def _link_last_page(response: requests.Response) -> int | None:
        """Parse the Link header to get the last page number.
        When per_page=1 this equals the total item count.
        """
        link = response.headers.get('Link', '')
        m = re.search(r'<[^>]+[?&]page=(\d+)[^>]*>;\s*rel="last"', link)
        return int(m.group(1)) if m else None

    @staticmethod
    def _collect_unique(items: list, key_fn) -> list[str]:
        """Return a deduplicated list of non-empty strings produced by key_fn."""
        seen: set[str] = set()
        result: list[str] = []
        for item in items:
            val = key_fn(item)
            if val and val not in seen:
                seen.add(val)
                result.append(val)
        return result
