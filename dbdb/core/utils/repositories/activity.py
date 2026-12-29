"""Weekly git activity for source repositories, and its High/Medium/Low/Inactive classification.

Collection (`collect_activity`) runs one `git log` on a repo's default branch in
the local clone and stores commits and distinct authors per week in
RepositoryActivity. Weeks start on Sunday (UTC); a row's `week` is that Sunday.
Each commit is split into Coding Agent / Bot / Other by the admin-managed
CommitRules (see rules.py). Bot commits are stored but never count toward the
score, the commit totals on RepositoryInfo, or authors.

Classification (`classify_all`) ranks every enabled repo that has activity:

    score = (sum over the last WINDOW weeks of commits_w x 0.5^(weeks_ago_w / HALF_LIFE))
            x authors_last_year ^ AUTHOR_EXPONENT

Each repo's mid-rank percentile of that score picks its level:

    Inactive  no commits in the last INACTIVE_WEEKS weeks, or the repo is archived
    High      percentile >= HIGH_PERCENTILE
    Medium    percentile >= MEDIUM_PERCENTILE
    Low       everything else

Inactive is an absolute rule (a slow but maintained repo is never Inactive just
because it ranks low), but inactive repos still count toward everyone else's
percentile. All the knobs are REPO_ACTIVITY_* settings in dbdb/settings.py; they
are read at call time so tests can override them.
"""
from __future__ import annotations

import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.db.models import F, Max
from django.utils import timezone

from dbdb.core.utils.repositories.rules import AGENT, BOT, CommitRules, message_trailers

LOG = logging.getLogger(__name__)

# `git log --format`: fields split by \x1f, records end with \x1e (the message
# body spans lines). Neither control character appears in real commits.
_SEP = '\x1f'
_END = '\x1e'
GIT_LOG_FORMAT = f'%H{_SEP}%ct{_SEP}%an{_SEP}%ae{_SEP}%B{_END}'


# ── settings ──────────────────────────────────────────────────────────────

def settings_problems() -> list[str]:
    """Human-readable problems with the REPO_ACTIVITY_* settings ([] when they are usable)."""
    problems = []
    medium = settings.REPO_ACTIVITY_MEDIUM_PERCENTILE
    high = settings.REPO_ACTIVITY_HIGH_PERCENTILE
    if not 0 < medium < high <= 100:
        problems.append(
            f"REPO_ACTIVITY_MEDIUM_PERCENTILE ({medium}) and REPO_ACTIVITY_HIGH_PERCENTILE ({high}) "
            f"must satisfy 0 < MEDIUM < HIGH <= 100")
    if settings.REPO_ACTIVITY_HALF_LIFE_WEEKS <= 0:
        problems.append(f"REPO_ACTIVITY_HALF_LIFE_WEEKS ({settings.REPO_ACTIVITY_HALF_LIFE_WEEKS}) must be > 0")
    if settings.REPO_ACTIVITY_AUTHOR_EXPONENT < 0:
        problems.append(f"REPO_ACTIVITY_AUTHOR_EXPONENT ({settings.REPO_ACTIVITY_AUTHOR_EXPONENT}) must be >= 0")
    if settings.REPO_ACTIVITY_WINDOW_WEEKS < 1:
        problems.append(f"REPO_ACTIVITY_WINDOW_WEEKS ({settings.REPO_ACTIVITY_WINDOW_WEEKS}) must be >= 1")
    if not 1 <= settings.REPO_ACTIVITY_INACTIVE_WEEKS <= settings.REPO_ACTIVITY_WINDOW_WEEKS:
        problems.append(
            f"REPO_ACTIVITY_INACTIVE_WEEKS ({settings.REPO_ACTIVITY_INACTIVE_WEEKS}) must be between 1 and "
            f"REPO_ACTIVITY_WINDOW_WEEKS ({settings.REPO_ACTIVITY_WINDOW_WEEKS})")
    if settings.REPO_ACTIVITY_SPARKLINE_WEEKS < 1:
        problems.append(f"REPO_ACTIVITY_SPARKLINE_WEEKS ({settings.REPO_ACTIVITY_SPARKLINE_WEEKS}) must be >= 1")
    if not 1 <= 2 * settings.REPO_ACTIVITY_TREND_WEEKS <= settings.REPO_ACTIVITY_SPARKLINE_WEEKS:
        problems.append(
            f"REPO_ACTIVITY_TREND_WEEKS ({settings.REPO_ACTIVITY_TREND_WEEKS}) must be >= 1 and twice it must be "
            f"at most REPO_ACTIVITY_SPARKLINE_WEEKS ({settings.REPO_ACTIVITY_SPARKLINE_WEEKS})")
    if settings.REPO_ACTIVITY_RECENT_TABLE_WEEKS < 1:
        problems.append(f"REPO_ACTIVITY_RECENT_TABLE_WEEKS ({settings.REPO_ACTIVITY_RECENT_TABLE_WEEKS}) must be >= 1")
    if settings.REPO_ACTIVITY_BACKFILL_WEEKS < settings.REPO_ACTIVITY_WINDOW_WEEKS:
        problems.append(
            f"REPO_ACTIVITY_BACKFILL_WEEKS ({settings.REPO_ACTIVITY_BACKFILL_WEEKS}) must be >= "
            f"REPO_ACTIVITY_WINDOW_WEEKS ({settings.REPO_ACTIVITY_WINDOW_WEEKS})")
    return problems


def check_settings(app_configs=None, **kwargs):
    """Django system check: warn (not fail) so a typo in .env can't take the site down."""
    from django.core.checks import Warning
    return [
        Warning(problem, hint="Fix the REPO_ACTIVITY_* values in .env or dbdb/settings.py.", id='core.W001')
        for problem in settings_problems()
    ]


# ── weeks ─────────────────────────────────────────────────────────────────

def week_start(value: date | datetime) -> date:
    """The Sunday (UTC) that starts the week containing *value*."""
    if isinstance(value, datetime):
        value = value.astimezone(UTC).date() if value.tzinfo else value.date()
    return value - timedelta(days=(value.weekday() + 1) % 7)  # Monday=0 … Sunday=6


def weeks_between(start: date, end: date) -> int:
    """Whole weeks from week *start* to week *end* (both Sundays)."""
    return (end - start).days // 7


def fill_weeks(rows: dict[date, int], first: date, last: date) -> list[tuple[date, int]]:
    """(week, value) for every week from *first* to *last* inclusive, 0 where *rows* has none."""
    out = []
    week = week_start(first)
    while week <= last:
        out.append((week, rows.get(week, 0)))
        week += timedelta(days=7)
    return out


# ── git log parsing ───────────────────────────────────────────────────────

@dataclass
class Commit:
    timestamp: datetime
    email: str
    kind: str       # AGENT, BOT or OTHER


@dataclass
class WeeklyActivity:
    """Parsed `git log`: per-week commits (all / agent / bot) and distinct non-bot author emails."""
    commits: Counter = field(default_factory=Counter)                       # week → all commits
    agent: Counter = field(default_factory=Counter)                         # week → agent commits
    bot: Counter = field(default_factory=Counter)                           # week → bot commits
    authors: defaultdict = field(default_factory=lambda: defaultdict(set))  # week → {emails}, bots excluded
    log: list[Commit] = field(default_factory=list)

    @property
    def bots(self) -> int:
        return sum(self.bot.values())

    def add(self, commit: Commit) -> None:
        week = week_start(commit.timestamp)
        self.commits[week] += 1
        if commit.kind == AGENT:
            self.agent[week] += 1
        if commit.kind == BOT:
            self.bot[week] += 1
        else:
            self.authors[week].add(commit.email)
        self.log.append(commit)

    def since(self, cutoff: datetime, *, bots: bool = False) -> list[Commit]:
        """Commits from *cutoff* on; bot commits only when *bots* is True."""
        return [c for c in self.log if c.timestamp >= cutoff and (bots or c.kind != BOT)]


@dataclass
class LogRecord:
    sha: str
    timestamp: datetime
    name: str
    email: str
    trailers: list[tuple[str, str]]


def iter_git_log(output: str):
    """LogRecords from `git log --format=GIT_LOG_FORMAT` output, skipping malformed records."""
    for record in output.split(_END):
        parts = record.lstrip('\n').split(_SEP, 4)
        if len(parts) != 5 or not parts[1].strip().isdigit():
            continue
        sha, ts, name, email, message = parts
        yield LogRecord(sha, datetime.fromtimestamp(int(ts), tz=UTC), name, email, message_trailers(message))


def parse_git_log(output: str, rules: CommitRules) -> WeeklyActivity:
    """Bucket `git log --format=GIT_LOG_FORMAT` output by week, classifying each commit with *rules*."""
    result = WeeklyActivity()
    for rec in iter_git_log(output):
        match = rules.classify(rec.name, rec.email, rec.trailers, rec.sha)
        result.add(Commit(rec.timestamp, (rec.email or rec.name).strip().casefold(), match.kind))
    return result


# ── collection ────────────────────────────────────────────────────────────

def resolve_default_branch(repo, branch: str | None) -> str:
    """The rev to log for the default branch of a gitpython *repo*.

    Prefers the remote-tracking ref (fetches update origin/<branch>, not the
    local branch), then the local branch, then origin/HEAD and HEAD.
    """
    candidates = []
    if branch:
        candidates += [f'origin/{branch}', branch]
    candidates += ['origin/HEAD', 'fetched_default', 'HEAD']
    for rev in candidates:
        try:
            repo.git.rev_parse('--verify', '--quiet', f'{rev}^{{commit}}')
            return rev
        except Exception:
            continue
    raise ValueError(f"No branch to read activity from (tried {', '.join(candidates)})")


def git_log(repo, rev: str, since: datetime) -> str:
    """Raw `git log` of *rev* back to *since*, one GIT_LOG_FORMAT record per non-merge commit."""
    return repo.git.log(rev, f'--since={since.isoformat()}', '--no-merges', f'--format={GIT_LOG_FORMAT}')


@dataclass
class CollectResult:
    weeks_written: int
    full: bool
    commits_last_90d: int
    commits_last_year: int
    agent_commits_last_year: int
    authors_last_year: int
    bots: int


def collect_activity(repo_info, repo, branch: str | None, *, now: datetime | None = None,
                     backfill_weeks: int | None = None, rules: CommitRules | None = None) -> CollectResult:
    """Read weekly activity for *repo_info* from the gitpython *repo* and store it.

    Incremental: only weeks from (last stored week - 1) onward are rewritten,
    so re-running never double-counts. The first run, a run after the default
    branch changed (e.g. master → main), or a run after the CommitRules changed
    rewrites the full backfill. Pass *rules* when collecting many repos so
    they're loaded once.
    """
    from dbdb.core.models import RepositoryActivity

    rules = rules if rules is not None else CommitRules.load()
    now = now or timezone.now()
    backfill_weeks = backfill_weeks or settings.REPO_ACTIVITY_BACKFILL_WEEKS
    rev = resolve_default_branch(repo, branch)
    branch_name = branch or rev

    this_week = week_start(now)
    last_week = repo_info.activity.aggregate(m=Max('week'))['m']
    full = (last_week is None or repo_info.activity_branch != branch_name
            or repo_info.activity_rules_hash != rules.fingerprint)
    if full:
        rewrite_from = this_week - timedelta(weeks=backfill_weeks - 1)
    else:
        rewrite_from = min(last_week, this_week) - timedelta(weeks=1)

    # Also read a full year so the yearly author count is exact on incremental runs
    year_ago = now - timedelta(days=365)
    since = min(datetime.combine(rewrite_from, datetime.min.time(), tzinfo=UTC), year_ago)
    parsed = parse_git_log(git_log(repo, rev, since), rules)

    rows = [
        RepositoryActivity(repo=repo_info, week=week, commits=count,
                           agent_commits=parsed.agent[week], bot_commits=parsed.bot[week],
                           authors=len(parsed.authors[week]))
        for week, count in sorted(parsed.commits.items())
        if week >= rewrite_from
    ]
    last_year = parsed.since(year_ago)
    with transaction.atomic():
        stale = repo_info.activity.all() if full else repo_info.activity.filter(week__gte=rewrite_from)
        stale.delete()
        RepositoryActivity.objects.bulk_create(rows)
        repo_info.activity_updated = now
        repo_info.activity_branch = branch_name
        repo_info.activity_rules_hash = rules.fingerprint
        repo_info.commits_last_90d = len(parsed.since(now - timedelta(days=90)))
        repo_info.commits_last_year = len(last_year)
        repo_info.agent_commits_last_year = sum(1 for c in last_year if c.kind == AGENT)
        repo_info.authors_last_year = len({c.email for c in last_year})
        repo_info.save(update_fields=[
            'activity_updated', 'activity_branch', 'activity_rules_hash', 'commits_last_90d',
            'commits_last_year', 'agent_commits_last_year', 'authors_last_year', 'modified',
        ])
    return CollectResult(
        weeks_written=len(rows), full=full,
        commits_last_90d=repo_info.commits_last_90d,
        commits_last_year=repo_info.commits_last_year,
        agent_commits_last_year=repo_info.agent_commits_last_year,
        authors_last_year=repo_info.authors_last_year,
        bots=parsed.bots,
    )


# ── classification ────────────────────────────────────────────────────────

def activity_score(weekly: dict[date, int], authors: int, today: date) -> float:
    """Recency-weighted commits over the window, scaled by authors ** AUTHOR_EXPONENT."""
    this_week = week_start(today)
    window = settings.REPO_ACTIVITY_WINDOW_WEEKS
    half_life = settings.REPO_ACTIVITY_HALF_LIFE_WEEKS
    decayed = 0.0
    for week, commits in weekly.items():
        age = weeks_between(week, this_week)
        if 0 <= age < window and commits:
            decayed += commits * 0.5 ** (age / half_life)
    if decayed == 0 or authors <= 0:
        return 0.0
    return decayed * authors ** settings.REPO_ACTIVITY_AUTHOR_EXPONENT


def percentiles(scores: dict) -> dict:
    """key → mid-rank percentile (0-100): 100 x (lower + 0.5 x equal) / N. Ties share a value."""
    n = len(scores)
    if not n:
        return {}
    counts = Counter(scores.values())
    lower, below = {}, 0
    for score in sorted(counts):
        lower[score] = below
        below += counts[score]
    return {key: round(100 * (lower[s] + 0.5 * counts[s]) / n) for key, s in scores.items()}


def level_for(percentile: int, active: bool) -> int:
    """The ActivityLevel for a percentile; *active* is False when the Inactive rule applies."""
    from dbdb.core.models import RepositoryInfo
    Level = RepositoryInfo.ActivityLevel
    if not active:
        return Level.INACTIVE
    if percentile >= settings.REPO_ACTIVITY_HIGH_PERCENTILE:
        return Level.HIGH
    if percentile >= settings.REPO_ACTIVITY_MEDIUM_PERCENTILE:
        return Level.MEDIUM
    return Level.LOW


def classify_all(now: datetime | None = None) -> Counter:
    """Score, rank and level every enabled repo with activity; clear everything else.

    Returns a Counter of ActivityLevel → repos (None for unclassified).
    Raises ImproperlyConfigured when the REPO_ACTIVITY_* settings are unusable.
    """
    from dbdb.core.models import RepositoryActivity, RepositoryInfo

    problems = settings_problems()
    if problems:
        raise ImproperlyConfigured('; '.join(problems))

    today = (now or timezone.now()).astimezone(UTC).date()
    this_week = week_start(today)
    window_start = this_week - timedelta(weeks=settings.REPO_ACTIVITY_WINDOW_WEEKS - 1)
    inactive_start = this_week - timedelta(weeks=settings.REPO_ACTIVITY_INACTIVE_WEEKS - 1)

    repos = list(
        RepositoryInfo.objects
        .select_related('current')
        .only('id', 'enabled', 'activity_updated', 'authors_last_year',
              'activity_score', 'activity_percentile', 'activity_level', 'current__archival_timestamp')
    )
    weekly: dict[int, dict[date, int]] = defaultdict(dict)
    for repo_id, week, commits in (
        RepositoryActivity.objects
        .filter(week__gte=window_start, week__lte=this_week)
        .annotate(scored=F('commits') - F('bot_commits'))   # bots never count
        .values_list('repo_id', 'week', 'scored')
    ):
        weekly[repo_id][week] = commits

    ranked = [r for r in repos if r.enabled and r.activity_updated]
    scores = {r.id: activity_score(weekly[r.id], r.authors_last_year or 0, today) for r in ranked}
    if len(ranked) < settings.REPO_ACTIVITY_MIN_REPOS:
        LOG.warning("classify_all: only %d repos have activity (REPO_ACTIVITY_MIN_REPOS=%d); no levels assigned",
                    len(ranked), settings.REPO_ACTIVITY_MIN_REPOS)
        ranked = []
    pct = percentiles({r.id: scores[r.id] for r in ranked})
    ranked_ids = set(pct)

    tally = Counter()
    for r in repos:
        if r.id in ranked_ids:
            archived = r.current is not None and r.current.archival_timestamp is not None
            active = not archived and any(w >= inactive_start for w, c in weekly[r.id].items() if c)
            r.activity_score = round(scores[r.id], 3)
            r.activity_percentile = pct[r.id]
            r.activity_level = level_for(pct[r.id], active)
        else:
            r.activity_score = scores.get(r.id)
            r.activity_percentile = None
            r.activity_level = None
        tally[r.activity_level] += 1
    RepositoryInfo.objects.bulk_update(
        repos, ['activity_score', 'activity_percentile', 'activity_level'], batch_size=500)
    return tally


def classified_repo_count() -> int:
    """How many repos are ranked (the N in 'Nth percentile of N tracked repositories')."""
    from dbdb.core.models import RepositoryInfo
    return RepositoryInfo.objects.filter(activity_level__isnull=False).count()


# ── display ───────────────────────────────────────────────────────────────

def ordinal(n: int) -> str:
    """1st, 2nd, 3rd, 4th, 11th, 12th, 13th, 21st, 112th …"""
    n = int(n)
    suffix = 'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')
    return f'{n}{suffix}'


def level_title(repo_info, repo_count: int, archived: bool = False) -> str:
    """Tooltip text explaining a repo's activity level and percentile."""
    if repo_info.activity_level is None:
        return ''
    if archived:
        return "Repository is archived"
    ranking = f"{ordinal(repo_info.activity_percentile)} percentile of {repo_count:,} tracked repositories"
    if repo_info.activity_level == repo_info.ActivityLevel.INACTIVE:
        return f"No commits in the last {settings.REPO_ACTIVITY_INACTIVE_WEEKS} weeks ({ranking})"
    commits = repo_info.commits_last_year or 0
    authors = repo_info.authors_last_year or 0
    return (f"{ranking} ({commits:,} commit{'s' if commits != 1 else ''} by "
            f"{authors:,} author{'s' if authors != 1 else ''} in the last year)")


def level_slugs(values) -> list[int]:
    """Browse filter values ('high', 'inactive', …) → ActivityLevel ints; unknown values dropped."""
    from dbdb.core.models import RepositoryInfo
    by_slug = {level.name.lower(): level.value for level in RepositoryInfo.ActivityLevel}
    return [by_slug[v.lower()] for v in values if v.lower() in by_slug]


def recent_weeks(repo_info, weeks: int, today: date | None = None) -> list[tuple[date, int]]:
    """(week, non-bot commits) for the *weeks* weeks ending with the week containing *today*
    (default now), zero-filled. Bots are left out to match commits_last_90d next to it."""
    this_week = week_start(today or timezone.now())
    first = this_week - timedelta(weeks=weeks - 1)
    rows = dict(
        repo_info.activity.filter(week__gte=first)
        .annotate(scored=F('commits') - F('bot_commits'))
        .values_list('week', 'scored'))
    return fill_weeks(rows, first, this_week)


def snapshot_deltas(snapshots, field_name: str) -> dict[date, float]:
    """Per-week increase of a cumulative snapshot counter (e.g. merged_pr_count).

    Each gap between consecutive snapshots is spread evenly over the weeks it
    covers. Decreases (deleted or reopened items) count as 0. A 0 total is
    treated as an unknown baseline, not a real count: failed collections store
    0, and the next real total (e.g. 10,453 merged PRs) must not count as one
    week's work. Pass only VALID snapshots.
    """
    out: dict[date, float] = defaultdict(float)
    prev = None
    for snap in snapshots:
        value = getattr(snap, field_name)
        if value is None:
            continue
        if prev is not None and prev[1] > 0:
            delta = max(0, value - prev[1])
            start, end = week_start(prev[0]), week_start(snap.created)
            # The weeks after the previous snapshot's week, up to and including this one
            weeks = [end - timedelta(weeks=i) for i in range(max(1, weeks_between(start, end)))]
            for week in weeks:
                out[week] += delta / len(weeks)
        prev = (snap.created, value)
    return dict(out)
