"""Git activity: the system factbox context and the /db/<slug>/activity page."""
from datetime import timedelta

from django.conf import settings
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views import View
from meta.views import MetadataMixin

from dbdb.core.models import RepositoryInfo, RepositorySnapshot, System, SystemVersion
from dbdb.core.utils.charts import Series, build_chart
from dbdb.core.utils.repositories import activity as activity_utils


# ?range= → weeks shown (None = all stored history)
RANGES = {'1y': 52, '2y': 104, 'all': None}
RANGE_LABELS = {'1y': '1 Year', '2y': '2 Years', 'all': 'All'}
DEFAULT_RANGE = '1y'


def _is_archived(repo_info) -> bool:
    return bool(repo_info.current and repo_info.current.archival_timestamp)


def activity_title(repo_info) -> str:
    """Tooltip for a repo's level label ('' when unclassified)."""
    if repo_info.activity_level is None:
        return ''
    return activity_utils.level_title(
        repo_info, activity_utils.classified_repo_count(), archived=_is_archived(repo_info))


def activity_context(repo_info, slug):
    """Factbox data for a repo's git activity, or None if it has never been collected."""
    if repo_info is None or repo_info.activity_updated is None:
        return None
    # End at the last complete week: the current one has only just started, so
    # its near-empty bar would read as a sudden drop
    last_complete = timezone.now() - timedelta(weeks=1)
    weeks = activity_utils.recent_weeks(repo_info, settings.REPO_ACTIVITY_SPARKLINE_WEEKS, today=last_complete)
    trend, trend_title = activity_trend(weeks)
    return {
        'repo_info': repo_info,
        'title': activity_title(repo_info),
        'weeks': weeks,
        'url': reverse('system_activity', args=[slug]),
        'trend': trend,
        'trend_title': trend_title,
    }


def activity_trend(weeks):
    """(+1 / -1 / 0, tooltip): the last REPO_ACTIVITY_TREND_WEEKS complete weeks vs. as many before.

    *weeks* is the factbox sparkline: [(week, commits), ...], oldest first,
    ending with the last complete week.
    """
    n = settings.REPO_ACTIVITY_TREND_WEEKS
    complete = [c for _, c in weeks]
    if n < 1 or len(complete) < 2 * n:
        return 0, ''
    recent = sum(complete[-n:])
    previous = sum(complete[-2 * n:-n])
    if recent == previous:
        return 0, ''
    direction = 'Up' if recent > previous else 'Down'
    return (1 if recent > previous else -1,
            f"{direction} from {previous:,} commit{'s' if previous != 1 else ''} in the previous "
            f"{n} weeks to {recent:,} in the last {n} complete weeks")


class SystemActivityView(MetadataMixin, View):
    """Weekly commits, authors, PRs and issues for a system's source repository."""

    template_name = 'core/system_activity.html'

    def get_meta_title(self, context=None):
        system = getattr(self, '_system', None)
        name = system.name if system else 'Database'
        return f'{name}{settings.DBDB_TITLE_SEPARATOR}Source Repo Activity{settings.DBDB_TITLE_SEPARATOR}{settings.DBDB_SITE_NAME}'

    def get_meta_description(self, context=None):
        system = getattr(self, '_system', None)
        repo_info = getattr(self, '_repo_info', None)
        name = system.name if system else 'this database'
        if repo_info and repo_info.commits_last_year is not None:
            return (f'Weekly commit activity for the {name} source code repository: '
                    f'{repo_info.commits_last_year:,} commits by {repo_info.authors_last_year or 0:,} '
                    f'authors in the last year.')
        return f'Weekly commit activity for the {name} source code repository.'

    def get_meta_image(self, context=None):
        sv = getattr(self, '_system_version', None)
        if sv:
            return self.request.build_absolute_uri(sv.card_url())
        return None

    def get(self, request, slug):
        system = get_object_or_404(System, slug=slug)
        version = (
            SystemVersion.objects
            .filter(system=system, is_current=True)
            .select_related('sourcerepo_url')
            .first()
        )
        if version is None or version.sourcerepo_url_id is None:
            raise Http404("This system has no source code repository")
        repo_info = (
            RepositoryInfo.objects
            .filter(sourcerepo_url_id=version.sourcerepo_url_id)
            .select_related('current')
            .first()
        )
        if repo_info is None:
            raise Http404("This system's source code repository is not tracked")

        self._system = system
        self._system_version = version
        self._repo_info = repo_info

        range_key = request.GET.get('range', DEFAULT_RANGE)
        if range_key not in RANGES:
            range_key = DEFAULT_RANGE

        context = {
            'meta': self.get_meta(),
            'system': system,
            'version': version,
            'repo_info': repo_info,
            'snapshot': repo_info.current,
            'level_title': activity_title(repo_info),
            'ranges': [(key, RANGE_LABELS[key]) for key in RANGES],
            'range': range_key,
            'inactive_weeks': settings.REPO_ACTIVITY_INACTIVE_WEEKS,
        }
        agent_year, year = repo_info.agent_commits_last_year, repo_info.commits_last_year
        if agent_year is not None and year:
            context['agent_share'] = round(100 * agent_year / year)
        context.update(self._charts(repo_info, RANGES[range_key]))
        return render(request, self.template_name, context)

    def _charts(self, repo_info, weeks):
        """Chart, summary and table context for the last *weeks* weeks (None = everything)."""
        rows = list(repo_info.activity.order_by('week')
                    .values_list('week', 'commits', 'agent_commits', 'bot_commits', 'authors'))
        if not rows:
            return {'has_activity': False}

        # End at the last complete week: the current one has only just started,
        # so its near-empty bar and row would read as a sudden drop
        last = activity_utils.week_start(timezone.now()) - timedelta(weeks=1)
        rows = [r for r in rows if r[0] <= last]
        if not rows:
            return {'has_activity': False}
        first = rows[0][0] if weeks is None else last - timedelta(weeks=weeks - 1)
        commits = {r[0]: r[1] for r in rows}
        agent = {r[0]: r[2] for r in rows}
        bot = {r[0]: r[3] for r in rows}
        authors = {r[0]: r[4] for r in rows}
        series = activity_utils.fill_weeks(commits, first, last)
        labels = [w for w, _ in series]

        snapshots = list(
            repo_info.snapshots
            .filter(status=RepositorySnapshot.Status.VALID)   # failed/partial ones store zeros
            .order_by('created')
            .only('created', 'merged_pr_count', 'closed_issue_count', 'star_count', 'commit_count')
        )
        merged = activity_utils.snapshot_deltas(snapshots, 'merged_pr_count')
        closed = activity_utils.snapshot_deltas(snapshots, 'closed_issue_count')

        # Stacked: Other + Coding Agent + Bot = every commit that week
        charts = [build_chart(
            'commits', 'bar', 'Commits per Week', labels,
            [Series('Human/Unattributed Commits', [c - agent.get(w, 0) - bot.get(w, 0) for w, c in series], slot=1),
             Series('Coding Agent Commits', [agent.get(w, 0) for w in labels], slot=3),
             Series('Bot Commits', [bot.get(w, 0) for w in labels], slot=5),
             Series('Unique Authors', [authors.get(w, 0) for w in labels], kind='line', slot=2)],
            x_format='week', x_label='Week', stacked=True,
        )]
        # Snapshot history only starts when collection began; skip the weeks before it.
        # With none (or only zeros) the page shows "No Activity" instead of an empty chart.
        tracked = [w for w in labels if w >= min([*merged, *closed])] if merged or closed else []
        charts.append(build_chart(
            'prs-issues', 'bar', 'Pull Requests Merged and Issues Closed per Week', tracked,
            # Whole numbers: a fraction of a PR (from spreading a multi-week
            # snapshot gap) would only confuse people
            [Series('PRs Merged', [round(merged.get(w, 0)) for w in tracked]),
             Series('Issues Closed', [round(closed.get(w, 0)) for w in tracked])],
            x_format='week', x_label='Week',
        ))
        history = [s for s in snapshots if s.star_count is not None or s.commit_count is not None]
        if len(history) >= 2:
            charts.append(build_chart(
                'history', 'line', 'Stars and Total Commits', [s.created.date() for s in history],
                [Series('Stars', [s.star_count for s in history]),
                 Series('Total Commits', [s.commit_count for s in history], axis='y2')],
                x_format='date', x_label='Snapshot', y_label='Stars', y2_label='Commits',
            ))

        # Busiest by the commits that count (bots left out, like the totals in the factbox)
        busiest = max(rows, key=lambda r: (r[1] - r[3], r[0]))
        recent = [
            {
                'week': w,
                'commits': c,
                'agent': agent.get(w, 0),
                'bot': bot.get(w, 0),
                'authors': authors.get(w, 0),
                'prs': merged.get(w),
                'issues': closed.get(w),
            }
            for w, c in reversed(series[-settings.REPO_ACTIVITY_RECENT_TABLE_WEEKS:])
        ]
        return {
            'has_activity': True,
            'charts': charts,
            'first_week': rows[0][0],
            'last_week': max((r[0] for r in rows if r[1]), default=None),
            'busiest': {'week': busiest[0], 'commits': busiest[1] - busiest[3]},
            'recent': recent,
        }
