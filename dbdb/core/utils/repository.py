from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta

import requests
from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils import timezone

from dbdb.core.models import SystemVersion, RepositoryInfo, RepositorySnapshot, CitationUrl, System
from dbdb.core.utils.repositories import (
    BitbucketCollector,
    CodebergCollector,
    GenericGitCollector,
    GitHubCollector,
    GitLabCollector,
    RepoCollector,
    SnapshotData,
    SourceForgeCollector,
)
from dbdb.core.utils.versions import clone_system_version, finalize_new_version

LOG = logging.getLogger(__name__)


def get_git_commit_metadata(
    repo_url: str,
    commit_id: str,
    *,
    timeout: int = 30,
) -> tuple[str, datetime]:
    """
    Return the commit message and commit timestamp for a commit
    from any Git repository reachable via HTTPS.

    Parameters
    ----------
    repo_url : str
        Git repository HTTPS URL
    commit_id : str
        Commit SHA (full or abbreviated)
    timeout : int
        Kept for API compatibility; gitpython uses its own transport timeout.

    Returns
    -------
    (message, timestamp) : (str, datetime)
        Commit message and commit timestamp (UTC)
    """
    LOG.debug("Fetching commit %s from %s", commit_id, repo_url)
    collector = GenericGitCollector()
    collector.clone_url(repo_url, commit=commit_id)
    message, timestamp = collector.get_commit_metadata(commit_id)
    LOG.debug("Commit %s: timestamp=%s message=%r", commit_id, timestamp, message[:80])
    return message, timestamp


# Registry: host name → (collector class, Django settings key for API token).
# A None token key means the host requires no authentication.
_REGISTRY: dict[str, tuple[type[RepoCollector], str | None]] = {
    'github':      (GitHubCollector,      'GITHUB_API_TOKEN'),
    'gitlab':      (GitLabCollector,      'GITLAB_API_TOKEN'),
    'bitbucket':   (BitbucketCollector,   'BITBUCKET_API_TOKEN'),
    'sourceforge': (SourceForgeCollector, 'SOURCEFORGE_API_TOKEN'),
    'codeberg':    (CodebergCollector,    'CODEBERG_API_TOKEN'),
}


def detect_host(url: str) -> str | None:
    """Return the host key ('github', 'gitlab', 'bitbucket', 'sourceforge')
    for a repository URL, or None if unrecognised.
    """
    for host, (cls, _) in _REGISTRY.items():
        if cls.match_url(url):
            return host
    return None


def get_collector(citation_url: CitationUrl) -> RepoCollector:
    """Return the appropriate RepoCollector for the given CitationUrl.

    Falls back to GenericGitCollector for unrecognised hosts.
    Only citation_url.url is read — the instance need not be saved.
    """
    host = detect_host(citation_url.url)
    if host is None:
        return GenericGitCollector()
    cls, token_key = _REGISTRY[host]
    token = (getattr(settings, token_key, '') or None) if token_key else None
    if cls is SourceForgeCollector:
        # The project's stored source choice (git/svn/cvs/files); unsaved URLs discover it each time
        repo_info = RepositoryInfo.objects.filter(sourcerepo_url_id=citation_url.pk).first() if citation_url.pk else None
        return cls(token=token, repo_info=repo_info)
    return cls(token=token)


def get_repo_start_year(repo_url: str, *, pull: bool = False) -> int | None:
    """Return the year of the earliest commit in the repository at *repo_url*.

    Works for any git URL, regardless of host. Reuses the cached clone under
    DBDB_SOURCEREPO_DIRECTORY when present (without fetching unless *pull* is
    True); otherwise clones all branches. Returns None for shallow clones
    (whose oldest commit is not the real first commit), URLs that are not git
    repositories, or any other clone/read failure.
    """
    try:
        collector = get_collector(CitationUrl(url=repo_url))
        collector.clone_url(repo_url, all_branches=True, pull=pull)
        if collector._repo.git.rev_parse('--is-shallow-repository').strip() == 'true':
            LOG.warning("get_repo_start_year: clone of %r at %s is shallow; cannot determine first commit",
                        repo_url, collector._repo_dir)
            return None
        ts = collector.get_first_commit_timestamp()
        return ts.year if ts else None
    except Exception:
        LOG.warning("Could not determine start year from %r", repo_url, exc_info=True)
        return None


def fetch_snapshot_data(citation_url: CitationUrl, all_branches: bool = False) -> SnapshotData:
    """
    Given a CitationUrl instance, fetch repository statistics and return
    a SnapshotData whose fields map directly onto RepositorySnapshot fields.

    Raises:
        ValueError: Host is not supported.
    """
    host = detect_host(citation_url.url)
    if host is None:
        raise ValueError(f"Unsupported repository host: {citation_url.url}")
    return get_collector(citation_url).get_metadata(citation_url.url, all_branches=all_branches)


def scan_coding_agents(
    citation_url: CitationUrl,
    branch: str | None = None,
    since_hash: str | None = None,
    all_branches: bool = False,
) -> dict:
    """Scan a repository for AI coding-agent co-authorship.

    Clones (or reuses an existing clone of) citation_url and calls
    get_coding_agent_commits().  For each agent found, builds a commit URL
    and returns a CitationUrl instance for it (created if needed).

    Returns {} for unrecognised hosts or when no agents are found.
    Only citation_url.url is read — the instance need not be saved.
    """
    host = detect_host(citation_url.url)
    if host is None:
        return {}

    collector = get_collector(citation_url)
    collector.clone_url(citation_url.url, all_branches=all_branches)
    agent_commits = collector.get_coding_agent_commits(branch, since_hash=since_hash, all_branches=all_branches)

    result = {}
    for agent, hexsha in agent_commits.items():
        try:
            commit_url = collector.get_commit_url(branch or '', hexsha)
        except NotImplementedError:
            commit_url = None
        if commit_url:
            agent_citation, _ = CitationUrl.objects.get_or_create(url=commit_url)
        else:
            agent_citation = None
        result[agent] = agent_citation
    return result


def scan_first_coding_agent(
    citation_url: CitationUrl,
    since: datetime | None = None,
) -> 'tuple[datetime, str, str] | None':
    """Return (timestamp, agent_name, hexsha) for the earliest agent commit, or None.

    Clones (or reuses an existing clone of) citation_url and delegates to
    get_first_coding_agent_commit(). Falls back to GenericGitCollector for
    unrecognised hosts.

    Args:
        since: If given, commits older than this date are not traversed.
    """
    collector = get_collector(citation_url)
    collector.clone_url(citation_url.url)
    return collector.get_first_coding_agent_commit(since=since)


def scan_coding_agent_stats(
    citation_url: CitationUrl,
    since: datetime | None = None,
) -> 'tuple[int, dict]':
    """Return (commits_examined, {agent: (count, first_dt, hexsha)}) for citation_url.

    Falls back to GenericGitCollector for unrecognised hosts.
    """
    collector = get_collector(citation_url)
    collector.clone_url(citation_url.url)
    return collector.get_coding_agent_stats(since=since)


def check_abandoned(system:System, *, inactivity_weeks: int | None = None) -> bool:
    """
    Determine whether a system's source repository appears abandoned and, if
    so, record that conclusion as a new SystemVersion.

    Abandonment requires both conditions to be true:
    1. No new activity between the two most recent RepositorySnapshots
       (commit_count and merged_pr_count are unchanged).
    2. The most recent commit predates the current time by at least
       ``inactivity_weeks`` (default: settings.REPO_ACTIVITY_INACTIVE_WEEKS,
       the same threshold that makes a repo's activity level Inactive).

    If abandoned:
    - Creates a new SystemVersion copied from the current one.
    - Adds the 'abandoned' AttributeOption tag.
    - Sets end_year from last_commit_timestamp.year if end_year is unset.
    - Saves with the 'dbdb-bot' user and an automated comment.
    - Sets RepositoryInfo.enabled = False to stop future scans.

    Returns True if the system was marked abandoned, False otherwise.

    Raises:
        ValueError: The system has no sourcerepo_url or no RepositoryInfo.
    """
    from dbdb.core.models import AttributeOption, RepositoryInfo, SystemVersion

    current = SystemVersion.objects.get(system=system, is_current=True)

    if not current.sourcerepo_url_id:
        raise ValueError(f"System '{system.slug}' has no sourcerepo_url")

    try:
        repo_info = RepositoryInfo.objects.select_related('current').get(
            sourcerepo_url_id=current.sourcerepo_url_id
        )
    except RepositoryInfo.DoesNotExist:
        raise ValueError(f"No RepositoryInfo for system '{system.slug}'")

    snapshots = list(repo_info.snapshots.order_by('-created')[:2])
    if not snapshots:
        return False
    latest = snapshots[0]

    # Short-circuit: repository explicitly archived on GitHub
    if latest.archival_timestamp:
        _mark_abandoned(current, repo_info, latest)
        return True

    if len(snapshots) < 2:
        return False
    previous = snapshots[1]

    # Condition 1 — no new activity between the two snapshots
    def _equal_or_none(a, b):
        return a is not None and b is not None and a == b

    no_new_commits = _equal_or_none(latest.commit_count, previous.commit_count)
    no_new_prs     = _equal_or_none(latest.merged_pr_count, previous.merged_pr_count)
    if not (no_new_commits and no_new_prs):
        return False

    # Condition 2 — last commit is older than the inactivity threshold
    if not latest.last_commit_timestamp:
        return False
    if inactivity_weeks is None:
        inactivity_weeks = settings.REPO_ACTIVITY_INACTIVE_WEEKS
    cutoff = timezone.now() - timedelta(weeks=inactivity_weeks)
    if latest.last_commit_timestamp > cutoff:
        return False

    # Both conditions satisfied — mark as abandoned
    _mark_abandoned(current, repo_info, latest)
    return True


def check_resurrection(system: System) -> bool:
    """
    Check whether a system tagged 'Abandoned' has shown signs of recent activity.

    Fetches a fresh snapshot regardless of RepositoryInfo.enabled. If any activity
    (new commit, closed PR, or closed issue) is detected after the abandonment date,
    creates a pending SystemVersion for admin review that removes the Abandoned tag
    and clears end_year. If a pending version already exists it is modified in place.

    Returns True if a resurrection was flagged, False otherwise.

    Raises:
        ValueError: The system has no sourcerepo_url.
    """
    from dbdb.core.models import AttributeOption, RepositoryInfo, RepositorySnapshot

    current = SystemVersion.objects.get(system=system, is_current=True)

    if not current.sourcerepo_url_id:
        raise ValueError(f"System '{system.slug}' has no sourcerepo_url")

    citation = current.sourcerepo_url

    # Do NOT gate on enabled — abandoned repos have enabled=False by design
    repo_info, _ = RepositoryInfo.objects.get_or_create(sourcerepo_url=citation)

    abandoned_tag = AttributeOption.objects.get(attribute__slug='tag', slug='abandoned')
    if not current.tags.filter(pk=abandoned_tag.pk).exists():
        return False

    snap = fetch_snapshot_data(citation)

    if snap.errors and not snap.has_data:
        computed_status = RepositorySnapshot.Status.FAILED
    elif snap.errors:
        computed_status = RepositorySnapshot.Status.ERROR
    else:
        computed_status = RepositorySnapshot.Status.VALID

    snapshot = RepositorySnapshot.objects.create(
        repo=repo_info,
        status=computed_status,
        **snap.to_model_kwargs(),
    )
    repo_info.current = snapshot
    repo_info.last_snapshot = timezone.now()
    repo_info.save(update_fields=['current', 'last_snapshot', 'modified'])

    abandoned_since = current.created

    def _after(ts):
        return ts is not None and ts > abandoned_since

    if not (_after(snapshot.last_commit_timestamp) or
            _after(snapshot.last_pr_closed_at) or
            _after(snapshot.last_issue_closed_at)):
        return False

    bot_user = get_user_model().objects.get(username=settings.DBDB_BOT_ACCOUNT)
    pending = system.pending_version()
    _mark_resurrected(current, snapshot, abandoned_since, creator=bot_user, pending=pending)
    return True


def _mark_resurrected(
    current_version: SystemVersion,
    snapshot: RepositorySnapshot,
    abandoned_since,
    creator,
    pending=None,
):
    """Apply resurrection changes to an existing pending version or create a new one."""
    from dbdb.core.models import AttributeOption

    abandoned_tag = AttributeOption.objects.get(attribute__slug='tag', slug='abandoned')

    now = timezone.now()
    dormant_months = (now.year - abandoned_since.year) * 12 + (now.month - abandoned_since.month)

    history_note = (
        f"This project was dormant for approximately {dormant_months} months but has "
        f"shown signs of activity as of {now.strftime('%B %Y')}."
    )
    comment = (
        f"Automatically flagged for resurrection: repository activity detected after "
        f"{dormant_months} months of inactivity."
    )

    if pending is None:
        new_version = clone_system_version(
            current_version,
            creator=creator,
            comment=comment,
            approved=False,
            end_year=None,
        )
        new_version.tags.remove(abandoned_tag)
        new_version.history = (current_version.history + "\n\n" + history_note).strip()
        new_version.save(update_fields=['history'])
        finalize_new_version(new_version, old_logo=current_version.logo)
    else:
        pending.end_year = None
        pending.comment = comment
        pending.tags.remove(abandoned_tag)
        pending.history = (pending.history + "\n\n" + history_note).strip()
        pending.save(update_fields=['end_year', 'comment', 'history'])


def _mark_abandoned(current_version:SystemVersion, repo_info:RepositoryInfo, snapshot:RepositorySnapshot):
    """Clone current_version, apply the abandoned tag, and disable scanning."""
    from dbdb.core.models import AttributeOption

    User        = get_user_model()
    bot_user    = User.objects.get(username=settings.DBDB_BOT_ACCOUNT)
    abandoned_tag = AttributeOption.objects.get(
        attribute__slug='tag', slug='abandoned'
    )

    old_logo = current_version.logo
    end_year = current_version.end_year or (
        snapshot.last_commit_timestamp.year if snapshot.last_commit_timestamp else None
    )

    if snapshot.archival_timestamp:
        comment = (
            f"Automatically marked as abandoned: repository was archived on "
            f"{snapshot.archival_timestamp.strftime('%Y-%m-%d')}."
        )
    else:
        comment = "Automatically marked as abandoned due to source code inactivity."
        if snapshot.last_commit_timestamp:
            comment += f"\nLast commit was {snapshot.last_commit_timestamp.strftime('%Y-%m-%d')}"
        elif snapshot.last_pr_closed_at:
            comment += f"\nLast closed PR was {snapshot.last_pr_closed_at.strftime('%Y-%m-%d')}"

    history_note = None
    if not current_version.history:
        if snapshot.archival_timestamp:
            history_note = f"The system's source code repository was marked as a read-only archive in {snapshot.archival_timestamp.year}"
        elif snapshot.last_commit_timestamp:
            history_note = f"The system's source code repository has not been updated since {snapshot.last_commit_timestamp.year}"
        if history_note:
            history_note += " and is now considered abandoned."

    new_version = clone_system_version(
        current_version,
        creator=bot_user,
        comment=comment,
        end_year=end_year,
    )

    if history_note:
        new_version.history = history_note
        new_version.save(update_fields=['history'])

    # Add the abandoned tag after cloning so search text includes it
    new_version.tags.add(abandoned_tag)

    finalize_new_version(new_version, old_logo=old_logo)

    # Disable further scanning for this repo
    repo_info.enabled = False
    repo_info.save(update_fields=['enabled', 'modified'])
