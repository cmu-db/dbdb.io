import csv
import datetime
import logging
import time

from django.conf import settings
from dbdb.core.management.base import DbdbBaseCommand
from django.db.models import Q
from django.utils import timezone

from django.contrib.auth import get_user_model

from dbdb.core.models import AttributeOption, RepositoryInfo, RepositorySnapshot, SystemVersion, SystemVersionCodingAgent
from dbdb.core.utils.repositories import activity
from dbdb.core.utils.repositories.rules import CommitRules
from dbdb.core.utils.repositories.sourceforge import NoSourceRepository
from dbdb.core.utils.repository import check_abandoned, check_resurrection, fetch_snapshot_data, get_collector, scan_coding_agents
from dbdb.core.utils.versions import clone_system_version, finalize_new_version

_FAILED_DISABLE_THRESHOLD = 3

LOG = logging.getLogger(__name__)


class Command(DbdbBaseCommand):
    help = "Collect repository statistics for systems that have a source-repo URL"

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument(
            'keyword', metavar='KEYWORD', type=str, nargs='?',
            help='Filter repos to process: numeric value matches System.id, '
                 'otherwise matches System.name (case-insensitive) or CitationUrl.url (substring)')
        parser.add_argument(
            '--sleep', type=int, default=0, metavar='SECONDS',
            help='Seconds to sleep between repositories (default: 0)')
        parser.add_argument(
            '--ignore-last-checked', type=int, default=None, metavar='DAYS',
            help='Skip repositories scanned in the last N days')
        parser.add_argument(
            '--limit', type=int, default=None, metavar='N',
            help='Stop after successfully retrieving information for N repositories')
        parser.add_argument(
            '--check-abandoned', action='store_true',
            help='After each snapshot, check whether the repo should be marked abandoned')
        parser.add_argument(
            '--no-collect', action='store_true',
            help='Skip fetch_snapshot_data(); reuse the existing last RepositorySnapshot instead. '
                 'Still prints status and runs --check-abandoned.')
        parser.add_argument(
            '--check-last-commit-older', type=int, default=None, metavar='DAYS',
            help='Only examine repos whose latest snapshot has a last_commit_timestamp '
                 'older than DAYS days. Repos with no snapshots or with enabled=False are skipped.')
        parser.add_argument(
            '--no-agents', action='store_true',
            help='Skip coding-agent co-authorship scan after each snapshot.')
        parser.add_argument(
            '--full-scan', action='store_true',
            help='Force a full commit history scan for coding agents, ignoring the last snapshot commit hash.')
        parser.add_argument(
            '--all-branches', action='store_true',
            help='Scan all branches instead of only the default branch.')
        parser.add_argument(
            '--check-resurrection', action='store_true',
            help='Scan systems tagged "Abandoned" for signs of recent activity and '
                 'create a pending SystemVersion for admin review if any is found.')
        parser.add_argument(
            '--find-first-agent', action='store_true',
            help='Scan repos for the earliest commit that uses a coding agent and '
                 'print the results as CSV. Processes all repos (enabled and disabled). '
                 'Does not write to the database.')
        parser.add_argument(
            '--since', type=str, default=None, metavar='YYYY-MM-DD',
            help='Used with --find-first-agent: do not traverse commits older than this date.')
        parser.add_argument(
            '--activity', action='store_true',
            help='Also collect weekly commit activity from each repo\'s default branch, then '
                 're-rank every repo\'s activity level (High/Medium/Low/Inactive).')
        parser.add_argument(
            '--activity-backfill', type=int, default=None, metavar='WEEKS',
            help='Weeks of history to read on a repo\'s first --activity run '
                 '(default: settings.REPO_ACTIVITY_BACKFILL_WEEKS).')
        parser.add_argument(
            '--classify-only', action='store_true',
            help='Only re-rank activity levels from the stored weekly activity (no git, no API). '
                 'Run this after changing the REPO_ACTIVITY_* settings.')
        return

    def _classify(self):
        """Re-rank every repo's activity level and print how many landed in each."""
        tally = activity.classify_all()
        Level = RepositoryInfo.ActivityLevel
        parts = [f"{Level(level).label}={tally.get(level, 0)}" for level in reversed(Level.values)]
        parts.append(f"unclassified={tally.get(None, 0)}")
        self.stdout.write(self.style.SUCCESS("Activity levels: " + "  ".join(parts)))

    def _collect_activity(self, citation, repo_info, snapshot, *, pull, backfill, rules):
        """Read weekly commit activity for one repo from its local clone."""
        collector = get_collector(citation)
        collector.clone_url(citation.url, pull=pull)
        branch = (snapshot.branch_default_name if snapshot else '') or None
        result = activity.collect_activity(repo_info, collector._repo, branch, backfill_weeks=backfill, rules=rules)
        self.stdout.write(
            f"  activity: {'full' if result.full else 'incremental'} weeks={result.weeks_written}  "
            f"commits_90d={result.commits_last_90d}  commits_1y={result.commits_last_year}  "
            f"agent_1y={result.agent_commits_last_year}  authors_1y={result.authors_last_year}  "
            f"bot_commits={result.bots}  branch={repo_info.activity_branch}"
        )

    def handle(self, *args, **options):

        if options['classify_only']:
            self._classify()
            return

        do_activity = options['activity']
        if do_activity:
            problems = activity.settings_problems()
            if problems:
                for problem in problems:
                    self.stderr.write(f"Invalid setting: {problem}")
                return
            # Loaded once: every repo is split with the same rules (and fingerprint)
            commit_rules = CommitRules.load()
            self.stdout.write(f"Commit rules: {len(commit_rules.agent_rules)} coding agent, "
                              f"{len(commit_rules.bot_rules)} bot")

        versions = (
            SystemVersion.objects
            .filter(is_current=True, sourcerepo_url__isnull=False)
            .select_related('sourcerepo_url', 'system')
            .order_by('system__name')
        )

        if options.get('keyword'):
            keyword = options['keyword'].strip()
            LOG.debug(f"Filtering repos by keyword '{keyword}'")
            if keyword.isdigit():
                versions = versions.filter(system__id=int(keyword))
            else:
                versions = versions.filter(
                    Q(system__name__icontains=keyword) |
                    Q(sourcerepo_url__url__icontains=keyword)
                )

        if options['find_first_agent']:
            since = None
            if options['since']:
                try:
                    since = datetime.datetime.strptime(options['since'], '%Y-%m-%d').replace(tzinfo=datetime.timezone.utc)
                except ValueError:
                    self.stderr.write(f"Invalid --since date: {options['since']!r} (expected YYYY-MM-DD)")
                    return
            self._run_find_first_agent(versions, since=since, limit=options['limit'])
            return

        check_older_days = options['check_last_commit_older']
        if check_older_days is not None:
            cutoff = timezone.now() - datetime.timedelta(days=check_older_days)
            eligible_citation_ids = (
                RepositoryInfo.objects
                .filter(
                    enabled=True,
                    current__isnull=False,
                )
                .filter(
                    Q(current__last_commit_timestamp__lt=cutoff) |
                    Q(current__last_commit_timestamp__isnull=True)
                )
                .values_list('sourcerepo_url_id', flat=True)
            )
            versions = versions.filter(sourcerepo_url_id__in=eligible_citation_ids)
            LOG.debug(
                "--check-last-commit-older=%d: %d eligible repos (cutoff %s)",
                check_older_days, eligible_citation_ids.count(), cutoff.date(),
            )

        ignore_days = options['ignore_last_checked']
        if ignore_days is not None:
            cutoff = timezone.now() - datetime.timedelta(days=ignore_days)
            recently_checked_ids = (
                RepositoryInfo.objects
                .filter(last_snapshot__gte=cutoff)
                .values_list('sourcerepo_url_id', flat=True)
            )
            versions = versions.exclude(sourcerepo_url_id__in=recently_checked_ids)
            LOG.debug(
                "--ignore-last-checked=%d: excluding repos scanned since %s",
                ignore_days, cutoff.date(),
            )
        sleep_secs = options['sleep']
        limit = options['limit']
        do_check_abandoned = options['check_abandoned']
        do_resurrection = options['check_resurrection']
        no_collect = options['no_collect']
        no_agents = options['no_agents']
        full_scan = options['full_scan']
        all_branches = options['all_branches']
        inactivity_weeks = settings.REPO_ACTIVITY_INACTIVE_WEEKS

        # When --check-resurrection is the only active flag, skip snapshot
        # collection for enabled repos and focus solely on abandoned ones.
        resurrection_only = do_resurrection and not do_check_abandoned

        ai_assisted_tag = None
        bot_user = None
        if not no_agents and not resurrection_only:
            try:
                ai_assisted_tag = AttributeOption.objects.get(
                    attribute__slug='tag', slug='ai-assisted'
                )
            except AttributeOption.DoesNotExist:
                LOG.warning("AttributeOption 'ai-assisted' (tag) not found; tag will not be applied")
            try:
                bot_user = get_user_model().objects.get(username=settings.DBDB_BOT_ACCOUNT)
            except Exception as exc:
                LOG.warning("Bot user '%s' not found; ai-assisted tagging will be skipped: %s", settings.DBDB_BOT_ACCOUNT, exc)

        seen_citation_ids: set[int] = set()
        ok = err = skipped = 0
        res_ok = res_err = res_skipped = 0
        first = True

        if not resurrection_only and versions.count() == 0:
            LOG.warning("No systems found!")

        for ver in versions.order_by("system__name"):
            citation = ver.sourcerepo_url
            if citation.id in seen_citation_ids:
                LOG.debug("Skipping duplicate citation: %s", citation.url)
                continue
            seen_citation_ids.add(citation.id)

            repo_info, _ = RepositoryInfo.objects.get_or_create(sourcerepo_url=citation)

            if not repo_info.enabled:
                if do_resurrection:
                    self.stdout.write(f"{ver.system.name}  {citation.url}")
                    try:
                        was_resurrected = check_resurrection(ver.system)
                        if was_resurrected:
                            self.stdout.write("  Flagged for resurrection — pending version created")
                            res_ok += 1
                        else:
                            self.stdout.write("  No recent activity detected")
                            res_skipped += 1
                    except ValueError as exc:
                        LOG.debug("check_resurrection skipped for %s: %s", ver.system.slug, exc)
                        res_skipped += 1
                    except Exception as exc:
                        self.stderr.write(f"  ERROR — {exc}")
                        LOG.exception("check_resurrection failed for %s", ver.system.slug)
                        res_err += 1
                else:
                    LOG.debug("Skipping disabled repo: %s", citation.url)
                    skipped += 1
                continue

            if resurrection_only:
                continue

            if sleep_secs > 0 and not first:
                LOG.debug("Sleeping %d seconds before next repo...", sleep_secs)
                time.sleep(sleep_secs)
            first = False
            self.stdout.write(f"{ver.system.name}  {citation.url}")

            if no_collect:
                snapshot = repo_info.current
                if snapshot is None:
                    self.stderr.write(f"  Skipped — no existing snapshot")
                    skipped += 1
                    continue
                self.stdout.write(f"  (reusing snapshot #{snapshot.id} from {snapshot.created})")
                prev_commit_hash = (snapshot.last_commit_hash or None) if not full_scan else None
                ok += 1
            else:
                prev_snapshot = repo_info.current if repo_info.current_id else None

                try:
                    snap = fetch_snapshot_data(citation, all_branches=all_branches)
                except ValueError as exc:
                    self.stderr.write(f"  Skipped — {exc}")
                    skipped += 1
                    continue
                except Exception as exc:
                    self.stderr.write(f"  ERROR — {exc}")
                    LOG.exception("Failed to fetch repo data for %s", citation.url)
                    err += 1
                    continue

                if prev_snapshot:
                    def _union(new_list, old_list):
                        seen = set(new_list)
                        return new_list + [a for a in old_list if a not in seen]
                    snap.commit_authors = _union(snap.commit_authors, prev_snapshot.commit_authors)
                    snap.pr_authors     = _union(snap.pr_authors,     prev_snapshot.pr_authors)
                    snap.issue_authors  = _union(snap.issue_authors,  prev_snapshot.issue_authors)

                fetch_errors = snap.errors
                for exc in fetch_errors:
                    self.stderr.write(f"  WARNING — partial data: {exc}")
                    LOG.warning("Partial repo data for %s: %s", citation.url, exc)

                if fetch_errors:
                    computed_status = (
                        RepositorySnapshot.Status.ERROR
                        if snap.has_data
                        else RepositorySnapshot.Status.FAILED
                    )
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
                prev_commit_hash = (
                    (prev_snapshot.last_commit_hash or None)
                    if (prev_snapshot and not full_scan)
                    else None
                )
                ok += 1
            self.stdout.write(
                f"  commits={snapshot.commit_count}  "
                f"last_commit={snapshot.last_commit_timestamp}  "
                f"open_prs={snapshot.open_pr_count}  merged_prs={snapshot.merged_pr_count}  "
                f"open_issues={snapshot.open_issue_count}  closed_issues={snapshot.closed_issue_count}  "
                f"stars={snapshot.star_count}  forks={snapshot.fork_count}  "
                f"branches={snapshot.branch_count}  branch_default={snapshot.branch_default_name}  "
                f"status={snapshot.get_status_display()}"
            )

            if snapshot.status == RepositorySnapshot.Status.FAILED:
                recent = list(
                    repo_info.snapshots
                    .order_by('-created')
                    .values_list('status', flat=True)[:_FAILED_DISABLE_THRESHOLD]
                )
                if (
                    len(recent) == _FAILED_DISABLE_THRESHOLD
                    and all(s == RepositorySnapshot.Status.FAILED for s in recent)
                ):
                    repo_info.enabled = False
                    repo_info.save(update_fields=['enabled', 'modified'])
                    self.stderr.write(
                        f"  Disabled {citation.url} — "
                        f"{_FAILED_DISABLE_THRESHOLD} consecutive FAILED snapshots"
                    )

            if do_check_abandoned:
                try:
                    was_abandoned = check_abandoned(
                        ver.system, inactivity_weeks=inactivity_weeks
                    )
                    if was_abandoned:
                        self.stdout.write(
                            f"  Marked as abandoned (no activity in {inactivity_weeks}+ weeks)"
                        )
                except ValueError as exc:
                    LOG.debug("check_abandoned skipped for %s: %s", ver.system.slug, exc)

            if not no_agents:
                try:
                    branch = snapshot.branch_default_name or None
                    agents_found = scan_coding_agents(citation, branch, since_hash=prev_commit_hash, all_branches=all_branches)
                    if agents_found and ai_assisted_tag is not None and bot_user is not None:
                        if not ver.tags.filter(pk=ai_assisted_tag.pk).exists():
                            new_ver = clone_system_version(
                                ver,
                                creator=bot_user,
                                comment="Detected coding agents in source code and added AI tag",
                            )
                            new_ver.tags.add(ai_assisted_tag)
                            finalize_new_version(new_ver, old_logo=ver.logo)
                            self.stdout.write(f"  cloned to v{new_ver.ver} and tagged: {ai_assisted_tag.slug}")
                        else:
                            new_ver = ver
                        for agent, agent_citation in agents_found.items():
                            _, created = SystemVersionCodingAgent.objects.update_or_create(
                                system_version=new_ver,
                                agent=agent,
                                defaults={'citation': agent_citation},
                            )
                            self.stdout.write(
                                f"  coding_agent {'added' if created else 'updated'}: "
                                f"{agent.name}  {agent_citation.url if agent_citation else '(no url)'}"
                            )
                except NoSourceRepository as exc:
                    self.stdout.write(f"  coding agents: skipped ({exc})")
                except Exception as exc:
                    self.stderr.write(f"  WARNING — coding agent scan failed: {exc}")
                    LOG.warning("Coding agent scan failed for %s: %s", citation.url, exc)

            if do_activity:
                try:
                    # Fetch unless the coding-agent scan above already did, or this
                    # is a --no-collect run (read the clones as they are)
                    self._collect_activity(citation, repo_info, snapshot,
                                           pull=no_agents and not no_collect,
                                           backfill=options['activity_backfill'],
                                           rules=commit_rules)
                except NoSourceRepository as exc:
                    self.stdout.write(f"  activity: skipped ({exc})")
                except Exception as exc:
                    self.stderr.write(f"  WARNING — activity collection failed: {exc}")
                    LOG.warning("Activity collection failed for %s: %s", citation.url, exc)

            if limit is not None and ok >= limit:
                self.stdout.write(f"Limit of {limit} reached, stopping.")
                break

        if not resurrection_only:
            self.stdout.write(
                self.style.SUCCESS(f"\nDone: {ok} updated, {skipped} skipped, {err} errors")
            )
            if do_activity:
                self._classify()
        if do_resurrection:
            self.stdout.write(
                self.style.SUCCESS(
                    f"Resurrection check: {res_ok} flagged, {res_skipped} skipped, {res_err} errors"
                )
            )

    def _run_find_first_agent(self, versions, since=None, limit=None):
        from dbdb.core.utils.repository import scan_coding_agent_stats

        seen_citation_ids: set[int] = set()
        agent_results: list[tuple] = []
        scanned = 0

        def _write_csv():
            writer = csv.writer(self.stdout)
            writer.writerow([
                'system_name', 'agent_name', 'total_commits',
                'first_commit_date', 'first_commit_id', 'commits_examined',
            ])
            writer.writerows(agent_results)

        try:
            for ver in versions.order_by('system__name'):
                citation = ver.sourcerepo_url
                if citation.id in seen_citation_ids:
                    continue
                seen_citation_ids.add(citation.id)
                LOG.debug("find-first-agent: scanning %s (%s)", ver.system.name, citation.url)
                try:
                    examined, stats = scan_coding_agent_stats(citation, since=since)
                except Exception as exc:
                    LOG.warning("find-first-agent: scan failed for %s: %s", citation.url, exc)
                    continue
                scanned += 1
                if not stats:
                    LOG.debug("find-first-agent: %s — no agent commits found", ver.system.name)
                for agent, (count, first_dt, first_hexsha) in stats.items():
                    LOG.debug(
                        "find-first-agent: %s | %s | commits=%d | first=%s | sha=%s | examined=%d",
                        ver.system.name, agent.name, count, first_dt.date().isoformat(),
                        first_hexsha, examined,
                    )
                    agent_results.append((
                        ver.system.name,
                        agent.name,
                        count,
                        first_dt.date().isoformat(),
                        first_hexsha,
                        examined,
                    ))
                if limit is not None and scanned >= limit:
                    break
        except KeyboardInterrupt:
            _write_csv()
            raise

        _write_csv()
