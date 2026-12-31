"""Git activity: collection, classification, charts, factbox, activity page and browse."""
import io
import json
import shutil
import tempfile
from datetime import UTC, date, datetime, timedelta

import git
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.template import Context, Template
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from dbdb.core.models import (
    Attribute, AttributeOption, CitationUrl, CommitRule, RepositoryActivity, RepositoryInfo, RepositorySnapshot,
    System, SystemVersion,
)
from dbdb.core.utils.charts import Series, build_chart
from dbdb.core.utils.repositories import activity
from dbdb.core.utils.repositories.rules import CommitRules, agent_rule_specs
from dbdb.core.tests.test_commit_rules import in_memory_rules

Level = RepositoryInfo.ActivityLevel
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)   # a Wednesday
THIS_WEEK = date(2026, 12, 13)                     # its Sunday


def _git_repo(commits, branch='main'):
    """A temporary git repo with one empty commit per (datetime, name, email[, message]), oldest first."""
    path = tempfile.mkdtemp()
    repo = git.Repo.init(path, initial_branch=branch)
    for i, (when, name, email, *message) in enumerate(commits):
        stamp = f'@{int(when.timestamp())} +0000'
        with repo.git.custom_environment(
                GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email, GIT_AUTHOR_DATE=stamp,
                GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email, GIT_COMMITTER_DATE=stamp):
            repo.git.commit('--allow-empty', '-m', message[0] if message else f'commit {i}')
    return repo


def _add_commit(repo, when, name='RZA', email='rza@wu.example'):
    stamp = f'@{int(when.timestamp())} +0000'
    with repo.git.custom_environment(
            GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email, GIT_AUTHOR_DATE=stamp,
            GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email, GIT_COMMITTER_DATE=stamp):
        repo.git.commit('--allow-empty', '-m', 'more')


def _repo_info(name, weekly=None, authors=1, enabled=True, archived=False, collected=True):
    """A RepositoryInfo with RepositoryActivity rows from {weeks_ago: commits} (relative to THIS_WEEK)."""
    citation = CitationUrl.objects.create(url=f'https://github.com/wu-tang/{name}')
    info = RepositoryInfo.objects.create(
        sourcerepo_url=citation, enabled=enabled,
        activity_updated=NOW if collected else None,
        authors_last_year=authors, commits_last_year=sum((weekly or {}).values()),
        commits_last_90d=0,
    )
    for ago, commits in (weekly or {}).items():
        RepositoryActivity.objects.create(
            repo=info, week=THIS_WEEK - timedelta(weeks=ago), commits=commits, authors=min(commits, authors))
    if archived:
        snap = RepositorySnapshot.objects.create(repo=info, archival_timestamp=NOW - timedelta(days=30))
        info.current = snap
        info.save(update_fields=['current'])
    return info


# ==============================================
# Pure helpers
# ==============================================
class WeekTestCase(SimpleTestCase):

    def test_week_starts_on_sunday(self):
        self.assertEqual(activity.week_start(date(2026, 12, 13)), date(2026, 12, 13))  # Sunday
        self.assertEqual(activity.week_start(date(2026, 12, 19)), date(2026, 12, 13))  # Saturday
        self.assertEqual(activity.week_start(date(2026, 12, 14)), date(2026, 12, 13))  # Monday

    def test_saturday_midnight_boundary_in_utc(self):
        sat = datetime(2026, 12, 19, 23, 59, 59, tzinfo=UTC)
        sun = datetime(2026, 12, 20, 0, 0, 0, tzinfo=UTC)
        self.assertEqual(activity.week_start(sat), date(2026, 12, 13))
        self.assertEqual(activity.week_start(sun), date(2026, 12, 20))

    def test_other_timezones_are_converted_to_utc(self):
        # Saturday 20:00 in New York is Sunday 01:00 UTC
        from zoneinfo import ZoneInfo
        ny = datetime(2026, 12, 19, 20, 0, tzinfo=ZoneInfo('America/New_York'))
        self.assertEqual(activity.week_start(ny), date(2026, 12, 20))

    def test_fill_weeks_zero_fills_gaps(self):
        rows = {date(2026, 11, 29): 3, date(2026, 12, 13): 5}
        self.assertEqual(activity.fill_weeks(rows, date(2026, 11, 29), date(2026, 12, 13)),
                         [(date(2026, 11, 29), 3), (date(2026, 12, 6), 0), (date(2026, 12, 13), 5)])

    def test_ordinal(self):
        for n, text in ((1, '1st'), (2, '2nd'), (3, '3rd'), (4, '4th'), (11, '11th'), (12, '12th'),
                        (13, '13th'), (21, '21st'), (22, '22nd'), (84, '84th'), (100, '100th'), (112, '112th')):
            self.assertEqual(activity.ordinal(n), text)


class ParseGitLogTestCase(SimpleTestCase):
    WEEK = date(2026, 12, 13)

    def _record(self, when, name, email, message='Fix the 36 chambers'):
        return f'{"a" * 40}\x1f{int(when.timestamp())}\x1f{name}\x1f{email}\x1f{message}\n\x1e\n'

    def test_buckets_commits_and_distinct_authors_by_week(self):
        out = ''.join([
            self._record(datetime(2026, 12, 14, tzinfo=UTC), 'RZA', 'rza@wu.example'),
            self._record(datetime(2026, 12, 15, tzinfo=UTC), 'RZA', 'RZA@wu.example'),   # same author, other case
            self._record(datetime(2026, 12, 16, tzinfo=UTC), 'GZA', 'gza@wu.example',
                         'Multi-line\n\nbody with a \x1f-free\nparagraph'),
            self._record(datetime(2026, 12, 7, tzinfo=UTC), 'GZA', 'gza@wu.example'),
            'not a commit record\x1e',
        ])
        parsed = activity.parse_git_log(out, in_memory_rules())
        self.assertEqual(parsed.commits, {self.WEEK: 3, date(2026, 12, 6): 1})
        self.assertEqual(len(parsed.authors[self.WEEK]), 2)

    def test_bots_are_counted_apart_but_noreply_humans_are_not_bots(self):
        when = datetime(2026, 12, 14, tzinfo=UTC)
        out = ''.join([
            self._record(when, 'dependabot[bot]', '49699333+dependabot[bot]@users.noreply.github.com'),
            self._record(when, 'Renovate Bot', 'bot@renovateapp.com'),
            self._record(when, 'github-actions', 'actions@github.com'),
            self._record(when, 'Method Man', '12345+methodman@users.noreply.github.com'),
        ])
        parsed = activity.parse_git_log(out, in_memory_rules())
        self.assertEqual(parsed.bots, 3)
        self.assertEqual(parsed.commits[self.WEEK], 4)      # every commit is kept...
        self.assertEqual(parsed.bot[self.WEEK], 3)
        self.assertEqual(len(parsed.authors[self.WEEK]), 1)  # ...but bots are not authors
        self.assertEqual(len(parsed.since(when)), 1)         # nor counted in the totals

    def test_coding_agent_commits_from_trailers_and_authors(self):
        when = datetime(2026, 12, 14, tzinfo=UTC)
        out = ''.join([
            self._record(when, 'RZA', 'rza@wu.example',
                         'Add Shaolin index\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>'),
            self._record(when, 'claude[bot]', '209825114+claude[bot]@users.noreply.github.com'),  # agent, not bot
            self._record(when, 'GZA', 'gza@wu.example', 'Fix\n\nCo-authored-by: Claude Devarenne <claude.d@gmail.com>'),
            self._record(when, 'Raekwon', 'rae@wu.example', 'Fix\n\nSigned-off-by: Claude <noreply@anthropic.com>'),
        ])
        parsed = activity.parse_git_log(out, in_memory_rules(agents=[('claude', 'Claude')]))
        self.assertEqual(parsed.agent[self.WEEK], 2)
        self.assertEqual(parsed.bot[self.WEEK], 0)
        self.assertEqual(parsed.commits[self.WEEK], 4)
        self.assertEqual(len(parsed.authors[self.WEEK]), 4)   # agent commits keep their authors


class ScoreTestCase(SimpleTestCase):

    def test_recency_decay_with_13_week_half_life(self):
        this_week = {THIS_WEEK: 100}
        half_year = {THIS_WEEK - timedelta(weeks=13): 100}
        self.assertAlmostEqual(activity.activity_score(this_week, 1, THIS_WEEK), 100)
        self.assertAlmostEqual(activity.activity_score(half_year, 1, THIS_WEEK), 50)

    def test_weeks_outside_the_window_do_not_count(self):
        old = {THIS_WEEK - timedelta(weeks=52): 1000}
        self.assertEqual(activity.activity_score(old, 5, THIS_WEEK), 0)

    def test_authors_scale_by_square_root(self):
        weekly = {THIS_WEEK: 100}
        self.assertAlmostEqual(activity.activity_score(weekly, 4, THIS_WEEK), 200)
        self.assertEqual(activity.activity_score(weekly, 0, THIS_WEEK), 0)

    @override_settings(REPO_ACTIVITY_AUTHOR_EXPONENT=0, REPO_ACTIVITY_HALF_LIFE_WEEKS=1)
    def test_settings_change_exponent_and_half_life(self):
        weekly = {THIS_WEEK - timedelta(weeks=2): 100}
        self.assertAlmostEqual(activity.activity_score(weekly, 9, THIS_WEEK), 25)

    def test_mid_rank_percentiles_share_ties(self):
        pct = activity.percentiles({'a': 0, 'b': 0, 'c': 5, 'd': 10})
        self.assertEqual(pct, {'a': 25, 'b': 25, 'c': 62, 'd': 88})
        self.assertEqual(activity.percentiles({}), {})
        self.assertEqual(activity.percentiles({'solo': 3}), {'solo': 50})

    def test_level_boundaries(self):
        self.assertEqual(activity.level_for(39, True), Level.LOW)
        self.assertEqual(activity.level_for(40, True), Level.MEDIUM)
        self.assertEqual(activity.level_for(74, True), Level.MEDIUM)
        self.assertEqual(activity.level_for(75, True), Level.HIGH)
        self.assertEqual(activity.level_for(100, False), Level.INACTIVE)

    @override_settings(REPO_ACTIVITY_HIGH_PERCENTILE=90, REPO_ACTIVITY_MEDIUM_PERCENTILE=10)
    def test_cutoffs_come_from_settings(self):
        self.assertEqual(activity.level_for(89, True), Level.MEDIUM)
        self.assertEqual(activity.level_for(9, True), Level.LOW)

    def test_snapshot_deltas_spread_and_clamp(self):
        class Snap:
            def __init__(self, created, merged):
                self.created, self.merged_pr_count = created, merged
        snaps = [Snap(datetime(2026, 11, 20, tzinfo=UTC), 0),    # unknown baseline: no 10-PR spike
                 Snap(datetime(2026, 11, 30, tzinfo=UTC), 10),   # week of Nov 29
                 Snap(datetime(2026, 12, 14, tzinfo=UTC), 16),   # two weeks later: +6 over 2 weeks
                 Snap(datetime(2026, 12, 15, tzinfo=UTC), 12),   # same week, went down: 0
                 Snap(datetime(2026, 12, 21, tzinfo=UTC), None)]  # missing values are skipped
        self.assertEqual(activity.snapshot_deltas(snaps, 'merged_pr_count'),
                         {date(2026, 12, 6): 3, date(2026, 12, 13): 3})


class SettingsCheckTestCase(SimpleTestCase):

    def test_defaults_are_valid(self):
        self.assertEqual(activity.settings_problems(), [])
        self.assertEqual(activity.check_settings(), [])

    @override_settings(REPO_ACTIVITY_TREND_WEEKS=27)
    def test_trend_must_fit_in_sparkline(self):
        self.assertIn('REPO_ACTIVITY_TREND_WEEKS', activity.settings_problems()[0])

    @override_settings(REPO_ACTIVITY_MEDIUM_PERCENTILE=80, REPO_ACTIVITY_HIGH_PERCENTILE=75,
                       REPO_ACTIVITY_HALF_LIFE_WEEKS=0, REPO_ACTIVITY_INACTIVE_WEEKS=60)
    def test_bad_values_warn(self):
        warnings = activity.check_settings()
        self.assertEqual(len(warnings), 3)
        self.assertTrue(all(w.id == 'core.W001' for w in warnings))
        self.assertIn('MEDIUM < HIGH', warnings[0].msg)


class TrendTestCase(SimpleTestCase):

    def _weeks(self, counts):
        return [(THIS_WEEK - timedelta(weeks=len(counts) - 1 - i), c) for i, c in enumerate(counts)]

    def test_up_down_flat(self):
        from dbdb.core.views.activity import activity_trend
        # 13 complete weeks of 1, then 13 of 2
        up = activity_trend(self._weeks([1] * 13 + [2] * 13))
        self.assertEqual(up, (1, 'Up from 13 commits in the previous 13 weeks to 26 in the last 13 complete weeks'))
        self.assertEqual(activity_trend(self._weeks([99] + [2] * 13 + [1] * 13))[0], -1)
        self.assertEqual(activity_trend(self._weeks([1] * 26)), (0, ''))
        self.assertEqual(activity_trend(self._weeks([1] * 10)), (0, ''))

    @override_settings(REPO_ACTIVITY_TREND_WEEKS=2)
    def test_trend_weeks_from_settings(self):
        from dbdb.core.views.activity import activity_trend
        self.assertEqual(activity_trend(self._weeks([9, 9, 1, 1, 3, 4])),
                         (1, 'Up from 2 commits in the previous 2 weeks to 7 in the last 2 complete weeks'))


class ChartSpecTestCase(SimpleTestCase):

    def test_build_chart(self):
        chart = build_chart('ghost', 'bar', 'Commits', [date(2026, 12, 6), date(2026, 12, 13)],
                            [Series('Commits', [1, 2]), Series('Authors', [1, 1], kind='line'),
                             Series('PRs', [0.333, 1], slot=3)], x_format='week')
        self.assertEqual(chart['data_id'], 'chart-ghost-data')
        self.assertEqual(chart['config']['labels'], ['2026-12-06', '2026-12-13'])
        self.assertEqual([s['slot'] for s in chart['series']], [1, 2, 3])
        self.assertEqual([s['kind'] for s in chart['series']], ['bar', 'line', 'bar'])
        self.assertEqual(chart['rows'][0], ('2026-12-06', [1, 1, 0.33]))
        # Pages never choose colors
        self.assertNotIn('color', json.dumps(chart['config']))

    def test_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            build_chart('x', 'pie', 'T', [1], [Series('A', [1])])
        with self.assertRaises(ValueError):
            build_chart('x', 'bar', 'T', [1, 2], [Series('A', [1])])


class SparklineTestCase(SimpleTestCase):

    def test_renders_bars_with_gaps(self):
        weeks = [(date(2026, 11, 29), 4), (date(2026, 12, 6), 0), (date(2026, 12, 13), 1)]
        html = Template('{% load activity %}{% activity_sparkline weeks url="/db/rza/activity" %}').render(
            Context({'weeks': weeks}))
        self.assertEqual(html.count('<rect '), 2)               # no bar for the empty week
        self.assertIn('x="0" y="0" width="2" height="16"', html)  # busiest week is full height
        self.assertIn('x="6" y="12" width="2" height="4"', html)  # 1/4 of the peak
        self.assertIn('5 commits in the last 3 weeks', html)
        self.assertIn('Week of Nov 29, 2026: 4 commits', html)
        self.assertIn('href="/db/rza/activity"', html)
        self.assertNotIn('style=', html)

    def test_empty(self):
        html = Template('{% load activity %}{% activity_sparkline weeks %}').render(Context({'weeks': []}))
        self.assertEqual(html.strip(), '')


# ==============================================
# Collection from a real git repository
# ==============================================
class CollectActivityTestCase(TestCase):

    def setUp(self):
        self.info = RepositoryInfo.objects.create(
            sourcerepo_url=CitationUrl.objects.create(url='https://github.com/wu-tang/36-chambers'))
        self.repos = []

    def tearDown(self):
        for repo in self.repos:
            shutil.rmtree(repo.working_dir, ignore_errors=True)

    def _repo(self, commits, branch='main'):
        repo = _git_repo(commits, branch)
        self.repos.append(repo)
        return repo

    def _weeks(self):
        return dict(self.info.activity.values_list('week', 'commits'))

    def _bots(self):
        return sum(self.info.activity.values_list('bot_commits', flat=True))

    def test_full_then_incremental_does_not_double_count(self):
        repo = self._repo([
            (NOW - timedelta(weeks=200), 'Old Dirty Bastard', 'odb@wu.example'),   # before the backfill
            (NOW - timedelta(days=100), 'GZA', 'gza@wu.example'),
            (NOW - timedelta(days=10), 'RZA', 'rza@wu.example'),
            (NOW - timedelta(days=9), 'RZA', 'rza@wu.example'),
            (NOW - timedelta(days=1), 'dependabot[bot]', 'bot@users.noreply.github.com'),
        ])
        result = activity.collect_activity(self.info, repo, 'main', now=NOW, backfill_weeks=104)
        self.assertTrue(result.full)
        # The bot commit is stored (as a bot commit) but kept out of the totals
        self.assertEqual(sum(self._weeks().values()), 4)
        self.assertEqual(self._bots(), 1)
        self.assertEqual(result.bots, 1)
        self.info.refresh_from_db()
        self.assertEqual((self.info.commits_last_90d, self.info.commits_last_year, self.info.authors_last_year),
                         (2, 3, 2))
        self.assertEqual(self.info.agent_commits_last_year, 0)
        self.assertEqual(self.info.activity_branch, 'main')
        self.assertEqual(self.info.activity_rules_hash, CommitRules.load().fingerprint)

        # A week later, one new commit: only recent weeks are rewritten
        later = NOW + timedelta(weeks=1)
        _add_commit(repo, later - timedelta(hours=1))
        result = activity.collect_activity(self.info, repo, 'main', now=later)
        self.assertFalse(result.full)
        self.assertEqual(sum(self._weeks().values()), 5)
        # Days 10 and 9 before NOW share a week, so 4 weeks hold the 5 commits
        self.assertEqual(RepositoryActivity.objects.filter(repo=self.info).count(), 4)

        # Running again changes nothing
        activity.collect_activity(self.info, repo, 'main', now=later)
        self.assertEqual(sum(self._weeks().values()), 5)
        self.assertEqual(self._bots(), 1)

    def test_agent_commits_are_split_out(self):
        agent_attr = Attribute.objects.create(slug='agent', name='Coding Agents')
        claude = AttributeOption.objects.create(attribute=agent_attr, slug='claude', name='Claude')
        for spec in agent_rule_specs('claude', 'Claude'):
            CommitRule.objects.create(agent=claude, **spec)
        repo = self._repo([
            (NOW - timedelta(days=3), 'RZA', 'rza@wu.example',
             'Add the index\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>'),
            (NOW - timedelta(days=2), 'GZA', 'gza@wu.example', 'Fix it by hand'),
            (NOW - timedelta(days=1), 'dependabot[bot]', 'bot@users.noreply.github.com', 'Bump wu'),
        ])
        result = activity.collect_activity(self.info, repo, 'main', now=NOW)
        row = self.info.activity.get()
        self.assertEqual((row.commits, row.agent_commits, row.bot_commits, row.other_commits), (3, 1, 1, 1))
        self.assertEqual((result.commits_last_year, result.agent_commits_last_year, result.bots), (2, 1, 1))

    def test_rule_change_rebuilds_from_scratch(self):
        repo = self._repo([(NOW - timedelta(days=3), 'Cappadonna', 'cappa@wu.example')])
        activity.collect_activity(self.info, repo, 'main', now=NOW)
        self.assertEqual(self._bots(), 0)
        RepositoryActivity.objects.create(repo=self.info, week=THIS_WEEK - timedelta(weeks=50), commits=99)
        # Same branch and no new commits, but a new bot rule: every week is re-read
        CommitRule.objects.create(kind=CommitRule.Kind.BOT, target=CommitRule.Target.AUTHOR_NAME,
                                  pattern='cappadonna')
        result = activity.collect_activity(self.info, repo, 'main', now=NOW)
        self.assertTrue(result.full)
        self.assertEqual(self._weeks(), {THIS_WEEK: 1})
        self.assertEqual(self._bots(), 1)
        # Unchanged rules: back to incremental
        self.assertFalse(activity.collect_activity(self.info, repo, 'main', now=NOW).full)

    def test_branch_change_rebuilds_from_scratch(self):
        repo = self._repo([(NOW - timedelta(days=3), 'RZA', 'rza@wu.example')], branch='master')
        activity.collect_activity(self.info, repo, 'master', now=NOW)
        RepositoryActivity.objects.create(repo=self.info, week=THIS_WEEK - timedelta(weeks=50), commits=99)
        repo.git.branch('-m', 'master', 'main')
        result = activity.collect_activity(self.info, repo, 'main', now=NOW)
        self.assertTrue(result.full)
        self.assertEqual(self._weeks(), {THIS_WEEK: 1})   # the stale row is gone

    def test_unknown_branch_falls_back_to_head(self):
        repo = self._repo([(NOW - timedelta(days=3), 'RZA', 'rza@wu.example')])
        self.assertEqual(activity.resolve_default_branch(repo, 'no-such-branch'), 'HEAD')
        activity.collect_activity(self.info, repo, None, now=NOW)
        self.info.refresh_from_db()
        self.assertEqual(self.info.activity_branch, 'HEAD')


# ==============================================
# Classification
# ==============================================
# Pinned below the 52-week default so 'ironman' (30 weeks quiet) is Inactive yet still scored
@override_settings(REPO_ACTIVITY_MIN_REPOS=3, REPO_ACTIVITY_INACTIVE_WEEKS=26)
class ClassifyTestCase(TestCase):

    def setUp(self):
        self.repos = {
            'cuban-linx': _repo_info('cuban-linx', {0: 100}, authors=10),          # 316
            'liquid-swords': _repo_info('liquid-swords', {0: 10}, authors=2),      # 14
            'tical': _repo_info('tical', {0: 1}, authors=1),                       # 1
            'ironman': _repo_info('ironman', {30: 500}, authors=20),               # ~451, but 30 weeks quiet
            'bobby-digital': _repo_info('bobby-digital', {0: 50}, authors=5, archived=True),  # 112
            'beneath-the-surface': _repo_info('beneath-the-surface', {0: 99}, authors=9, enabled=False),
            'tical-2000': _repo_info('tical-2000', collected=False),
        }

    def _levels(self):
        return {name: RepositoryInfo.objects.get(pk=r.pk) for name, r in self.repos.items()}

    def test_levels_and_percentiles(self):
        tally = activity.classify_all(now=NOW)
        r = self._levels()
        self.assertEqual({k: v.activity_percentile for k, v in r.items() if v.activity_percentile is not None},
                         {'tical': 10, 'liquid-swords': 30, 'bobby-digital': 50, 'cuban-linx': 70, 'ironman': 90})
        self.assertEqual(r['cuban-linx'].activity_level, Level.MEDIUM)
        self.assertEqual(r['tical'].activity_level, Level.LOW)
        # Inactive beats a high percentile; archived is always Inactive
        self.assertEqual(r['ironman'].activity_level, Level.INACTIVE)
        self.assertEqual(r['bobby-digital'].activity_level, Level.INACTIVE)
        # Disabled or never-collected repos are not classified
        self.assertIsNone(r['beneath-the-surface'].activity_level)
        self.assertIsNone(r['tical-2000'].activity_level)
        self.assertEqual(tally, {Level.INACTIVE: 2, Level.LOW: 2, Level.MEDIUM: 1, None: 2})

    @override_settings(REPO_ACTIVITY_HIGH_PERCENTILE=70, REPO_ACTIVITY_INACTIVE_WEEKS=31)
    def test_settings_change_levels(self):
        activity.classify_all(now=NOW)
        r = self._levels()
        self.assertEqual(r['cuban-linx'].activity_level, Level.HIGH)
        self.assertEqual(r['ironman'].activity_level, Level.HIGH)

    @override_settings(REPO_ACTIVITY_MIN_REPOS=50)
    def test_too_few_repos_assigns_no_levels(self):
        activity.classify_all(now=NOW)
        self.assertFalse(RepositoryInfo.objects.filter(activity_level__isnull=False).exists())

    @override_settings(REPO_ACTIVITY_MEDIUM_PERCENTILE=90)
    def test_bad_settings_refuse_to_classify(self):
        with self.assertRaises(ImproperlyConfigured):
            activity.classify_all(now=NOW)

    def test_classify_only_command(self):
        out = io.StringIO()
        call_command('collect_repo_info', '--classify-only', stdout=out)
        self.assertIn('Activity levels: High=', out.getvalue())
        self.assertTrue(RepositoryInfo.objects.filter(activity_level__isnull=False).exists())

    def test_titles(self):
        activity.classify_all(now=NOW)
        r = self._levels()
        self.assertEqual(activity.level_title(r['cuban-linx'], 5),
                         '70th percentile of 5 tracked repositories (100 commits by 10 authors in the last year)')
        self.assertEqual(activity.level_title(r['ironman'], 5),
                         'No commits in the last 26 weeks (90th percentile of 5 tracked repositories)')
        self.assertEqual(activity.level_title(r['bobby-digital'], 5, archived=True), 'Repository is archived')
        self.assertEqual(activity.level_title(r['tical-2000'], 5), '')


# ==============================================
# Pages
# ==============================================
@override_settings(REPO_ACTIVITY_MIN_REPOS=1, REPO_ACTIVITY_HIGH_PERCENTILE=50)
class ActivityPagesTestCase(TestCase):
    fixtures = ['adminuser.json', 'core_features.json', 'core_attributes.json', 'core_system.json']

    def setUp(self):
        admin = get_user_model().objects.get(username='admin')
        self.system = System.objects.create(name='Shaolin DB', slug='shaolin-db')
        now = timezone.now()
        this_week = activity.week_start(now)
        self.info = RepositoryInfo.objects.create(
            sourcerepo_url=CitationUrl.objects.create(url='https://github.com/wu-tang/shaolin'),
            activity_updated=now, activity_branch='main',
            commits_last_90d=7, commits_last_year=12, agent_commits_last_year=3, authors_last_year=3)
        for ago, commits in ((0, 5), (1, 2), (20, 5)):
            RepositoryActivity.objects.create(repo=self.info, week=this_week - timedelta(weeks=ago),
                                              commits=commits, authors=2)
        # Two weeks ago: 2 coding-agent commits and 1 bot commit, nothing else
        RepositoryActivity.objects.create(repo=self.info, week=this_week - timedelta(weeks=2),
                                          commits=3, agent_commits=2, bot_commits=1, authors=1)
        for days_ago, merged, closed, stars in ((21, 10, 4, 100), (7, 13, 6, 110)):
            snap = RepositorySnapshot.objects.create(
                repo=self.info, merged_pr_count=merged, closed_issue_count=closed,
                star_count=stars, commit_count=500, open_pr_count=2, open_issue_count=8,
                status=RepositorySnapshot.Status.VALID)
            RepositorySnapshot.objects.filter(pk=snap.pk).update(created=now - timedelta(days=days_ago))
        # A failed collection stores zeros; it must not show up as a spike
        bad = RepositorySnapshot.objects.create(repo=self.info, merged_pr_count=0, closed_issue_count=0,
                                                status=RepositorySnapshot.Status.FAILED)
        RepositorySnapshot.objects.filter(pk=bad.pk).update(created=now - timedelta(days=14))
        self.info.current = snap
        self.info.save()
        SystemVersion.objects.create(system=self.system, is_current=True, approved=True, creator=admin,
                                     sourcerepo_url=self.info.sourcerepo_url)
        activity.classify_all()

    def test_factbox_row(self):
        response = self.client.get(reverse('system', args=['shaolin-db']))
        # Merged into the Source Code fact
        self.assertNotContains(response, '<dt>Git Activity</dt>')
        # The label sits on its own line above the level badge and sparkline
        self.assertContains(response, '<span class="d-block small text-muted">Activity:</span>')
        self.assertContains(response, '<span class="flex-shrink-0"><a href="/db/shaolin-db/activity"')
        self.assertContains(response, 'title="View the source repo activity charts"><i class="fa-solid fa-circle-info"></i>')
        self.assertContains(response, 'class="activity-level activity-level-high px-1"')
        self.assertContains(response, 'title="50th percentile of 1 tracked repositories (12 commits by 3 authors in the last year)"')
        self.assertContains(response, 'href="/db/shaolin-db/activity"')
        self.assertContains(response, 'class="activity-spark"')
        # The sparkline ends at the last complete week, not the current one
        weeks = response.context['activity']['weeks']
        self.assertEqual(weeks[-1][0], activity.week_start(timezone.now()) - timedelta(weeks=1))
        self.assertEqual(weeks[-1][1], 2)
        self.assertContains(response, 'Last 90 Days: 7 commits')
        # Last 13 complete weeks (2 + 2 agent commits; the bot commit doesn't count) vs. the 13 before (5): down
        self.assertContains(response, 'class="fa-solid fa-down-long" title="Down from 5 commits in the previous 13 weeks to 4 in the last 13 complete weeks"')
        # The system page never loads Chart.js
        self.assertNotContains(response, 'chart.umd')

    def test_no_factbox_row_without_activity(self):
        self.info.activity_updated = None
        self.info.save()
        response = self.client.get(reverse('system', args=['shaolin-db']))
        self.assertNotContains(response, 'Activity:')
        self.assertNotContains(response, 'Last 90 Days:')
        response = self.client.get(reverse('system', args=['sqlite']))
        self.assertNotContains(response, 'Activity:')

    def test_activity_page_without_prs_or_issues(self):
        # e.g. SourceForge: no pull requests, and no issues closed between snapshots
        self.info.snapshots.update(merged_pr_count=0, closed_issue_count=0)
        response = self.client.get(reverse('system_activity', args=['shaolin-db']))
        self.assertTrue(response.context['charts'][1]['empty'])
        self.assertContains(response, 'Pull Requests Merged and Issues Closed per Week</h2>')
        self.assertContains(response, 'No Activity', count=1)
        self.assertNotContains(response, 'data-dbdb-chart="chart-prs-issues-data"')
        self.assertContains(response, 'data-dbdb-chart="chart-commits-data"')
        # No snapshot history at all: the same
        self.info.snapshots.all().delete()
        response = self.client.get(reverse('system_activity', args=['shaolin-db']))
        self.assertContains(response, 'No Activity', count=1)

    def test_activity_page(self):
        response = self.client.get(reverse('system_activity', args=['shaolin-db']))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Shaolin DB: Source Repo Activity')
        self.assertContains(response, 'data-dbdb-chart="chart-commits-data"')
        self.assertContains(response, 'id="chart-commits-data"')
        self.assertContains(response, 'data-dbdb-chart="chart-prs-issues-data"')
        self.assertContains(response, 'data-dbdb-chart="chart-history-data"')
        self.assertContains(response, '<table class="visually-hidden">')
        self.assertContains(response, 'chart.umd.min.js')
        self.assertContains(response, 'core/js/charts.js')
        self.assertContains(response, 'data-watermark="/static/core/images/watermark.svg"')
        self.assertContains(response, '50th percentile')
        commits = response.context['charts'][0]['config']
        self.assertEqual(len(commits['labels']), 52)
        # Stacked Other / Coding Agent / Bot bars, with the authors line on its own
        self.assertTrue(commits['stacked'])
        self.assertEqual([(s['label'], s['kind'], s['slot']) for s in commits['series']],
                         [('Human/Unattributed Commits', 'bar', 1), ('Coding Agent Commits', 'bar', 3),
                          ('Bot Commits', 'bar', 5), ('Unique Authors', 'line', 2)])
        # The current, unfinished week (5 commits) is left out
        self.assertEqual([sum(s['data']) for s in commits['series'][:3]], [7, 2, 1])
        self.assertNotContains(response, 'Other means no bot')
        self.assertContains(response, '<dt>Coding Agent Commits</dt><dd>3 (25%) in the last year</dd>')
        this_week = activity.week_start(timezone.now())
        self.assertEqual(commits['labels'][-1], (this_week - timedelta(weeks=1)).isoformat())
        prs = response.context['charts'][1]['config']['series'][0]
        # 3 merged PRs spread over the weeks between snapshots, rounded to whole numbers
        self.assertTrue(all(isinstance(v, int) for v in prs['data']))
        self.assertLessEqual(abs(sum(prs['data']) - 3), 1)
        self.assertEqual([s['slot'] for s in response.context['charts'][1]['series']], [1, 2])
        self.assertNotContains(response, 'No Activity')
        self.assertEqual(response.context['busiest']['commits'], 5)
        self.assertEqual(response.context['recent'][0]['week'], this_week - timedelta(weeks=1))
        self.assertEqual(response.context['recent'][0]['commits'], 2)
        self.assertEqual({k: response.context['recent'][1][k] for k in ('commits', 'agent', 'bot')},
                         {'commits': 3, 'agent': 2, 'bot': 1})
        # All range buttons share one style; the selected one is only marked active
        self.assertContains(response, 'class="btn btn-edit active" aria-current="true">1 Year</a>', html=False)
        self.assertNotContains(response, 'btn-solid')
        self.assertEqual(len(response.context['recent']), 12)
        with self.settings(REPO_ACTIVITY_RECENT_TABLE_WEEKS=3, REPO_ACTIVITY_SPARKLINE_WEEKS=30):
            self.assertEqual(len(self.client.get(reverse('system_activity', args=['shaolin-db'])).context['recent']), 3)
            weeks = self.client.get(reverse('system', args=['shaolin-db'])).context['activity']['weeks']
            self.assertEqual(len(weeks), 30)

    def test_range(self):
        for key, weeks in (('2y', 104), ('bogus', 52)):
            response = self.client.get(reverse('system_activity', args=['shaolin-db']), {'range': key})
            self.assertEqual(len(response.context['charts'][0]['config']['labels']), weeks)
        response = self.client.get(reverse('system_activity', args=['shaolin-db']), {'range': 'all'})
        self.assertEqual(len(response.context['charts'][0]['config']['labels']), 20)

    def test_empty_state_and_404s(self):
        self.info.activity.all().delete()
        response = self.client.get(reverse('system_activity', args=['shaolin-db']))
        self.assertContains(response, 'No activity collected yet')
        self.assertNotContains(response, 'chart.umd')
        # No repo at all
        self.assertEqual(self.client.get(reverse('system_activity', args=['sqlite'])).status_code, 404)
        self.assertEqual(self.client.get(reverse('system_activity', args=['no-such-db'])).status_code, 404)

    def _browse(self, query):
        response = self.client.get(reverse('browse') + '?' + query)
        self.assertEqual(response.status_code, 200)
        return response, {r['slug'] for r in response.context['results']}

    def test_browse_filter_column_and_negation(self):
        response, slugs = self._browse('activity=high')
        self.assertEqual(slugs, {'shaolin-db'})
        self.assertIn('High Source Repo Activity', response.context['title'])
        cell = [c for c in response.context['results'][0]['col_values'] if c['type'] == 'activity'][0]['data']
        self.assertEqual(cell['slug'], 'high')
        self.assertEqual(cell['sort'], 3050)
        self.assertContains(response, '?activity=high"')

        _, slugs = self._browse('activity=low')
        self.assertEqual(slugs, set())
        response, slugs = self._browse('activity=!high')
        self.assertNotIn('shaolin-db', slugs)
        self.assertIn('sqlite', slugs)
        self.assertIn('without High Source Repo Activity', response.context['title'])
        _, slugs = self._browse('activity=*')
        self.assertEqual(slugs, {'shaolin-db'})

    def test_browse_column_without_filter(self):
        response, _ = self._browse('cols=activity')
        cells = {r['slug']: [c for c in r['col_values'] if c['type'] == 'activity'][0]['data']
                 for r in response.context['results']}
        self.assertEqual(cells['shaolin-db']['slug'], 'high')
        self.assertIsNone(cells['sqlite'])

    def test_filter_panel_lists_levels(self):
        response = self.client.get(reverse('browse'))
        groups = {g.id: g for g in response.context['filtergroups']}
        self.assertEqual([c.id for c in groups['activity'].choices], ['high', 'medium', 'low', 'inactive'])

    def test_admin_changelist(self):
        self.client.force_login(get_user_model().objects.get(username='admin'))
        response = self.client.get(reverse('admin:core_repositoryactivity_changelist'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'https://github.com/wu-tang/shaolin')
        # Rows come from collect_repo_info, never added by hand
        response = self.client.get(reverse('admin:core_repositoryactivity_add'))
        self.assertEqual(response.status_code, 403)

    def test_admin_groups_activity_with_repositories(self):
        self.client.force_login(get_user_model().objects.get(username='admin'))
        sections = {app['name']: [m['object_name'] for m in app['models']]
                    for app in self.client.get(reverse('admin:index')).context['app_list']}
        self.assertIn('RepositoryActivity', sections['URL Management'])
        self.assertIn('RepositoryInfo', sections['URL Management'])
        self.assertNotIn('RepositoryActivity', sections['Core'])
