import io
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
import zipfile
from datetime import UTC, datetime
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase, override_settings

from dbdb.core.models import CitationUrl, RepositoryInfo
from dbdb.core.utils.repositories import sourceforge
from dbdb.core.utils.repositories.sourceforge import (
    NoSourceRepository, Source, SourceForgeCollector, check_source_url, safe_extract,
)
from dbdb.core.utils.repository import get_collector

PROJECT = 'https://sourceforge.net/projects/wutang/'


def _rss(*dates):
    items = ''.join(f'<item><title>x</title><pubDate>{d}</pubDate></item>' for d in dates)
    # The channel's own pubDate is when the feed was built, not a commit or release
    return (f'<?xml version="1.0"?><rss><channel><pubDate>Mon, 28 Dec 2026 10:00:00 -0000</pubDate>'
            f'{items}</channel></rss>').encode()


class FakeResponse:
    def __init__(self, json=None, content=b'', text=''):
        self._json, self.content, self.text = json, content, text

    def json(self):
        return self._json


def _fake_get(routes):
    """A RepoCollector._get replacement serving {url: FakeResponse}; unknown URLs raise."""
    def get(url, **params):
        if url not in routes:
            raise AssertionError(f"unexpected GET {url}")
        return routes[url]
    return get


# ==============================================
# URL checks and archive extraction
# ==============================================
class CheckSourceUrlTestCase(SimpleTestCase):

    def test_valid_urls(self):
        self.assertEqual(check_source_url('wutang', 'git', 'https://git.code.sf.net/p/wutang/code'), 'code')
        self.assertEqual(check_source_url('wutang', 'svn', 'https://svn.code.sf.net/p/wutang/svn/base/trunk'), 'svn')
        self.assertEqual(check_source_url('wutang', 'cvs', 'https://sourceforge.net/code-snapshots/cvs/w/wu/wutang.zip'), '')
        self.assertEqual(check_source_url('wutang', 'files', 'https://sourceforge.net/projects/wutang/rss?path=/'), '')

    def test_rejected_urls(self):
        cases = [
            ('git', 'https://git.code.sf.net/p/killabees/code'),           # another project
            ('git', 'http://git.code.sf.net/p/wutang/code'),               # not https
            ('git', 'https://github.com/wutang/code'),                     # not SourceForge
            ('git', '--upload-pack=touch /tmp/x'),                          # option injection
            ('svn', 'https://svn.code.sf.net/p/wutang/svn/../../killabees'),
            ('svn', 'https://git.code.sf.net/p/wutang/code'),              # wrong kind
            ('cvs', 'https://sourceforge.net/code-snapshots/cvs/k/ki/killabees.zip'),
            ('files', 'https://sourceforge.net/projects/killabees/rss?path=/'),
        ]
        for kind, url in cases:
            with self.subTest(url=url), self.assertRaises(ValueError):
                check_source_url('wutang', kind, url)
        with self.assertRaises(ValueError):
            check_source_url('wutang', 'hg', 'https://hg.code.sf.net/p/wutang/code')
        with self.assertRaises(ValueError):
            check_source_url('Wu Tang', 'git', 'https://git.code.sf.net/p/Wu Tang/code')


class SafeExtractTestCase(SimpleTestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.dest = os.path.join(self.tmp, 'out')
        os.makedirs(self.dest)

    def _zip(self, entries, links=()):
        path = os.path.join(self.tmp, 'a.zip')
        with zipfile.ZipFile(path, 'w') as zf:
            for name, data in entries:
                zf.writestr(name, data)
            for name, target in links:
                info = zipfile.ZipInfo(name)
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(info, target)
        return path

    def _extract(self, path, max_bytes=1000, max_files=10):
        safe_extract(path, self.dest, max_bytes=max_bytes, max_files=max_files)

    def test_extracts(self):
        self._extract(self._zip([('wutang/rza/file,v', b'x')]))
        self.assertTrue(os.path.isfile(os.path.join(self.dest, 'wutang', 'rza', 'file,v')))

    def test_rejects(self):
        cases = {
            'traversal': self._zip([('../evil', b'x')]),
            'absolute': self._zip([('/tmp/evil', b'x')]),
        }
        for label, path in cases.items():
            with self.subTest(label), self.assertRaisesRegex(ValueError, 'escapes'):
                self._extract(path)
        with self.assertRaisesRegex(ValueError, 'symbolic link'):
            self._extract(self._zip([], links=[('wutang/link', '/etc/passwd')]))
        with self.assertRaisesRegex(ValueError, 'bytes'):
            self._extract(self._zip([('big', b'x' * 2000)]))
        with self.assertRaisesRegex(ValueError, 'entries'):
            self._extract(self._zip([(f'f{i}', b'') for i in range(11)]))
        self.assertEqual(os.listdir(self.dest), [])


# ==============================================
# Choosing the source
# ==============================================
class DiscoverSourceTestCase(SimpleTestCase):

    API = 'https://sourceforge.net/rest/p/wutang'

    def _collector(self, tools, routes):
        collector = SourceForgeCollector()
        all_routes = {self.API: FakeResponse(json={'tools': tools})}
        all_routes.update(routes)
        collector._get = _fake_get(all_routes)
        return collector

    def _repo_routes(self, kind, mount, count, *dates):
        return {
            f'{self.API}/{mount}': FakeResponse(json={
                'commit_count': count, 'clone_url_https_anon': f'https://{kind}.code.sf.net/p/wutang/{mount}'}),
            f'https://sourceforge.net/p/wutang/{mount}/feed': FakeResponse(content=_rss(*dates)),
        }

    def test_newest_repository_wins_and_empty_ones_are_skipped(self):
        tools = [{'name': 'git', 'mount_point': 'tmp'}, {'name': 'svn', 'mount_point': 'svn'},
                 {'name': 'cvs', 'mount_point': 'cvs'}, {'name': 'wiki', 'mount_point': 'wiki'}]
        routes = {
            **self._repo_routes('git', 'tmp', None),                       # empty
            **self._repo_routes('svn', 'svn', 6869, 'Sun, 27 Dec 2026 19:54:06 -0000'),
            'https://svn.code.sf.net/p/wutang/svn/': FakeResponse(text='<a href="base/">base/</a><a href="odbc/">'),
            'https://svn.code.sf.net/p/wutang/svn/base/': FakeResponse(text='<a href="../">..</a><a href="trunk/">'),
            'https://svn.code.sf.net/p/wutang/svn/odbc/': FakeResponse(text='<a href="trunk/">'),
        }
        source = self._collector(tools, routes).discover_source('wutang')
        # 'base' is preferred over 'odbc' when several directories hold a trunk
        self.assertEqual(source, Source('svn', 'https://svn.code.sf.net/p/wutang/svn/base/trunk'))

    def test_git_newer_than_svn(self):
        tools = [{'name': 'svn', 'mount_point': 'svn'}, {'name': 'git', 'mount_point': 'code'}]
        routes = {
            **self._repo_routes('svn', 'svn', 900, 'Mon, 01 Jan 2018 00:00:00 -0000'),
            **self._repo_routes('git', 'code', None, 'Tue, 01 Jan 2019 00:00:00 -0000'),
        }
        source = self._collector(tools, routes).discover_source('wutang')
        self.assertEqual(source, Source('git', 'https://git.code.sf.net/p/wutang/code'))

    def test_svn_root_trunk(self):
        tools = [{'name': 'svn', 'mount_point': 'code'}]
        routes = {
            **self._repo_routes('svn', 'code', 10, 'Mon, 01 Jan 2018 00:00:00 -0000'),
            'https://svn.code.sf.net/p/wutang/code/': FakeResponse(text='<a href="branches/"><a href="trunk/">'),
        }
        source = self._collector(tools, routes).discover_source('wutang')
        self.assertEqual(source.url, 'https://svn.code.sf.net/p/wutang/code/trunk')

    def test_cvs_then_files_then_nothing(self):
        cvs = self._collector([{'name': 'cvs', 'mount_point': 'cvs'}], {})
        self.assertEqual(cvs.discover_source('wutang'),
                         Source('cvs', 'https://sourceforge.net/code-snapshots/cvs/w/wu/wutang.zip'))

        feed = 'https://sourceforge.net/projects/wutang/rss?path=/'
        files = self._collector([], {feed: FakeResponse(content=_rss('Tue, 31 May 2011 08:19:09 -0000'))})
        self.assertEqual(files.discover_source('wutang'), Source('files', feed))
        self.assertEqual(files.latest_release('wutang'), datetime(2011, 5, 31, 8, 19, 9, tzinfo=UTC))

        nothing = self._collector([], {feed: FakeResponse(content=_rss())})
        with self.assertRaisesRegex(ValueError, 'no source repository'):
            nothing.discover_source('wutang')

    def test_unsafe_tool_urls_are_skipped(self):
        tools = [{'name': 'git', 'mount_point': 'code'}, {'name': 'git', 'mount_point': '../x'}]
        routes = {
            f'{self.API}/code': FakeResponse(json={'clone_url_https_anon': 'https://evil.example/wutang.git'}),
            'https://sourceforge.net/projects/wutang/rss?path=/': FakeResponse(content=_rss()),
        }
        with self.assertRaises(ValueError):
            self._collector(tools, routes).discover_source('wutang')

    def test_issue_tracker(self):
        tools = [{'name': 'tickets', 'mount_point': 'patches'}, {'name': 'tickets', 'mount_point': 'bugs'}]
        self.assertEqual(SourceForgeCollector._issue_tracker({'tools': tools}), 'bugs')
        self.assertEqual(SourceForgeCollector._issue_tracker({'tools': tools[:1]}), 'patches')
        self.assertIsNone(SourceForgeCollector._issue_tracker({'tools': []}))

    def test_release_only_metadata_and_issues(self):
        calls = []

        def get(url, **params):
            calls.append((url, params))
            if url == self.API:
                return FakeResponse(json={'tools': [{'name': 'tickets', 'mount_point': 'bugs'}]})
            if params.get('sort'):
                return FakeResponse(json={'tickets': [
                    {'created_date': '2026-12-16 16:09:23.640000', 'mod_date': '2026-12-17 18:11:31.467000'}]})
            return FakeResponse(json={'count': 345 if params['q'].startswith('!') else 1415})

        collector = SourceForgeCollector()
        collector._get = get
        release = datetime(2011, 5, 31, tzinfo=UTC)
        with mock.patch.object(SourceForgeCollector, 'source_for', return_value=Source('files', 'x')), \
                mock.patch.object(SourceForgeCollector, 'latest_release', return_value=release):
            snap = collector.get_metadata(PROJECT)
        self.assertEqual(snap.errors, [])
        self.assertEqual(snap.last_commit_timestamp, release)
        self.assertIsNone(snap.commit_count)
        # The search endpoint (the plain list ignores q), matching every closed-* status
        self.assertEqual((snap.open_issue_count, snap.closed_issue_count), (345, 1415))
        self.assertTrue(all(url == f'{self.API}/bugs/search' for url, _ in calls[1:]))
        self.assertEqual(calls[2][1]['q'], 'status:closed*')
        # SourceForge timestamps carry no zone: they are UTC
        self.assertEqual(snap.last_issue_closed_at, datetime(2026, 12, 17, 18, 11, 31, 467000, tzinfo=UTC))


class StoredSourceTestCase(TestCase):

    def setUp(self):
        self.citation = CitationUrl.objects.create(url=PROJECT)
        self.info = RepositoryInfo.objects.create(sourcerepo_url=self.citation)

    def test_discovered_source_is_stored_then_reused(self):
        collector = get_collector(self.citation)
        self.assertIs(collector.repo_info.pk, self.info.pk)
        found = Source('cvs', 'https://sourceforge.net/code-snapshots/cvs/w/wu/wutang.zip')
        with mock.patch.object(SourceForgeCollector, 'discover_source', return_value=found) as discover:
            self.assertEqual(collector.source_for(PROJECT), found)
            self.info.refresh_from_db()
            self.assertEqual((self.info.source_kind, self.info.source_url), (found.kind, found.url))
            self.assertEqual(get_collector(self.citation).source_for(PROJECT), found)
        discover.assert_called_once_with('wutang')

    def test_files_projects_have_nothing_to_clone(self):
        self.info.source_kind = 'files'
        self.info.source_url = 'https://sourceforge.net/projects/wutang/rss?path=/'
        self.info.save()
        with self.assertRaises(NoSourceRepository):
            get_collector(self.citation).clone_url(PROJECT)

    def test_clean(self):
        self.info.source_kind = 'git'
        with self.assertRaisesRegex(ValidationError, 'both'):
            self.info.clean()
        self.info.source_url = 'https://git.code.sf.net/p/killabees/code'
        with self.assertRaises(ValidationError) as ctx:
            self.info.clean()
        self.assertIn('source_url', ctx.exception.message_dict)
        self.info.source_url = 'https://git.code.sf.net/p/wutang/code'
        self.info.clean()

        other = RepositoryInfo(sourcerepo_url=CitationUrl.objects.create(url='https://github.com/wutang/rza'),
                               source_kind='git', source_url='https://git.code.sf.net/p/wutang/code')
        with self.assertRaises(ValidationError) as ctx:
            other.clean()
        self.assertIn('source_kind', ctx.exception.message_dict)


# ==============================================
# Converting SVN and CVS to git (needs the tools from scripts/install_packages.sh)
# ==============================================
_RCS_FILE = b"""head\t1.2;
access;
symbols;
locks; strict;
comment\t@# @;


1.2
date\t2004.05.05.06.00.14;\tauthor ghostface;\tstate Exp;
branches;
next\t1.1;

1.1
date\t2003.01.01.00.00.00;\tauthor raekwon;\tstate Exp;
branches;
next\t;


desc
@@


1.2
log
@Second verse
@
text
@hello
world
@


1.1
log
@First verse
@
text
@d2 1
@
"""


class ConverterTestCase(SimpleTestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        clones = os.path.join(self.tmp, 'clones')
        os.makedirs(clones)
        override = override_settings(DBDB_SOURCEREPO_DIRECTORY=clones)
        override.enable()
        self.addCleanup(override.disable)
        self.repo_dir = os.path.join(clones, 'sourceforge.net', 'wutang')

    def _log(self, repo_dir):
        out = subprocess.run(['git', 'log', '--format=%an <%ae>|%s', 'master'], cwd=repo_dir,
                             capture_output=True, text=True, check=True).stdout
        return out.splitlines()

    @unittest.skipUnless(shutil.which('cvs-fast-export'), 'cvs-fast-export is not installed')
    def test_cvs_archive(self):
        archive = os.path.join(self.tmp, 'wutang.zip')
        with zipfile.ZipFile(archive, 'w') as zf:
            zf.writestr('wutang/shaolin/verse.txt,v', _RCS_FILE)
            zf.writestr('wutang/staten/Attic/old.txt,v', _RCS_FILE)   # a deleted file
            zf.writestr('wutang/CVSROOT/config,v', _RCS_FILE.replace(b'Second verse', b'Server config'))
        source = Source('cvs', sourceforge.cvs_archive_url('wutang'))
        collector = SourceForgeCollector()
        collector._source, collector._shortname = source, 'wutang'
        head = mock.Mock(headers={'Last-Modified': 'Thu, 15 May 2025 09:49:42 GMT'})
        with mock.patch.object(collector.session, 'head', return_value=head), \
                mock.patch.object(collector, '_download', side_effect=lambda url, path: shutil.copy(archive, path)) as dl:
            collector.clone_url(PROJECT)
            self.assertEqual(self._log(self.repo_dir), [
                'ghostface <ghostface@users.sourceforge.net>|Second verse',
                'raekwon <raekwon@users.sourceforge.net>|First verse',
            ])
            with open(os.path.join(self.repo_dir, 'shaolin', 'verse.txt')) as fh:
                self.assertEqual(fh.read(), 'hello\nworld\n')
            self.assertFalse(os.path.exists(os.path.join(self.repo_dir, 'CVSROOT')))
            # Unchanged archive: not downloaded again
            SourceForgeCollector.clone_url(collector, PROJECT)
            self.assertEqual(dl.call_count, 1)

        snap = sourceforge.SnapshotData()
        collector._fill_from_repo(snap)
        self.assertEqual((snap.commit_count, snap.branch_default_name), (2, 'master'))
        self.assertEqual(snap.last_commit_timestamp, datetime(2004, 5, 5, 6, 0, 14, tzinfo=UTC))
        with self.assertRaises(NotImplementedError):
            collector.get_commit_url('master', snap.last_commit_hash)

    @unittest.skipUnless(shutil.which('svnadmin') and shutil.which('svn')
                         and subprocess.run(['git', 'svn', '--version'], capture_output=True).returncode == 0,
                         'git-svn / subversion are not installed')
    def test_svn_trunk(self):
        server = os.path.join(self.tmp, 'svnrepo')
        subprocess.run(['svnadmin', 'create', server], check=True)
        url = f'file://{server}'
        work = os.path.join(self.tmp, 'work')

        def svn(*args, cwd=None):
            subprocess.run(['svn', '--non-interactive', '--username', 'rza', *args], cwd=cwd, check=True,
                           capture_output=True)

        svn('mkdir', '-m', 'Layout', f'{url}/trunk', f'{url}/branches')
        svn('checkout', f'{url}/trunk', work)
        with open(os.path.join(work, 'verse.txt'), 'w') as fh:
            fh.write('Protect ya neck\n')
        svn('add', 'verse.txt', cwd=work)
        svn('commit', '-m', 'First verse', cwd=work)

        collector = SourceForgeCollector()
        collector._build_svn(f'{url}/trunk', self.repo_dir, pull=True, resume=False)
        self.assertEqual(self._log(self.repo_dir)[0], 'rza <rza@users.sourceforge.net>|First verse')

        # Later runs fetch only the new revisions
        with open(os.path.join(work, 'verse.txt'), 'a') as fh:
            fh.write('Bring da ruckus\n')
        svn('commit', '-m', 'Second verse', cwd=work)
        collector._build_svn(f'{url}/trunk', self.repo_dir, pull=True, resume=True)
        # (r1 created trunk, so it is a trunk commit too)
        self.assertEqual([line.split('|')[1] for line in self._log(self.repo_dir)],
                         ['Second verse', 'First verse', 'Layout'])

        # Commit links point at SourceForge's revision page
        import git as gitpkg
        collector._repo = gitpkg.Repo(self.repo_dir)
        collector._source = Source('svn', 'https://svn.code.sf.net/p/wutang/svn/trunk')
        collector._shortname = 'wutang'
        self.assertEqual(collector.get_commit_url('master', collector._repo.head.commit.hexsha),
                         'https://sourceforge.net/p/wutang/svn/3/')
