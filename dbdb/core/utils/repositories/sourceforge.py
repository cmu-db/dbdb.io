"""SourceForge projects: metadata from the Allura REST API, source code as a local git repo.

A SourceForge project URL (sourceforge.net/projects/<name>) is a project page,
not a repository. Projects keep their code in git, Subversion or (read-only,
archived) CVS, or only publish file releases. discover_source() picks one, and
clone_url() turns it into a git repository in the usual clone directory, so
the snapshot, activity and coding-agent code all work unchanged:

- git:   cloned as usual.
- svn:   converted with git-svn (trunk only), fetched incrementally afterwards.
- cvs:   SourceForge's code-snapshot zip of the raw CVS repository, converted
         with cvs-fast-export. Re-converted only when the zip changes.
- files: no repository. Snapshots record the newest file release date as the
         last commit; there is no activity or coding-agent scan.

The choice is stored on RepositoryInfo (source_kind / source_url) so later runs
skip discovery and admins can override it. The system packages git-svn and
cvs-fast-export come from scripts/install_packages.sh.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import requests
from defusedxml import ElementTree
from django.conf import settings

from .base import RepoCollector, SnapshotData

GIT, SVN, CVS, FILES = 'git', 'svn', 'cvs', 'files'
_REPO_KINDS = (GIT, SVN, CVS)

_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9_-]*$')
_SVN_PATH_RE = re.compile(r'^[\w.+-]+$')
_SVN_REVISION_RE = re.compile(r'^git-svn-id: \S+@(\d+) ', re.MULTILINE)
# Preferred SVN subdirectory when a repository keeps several projects, each with its own trunk
_SVN_MAIN_DIRS = ('base', 'core', 'main', 'src')
# Marker in the clone's .git directory: which source it was built from (and the CVS zip's Last-Modified)
_MARKER = 'dbdb-source'
_SVN_AUTHORS_PROG = 'sh -c \'echo "$0 <$0@users.sourceforge.net>"\''
_CVS_EMAIL_DOMAIN = 'users.sourceforge.net'


class NoSourceRepository(Exception):
    """The project has no source repository (only file releases): there is nothing to clone."""


@dataclass(frozen=True)
class Source:
    kind: str   # git / svn / cvs / files
    url: str


def cvs_archive_url(shortname: str) -> str:
    return f'https://sourceforge.net/code-snapshots/cvs/{shortname[0]}/{shortname[:2]}/{shortname}.zip'


def files_feed_url(shortname: str) -> str:
    return f'https://sourceforge.net/projects/{shortname}/rss?path=/'


def check_source_url(shortname: str, kind: str, url: str) -> str:
    """Return the mount point (or '') of a valid *url* for *kind*; raise ValueError otherwise.

    Source URLs come from SourceForge's API or an admin and end up on git/svn
    command lines, so only SourceForge's own URL shapes for the project are accepted.
    """
    if not _NAME_RE.match(shortname):
        raise ValueError(f"Invalid SourceForge project name: {shortname!r}")
    name = re.escape(shortname)
    if kind in (GIT, SVN):
        path = r'/?' if kind == GIT else r'(?:/[\w.+-]+)*/?'
        match = re.fullmatch(rf'https://{kind}\.code\.sf\.net/p/{name}/([a-z0-9_-]+){path}', url)
        if match and '..' not in url:
            return match.group(1)
    elif kind == CVS:
        if url == cvs_archive_url(shortname):
            return ''
    elif kind == FILES:
        if url == files_feed_url(shortname):
            return ''
    else:
        raise ValueError(f"Unknown source kind: {kind!r}")
    raise ValueError(f"Not a SourceForge {kind} URL for project {shortname!r}: {url}")


def safe_extract(zip_path: str, dest: str, *, max_bytes: int, max_files: int) -> None:
    """Extract *zip_path* into *dest*, refusing links, paths outside *dest* and oversized archives."""
    dest_real = os.path.realpath(dest)
    with zipfile.ZipFile(zip_path) as zf:
        infos = zf.infolist()
        if len(infos) > max_files:
            raise ValueError(f"Archive has {len(infos)} entries (limit {max_files})")
        total = sum(info.file_size for info in infos)
        if total > max_bytes:
            raise ValueError(f"Archive expands to {total} bytes (limit {max_bytes})")
        for info in infos:
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError(f"Archive contains a symbolic link: {info.filename}")
            target = os.path.realpath(os.path.join(dest, info.filename))
            if target != dest_real and not target.startswith(dest_real + os.sep):
                raise ValueError(f"Archive entry escapes the target directory: {info.filename}")
        zf.extractall(dest)


class SourceForgeCollector(RepoCollector):
    """Collect repository metadata from the SourceForge / Allura REST API.

    Commit, branch and author fields come from the local git repository built
    by clone_url() (see the module docstring). Issues come from the REST API;
    SourceForge has no pull requests or stars.

    Authentication: set SOURCEFORGE_API_TOKEN in Django settings if available.
    Public projects require no token; the token is passed as ?access_token=.
    """

    # Matches both sourceforge.net/projects/{name} and sourceforge.net/p/{name}
    URL_PATTERN = re.compile(r'sourceforge\.net/(?:projects|p)/([^/\s?#]+)', re.IGNORECASE)
    API_SLEEP   = 1   # conservative — SourceForge has no documented rate limit

    _API = 'https://sourceforge.net/rest'

    def __init__(self, token: str | None = None, *, delete_on_exit: bool = False, repo_info=None) -> None:
        super().__init__(token, delete_on_exit=delete_on_exit)
        # RepositoryInfo holding the stored source choice (set by get_collector); None = always discover
        self.repo_info = repo_info
        self._source: Source | None = None
        self._shortname = ''

    def _make_session(self, token: str | None) -> requests.Session:
        s = requests.Session()
        # Token is passed per-request as a query param, not a header.
        # Store it so _get_sf() can inject it.
        self._token = token
        return s

    def _get_sf(self, url: str, **params) -> requests.Response:
        """Like _get() but injects access_token if set."""
        if self._token:
            params['access_token'] = self._token
        return self._get(url, **params)

    @classmethod
    def shortname(cls, url: str) -> str:
        match = cls.URL_PATTERN.search(url)
        if not match:
            raise ValueError(f"Invalid SourceForge URL: {url}")
        name = match.group(1).lower()
        if not _NAME_RE.match(name):
            raise ValueError(f"Invalid SourceForge project name: {name!r}")
        return name

    # ── finding the source ───────────────────────────────────────────────

    def _feed_dates(self, url: str) -> list[datetime]:
        """pubDate of every item in an RSS feed (newest first, as SourceForge orders them)."""
        response = self._get(url)
        root = ElementTree.fromstring(response.content)
        dates = []
        for item in root.iter('item'):     # not the channel's own pubDate (when the feed was built)
            try:
                date = parsedate_to_datetime(item.findtext('pubDate').strip())
                # SourceForge writes '-0000' (RFC 2822 for "UTC, zone unknown"), which parses naive
                dates.append(date if date.tzinfo else date.replace(tzinfo=UTC))
            except (TypeError, ValueError, AttributeError):
                continue
        return dates

    def latest_release(self, shortname: str) -> datetime | None:
        """Date of the newest file in the project's Files area, or None when it has none."""
        dates = self._feed_dates(files_feed_url(shortname))
        return max(dates) if dates else None

    def _svn_trunk(self, url: str, shortname: str) -> str:
        """The trunk to convert in an SVN repository: <root>/trunk, or <root>/<dir>/trunk
        when the repository holds several projects (preferring _SVN_MAIN_DIRS), else the root."""
        def subdirs(dir_url):
            html = self._get(dir_url).text
            return [h[:-1] for h in re.findall(r'href="([^"?#/][^"?#]*/)"', html)
                    if _SVN_PATH_RE.match(h[:-1])]

        root = url.rstrip('/')
        top = subdirs(root + '/')
        if 'trunk' in top:
            return f'{root}/trunk'
        nested = [d for d in top if 'trunk' in subdirs(f'{root}/{d}/')]
        if not nested:
            return root
        preferred = [d for d in (shortname, *_SVN_MAIN_DIRS) if d in nested]
        return f'{root}/{(preferred or nested)[0]}/trunk'

    def discover_source(self, shortname: str) -> Source:
        """Pick where to read the project's code from (see the module docstring).

        Among git and SVN repositories the one with the newest commit wins (empty
        ones are skipped), then the CVS archive, then file releases.
        Raises ValueError when the project has none of them.
        """
        project = self._get_sf(f'{self._API}/p/{shortname}').json()
        candidates = []
        has_cvs = False
        for tool in project.get('tools') or []:
            kind, mount = tool.get('name'), tool.get('mount_point') or ''
            if kind not in _REPO_KINDS or not _NAME_RE.match(mount):
                continue
            if kind == CVS:
                has_cvs = True
                continue
            info = self._get_sf(f'{self._API}/p/{shortname}/{mount}').json()
            url = (info.get('clone_url_https_anon') or '').rstrip('/')
            try:
                check_source_url(shortname, kind, url)
            except ValueError as exc:
                self.log.warning("discover_source: skipping %s/%s: %s", shortname, mount, exc)
                continue
            dates = self._feed_dates(f'https://sourceforge.net/p/{shortname}/{mount}/feed')
            count = info.get('commit_count') or 0
            if not dates and not count:
                self.log.debug("discover_source: %s/%s is empty", shortname, mount)
                continue
            newest = max(dates) if dates else None
            self.log.debug("discover_source: %s/%s (%s) newest=%s commits=%s", shortname, mount, kind, newest, count)
            candidates.append(((newest is not None, newest or datetime.min, count), kind, url))
        if candidates:
            _, kind, url = max(candidates, key=lambda c: c[0])
            if kind == SVN:
                url = self._svn_trunk(url, shortname)
            return Source(kind, url)
        if has_cvs:
            return Source(CVS, cvs_archive_url(shortname))
        if self.latest_release(shortname):
            return Source(FILES, files_feed_url(shortname))
        raise ValueError(f"SourceForge project {shortname!r} has no source repository or file releases")

    def source_for(self, url: str) -> Source:
        """The project's Source: the one stored on repo_info, else discovered (and stored)."""
        shortname = self.shortname(url)
        if self._source is not None and self._shortname == shortname:
            return self._source
        info = self.repo_info
        if info is not None and info.source_kind and info.source_url:
            check_source_url(shortname, info.source_kind, info.source_url)
            source = Source(info.source_kind, info.source_url)
        else:
            source = self.discover_source(shortname)
            self.log.info("SourceForge project %s: using %s source %s", shortname, source.kind, source.url)
            if info is not None and info.pk:
                info.source_kind, info.source_url = source.kind, source.url
                info.save(update_fields=['source_kind', 'source_url', 'modified'])
        self._source, self._shortname = source, shortname
        return source

    # ── building the local git repository ───────────────────────────────

    def _clone_dir(self, url: str) -> str:
        # Keyed by project (set by source_for()), whatever the source URL looks like
        return os.path.join(self._CLONE_ROOT, 'sourceforge.net', self._shortname)

    def _run(self, args: list[str], cwd: str, **kwargs) -> subprocess.CompletedProcess:
        self.log.debug("run: %s (in %s)", ' '.join(args), cwd)
        env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
        if 'stdout' not in kwargs:
            kwargs.setdefault('stdout', subprocess.PIPE)
        kwargs.setdefault('stderr', subprocess.PIPE)
        try:
            return subprocess.run(args, cwd=cwd, env=env, check=True,
                                  timeout=settings.SOURCEFORGE_CONVERT_TIMEOUT, **kwargs)
        except subprocess.CalledProcessError as exc:
            output = (exc.stderr or b'').decode(errors='replace').strip().splitlines()
            raise RuntimeError(f"{' '.join(args[:3])} failed ({exc.returncode}): {' | '.join(output[-5:])}") from exc

    @staticmethod
    def _read_marker(repo_dir: str) -> list[str]:
        try:
            with open(os.path.join(repo_dir, '.git', _MARKER)) as fh:
                return fh.read().split()
        except OSError:
            return []

    @staticmethod
    def _write_marker(repo_dir: str, *values: str) -> None:
        with open(os.path.join(repo_dir, '.git', _MARKER), 'w') as fh:
            fh.write(' '.join(values) + '\n')

    def clone_url(self, url: str, *, depth: int | None = None, commit: str | None = None,
                  all_branches: bool = False, pull: bool = True) -> None:
        """Build or update the project's local git repository (see the module docstring).

        Raises NoSourceRepository for projects that only publish file releases.
        """
        import git as gitpkg

        source = self.source_for(url)
        if source.kind == FILES:
            raise NoSourceRepository(f"SourceForge project {self._shortname!r} only publishes file releases")
        repo_dir = self._clone_dir(url)
        self._repo_dir = repo_dir
        marker = self._read_marker(repo_dir)
        if os.path.isdir(repo_dir) and marker[:2] != [source.kind, source.url]:
            # Built from another source (or by an older version): start over
            self.log.info("clone_url: %s was built from %s; rebuilding from %s", repo_dir, marker[:2], source.url)
            shutil.rmtree(repo_dir)
            marker = []
        os.makedirs(os.path.dirname(repo_dir), exist_ok=True)

        if source.kind == GIT:
            if not marker and os.path.isdir(repo_dir):
                shutil.rmtree(repo_dir)
            super().clone_url(source.url, depth=depth, commit=commit, all_branches=all_branches, pull=pull)
            self._write_marker(repo_dir, source.kind, source.url)
        elif source.kind == SVN:
            self._build_svn(source.url, repo_dir, pull=pull, resume=bool(marker))
        else:
            self._build_cvs(source.url, repo_dir, pull=pull, built=bool(marker), stamp=marker[2:])
        self._repo = gitpkg.Repo(repo_dir)

    def _build_svn(self, url: str, repo_dir: str, *, pull: bool, resume: bool) -> None:
        """git-svn import of *url* (a trunk). Fetches are incremental and resume after an interruption."""
        if not resume:
            os.makedirs(repo_dir, exist_ok=True)
            self._run(['git', 'svn', 'init', url, '.'], cwd=repo_dir)
            self._run(['git', 'config', 'svn.authorsProg', _SVN_AUTHORS_PROG], cwd=repo_dir)
            self._write_marker(repo_dir, SVN, url)
        elif not pull and self._has_ref(repo_dir, 'refs/heads/master'):
            return
        self.log.info("clone_url: fetching %s with git-svn (the first run can take a long time)", url)
        self._run(['git', 'svn', 'fetch', '--quiet'], cwd=repo_dir)
        if not self._has_ref(repo_dir, 'refs/remotes/git-svn'):
            raise ValueError(f"SVN repository {url} has no commits")
        self._run(['git', 'checkout', '--quiet', '--force', '-B', 'master', 'refs/remotes/git-svn'], cwd=repo_dir)

    def _has_ref(self, repo_dir: str, ref: str) -> bool:
        result = subprocess.run(['git', 'rev-parse', '--verify', '--quiet', ref], cwd=repo_dir,
                                capture_output=True)
        return result.returncode == 0

    def _build_cvs(self, zip_url: str, repo_dir: str, *, pull: bool, built: bool, stamp: list[str]) -> None:
        """Download SourceForge's CVS archive and convert it with cvs-fast-export (when it changed)."""
        if built and not pull:
            return
        head = self.session.head(zip_url, allow_redirects=True, timeout=60)
        head.raise_for_status()
        last_modified = re.sub(r'\s+', '_', head.headers.get('Last-Modified', '').strip()) or 'unknown'
        if built and stamp == [last_modified]:
            self.log.debug("clone_url: CVS archive %s is unchanged", zip_url)
            return
        with tempfile.TemporaryDirectory(dir=self._CLONE_ROOT, prefix='.sourceforge-cvs-') as tmp:
            archive = os.path.join(tmp, 'cvs.zip')
            self._download(zip_url, archive)
            extracted = os.path.join(tmp, 'cvs')
            os.makedirs(extracted)
            safe_extract(archive, extracted, max_bytes=settings.SOURCEFORGE_MAX_EXTRACT_BYTES,
                         max_files=settings.SOURCEFORGE_MAX_ARCHIVE_FILES)
            os.remove(archive)
            # The zip holds <project>/<module>/...,v (and CVSROOT, the server's own config)
            top = [d for d in os.listdir(extracted) if os.path.isdir(os.path.join(extracted, d))]
            cvsroot = os.path.join(extracted, top[0]) if len(top) == 1 else extracted
            masters = []
            for dirpath, dirnames, filenames in os.walk(cvsroot):
                dirnames[:] = sorted(d for d in dirnames if d != 'CVSROOT')
                masters += [os.path.relpath(os.path.join(dirpath, f), cvsroot)
                            for f in sorted(filenames) if f.endswith(',v')]
            if not masters:
                raise ValueError(f"CVS archive {zip_url} has no files")

            build = os.path.join(tmp, 'git')
            os.makedirs(build)
            self._run(['git', 'init', '--quiet'], cwd=build)
            file_list = ('\n'.join(masters) + '\n').encode()
            # CVS only records user IDs: map each to its SourceForge address
            ids = self._run(['cvs-fast-export', '-q', '-a'], cwd=cvsroot, input=file_list).stdout
            authormap = os.path.join(tmp, 'authors')
            with open(authormap, 'w') as fh:
                for user in sorted(set(ids.decode(errors='replace').split())):
                    if re.fullmatch(r'[\w.-]+', user):
                        fh.write(f'{user} = {user} <{user}@{_CVS_EMAIL_DOMAIN}>\n')
            stream = os.path.join(tmp, 'stream.fi')
            with open(stream, 'wb') as out:
                self._run(['cvs-fast-export', '-q', '-A', authormap], cwd=cvsroot, input=file_list, stdout=out)
            with open(stream, 'rb') as fi:
                self._run(['git', 'fast-import', '--quiet'], cwd=build, stdin=fi)
            if not self._has_ref(build, 'refs/heads/master'):
                raise ValueError(f"CVS archive {zip_url} converted to no commits")
            self._run(['git', 'checkout', '--quiet', '--force', 'master'], cwd=build)
            self._write_marker(build, CVS, zip_url, last_modified)
            if os.path.isdir(repo_dir):
                shutil.rmtree(repo_dir)
            shutil.move(build, repo_dir)
        self.log.info("clone_url: converted CVS archive %s (%d files)", zip_url, len(masters))

    def _download(self, url: str, path: str) -> None:
        limit = settings.SOURCEFORGE_MAX_DOWNLOAD_BYTES
        size = 0
        with self.session.get(url, stream=True, timeout=60) as response:
            response.raise_for_status()
            with open(path, 'wb') as out:
                for chunk in response.iter_content(chunk_size=1 << 20):
                    size += len(chunk)
                    if size > limit:
                        raise ValueError(f"{url} is larger than {limit} bytes")
                    out.write(chunk)

    # ── commit links and snapshot data ──────────────────────────────────

    def get_commit_url(self, branch: str, commit: str) -> str:
        source = self._source
        if source is None:
            raise NotImplementedError("get_commit_url() needs clone_url() first")
        mount = check_source_url(self._shortname, source.kind, source.url)
        if source.kind == GIT:
            return f'https://sourceforge.net/p/{self._shortname}/{mount}/ci/{commit}/'
        if source.kind == SVN:
            match = _SVN_REVISION_RE.search(self._repo.commit(commit).message)
            if match:
                return f'https://sourceforge.net/p/{self._shortname}/{mount}/{match.group(1)}/'
        raise NotImplementedError(f"No commit URL for {source.kind} commit {commit}")

    def _fill_from_repo(self, snap: SnapshotData) -> None:
        """Commit and branch fields from the local repository's default branch."""
        head = self._repo.head.commit
        snap.commit_count = int(self._repo.git.rev_list('--count', 'HEAD'))
        snap.last_commit_hash = head.hexsha
        snap.last_commit_timestamp = datetime.fromtimestamp(head.committed_date, tz=UTC)
        snap.branch_names = sorted(h.name for h in self._repo.heads)
        snap.branch_count = len(snap.branch_names)
        snap.branch_default_name = self._repo.active_branch.name
        snap.commit_authors = self.get_author_emails()

    @staticmethod
    def _issue_tracker(project: dict) -> str | None:
        """Mount point of the project's bug tracker ('bugs' or 'tickets' when present), or None."""
        mounts = [t.get('mount_point') or '' for t in project.get('tools') or [] if t.get('name') == 'tickets']
        mounts = [m for m in mounts if _NAME_RE.match(m)]
        for preferred in ('bugs', 'tickets', 'issues'):
            if preferred in mounts:
                return preferred
        return mounts[0] if mounts else None

    def get_metadata(self, repo_url: str, all_branches: bool = False) -> SnapshotData:
        shortname = self.shortname(repo_url)
        self.log.debug("Fetching SourceForge metadata for %s (%s)",
                       shortname, "with token" if self.token else "no token")

        base    = f'{self._API}/p/{shortname}'
        snap    = SnapshotData()

        # ── project info (forks, issue tracker) ───────────────────────────
        tracker = None
        try:
            r = self._get_sf(base)
            proj = r.json().get('project') or r.json()
            snap.fork_count = len(proj.get('forks') or [])
            tracker = self._issue_tracker(proj)
        except Exception as exc:
            snap.errors.append(exc)

        # ── commits, branches and authors from the local repository ──────
        try:
            if self.source_for(repo_url).kind == FILES:
                snap.last_commit_timestamp = self.latest_release(shortname)
            else:
                self.clone_url(repo_url, all_branches=all_branches)
                self._fill_from_repo(snap)
        except Exception as exc:
            snap.errors.append(exc)

        if tracker is None:
            # No issue tracker (or no project info): nothing more to collect
            return snap
        # Only the search endpoint applies q (the plain list returns every ticket). Status names
        # vary by tracker (closed, closed-fixed, open-later, ...), so match on the prefix.
        tickets = f'{base}/{tracker}/search'

        # ── open issue count ──────────────────────────────────────────────
        try:
            r = self._get_sf(tickets, limit=1, q='!status:closed*')
            snap.open_issue_count = r.json().get('count', 0)
        except Exception as exc:
            snap.errors.append(exc)

        # ── closed issue count ────────────────────────────────────────────
        try:
            r = self._get_sf(tickets, limit=1, q='status:closed*')
            snap.closed_issue_count = r.json().get('count', 0)
        except Exception as exc:
            snap.errors.append(exc)

        # ── last issue submitted ──────────────────────────────────────────
        try:
            r = self._get_sf(tickets, limit=1, q='*:*', sort='created_date_dt desc')
            items = r.json().get('tickets', [])
            snap.last_issue_submitted_at = (
                self._parse_dt(items[0].get('created_date')) if items else None
            )
        except Exception as exc:
            snap.errors.append(exc)

        # ── last issue closed ─────────────────────────────────────────────
        try:
            r = self._get_sf(tickets, limit=1, q='status:closed*', sort='mod_date_dt desc')
            items = r.json().get('tickets', [])
            snap.last_issue_closed_at = (
                self._parse_dt(items[0].get('mod_date')) if items else None
            )
        except Exception as exc:
            snap.errors.append(exc)

        # Note: star_count, open_pr_count and merged_pr_count don't exist on
        # SourceForge and remain at their SnapshotData defaults.
        return snap
