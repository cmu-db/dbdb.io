"""Try the CommitRules on one repository, or create default rules for new coding agents.

    manage.py check_commit_rules duckdb                # hits per rule + Other/Agent/Bot totals
    manage.py check_commit_rules duckdb --verbose      # ...and every matched commit with its rule id
    manage.py check_commit_rules duckdb --weeks 13
    manage.py check_commit_rules --seed-missing        # default rules for agents that have none
    manage.py check_commit_rules --recheck-agents      # systems' coding agents the rules no longer find
    manage.py check_commit_rules --recheck-agents --apply
    manage.py check_commit_rules --recheck-agents --apply --untag   # ...and drop orphaned ai-assisted tags

Reads the existing local clones (no fetch) and writes nothing except with
--seed-missing or --recheck-agents --apply.
"""
import re
from collections import Counter, defaultdict
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import CommandError
from django.utils import timezone

from dbdb.core.management.base import DbdbBaseCommand
from dbdb.core.models import (
    AttributeOption, CitationUrl, CommitRule, RepositoryInfo, SystemVersion, SystemVersionCodingAgent,
)
from dbdb.core.utils.repositories import activity
from dbdb.core.utils.repositories.rules import (
    AGENT, BOT, OTHER, CommitRules, agent_rule_specs, bot_rule_specs, message_trailers,
)
from dbdb.core.utils.repository import get_collector
from dbdb.core.utils.versions import clone_system_version, finalize_new_version

_AI_TAG = 'ai-assisted'


def _tagged_by(version, tag) -> str | None:
    """Username of whoever created the version that last added *tag* to *version*'s system."""
    tagged = set(SystemVersion.objects.filter(system_id=version.system_id, tags=tag).values_list('pk', flat=True))
    added_by, had_it = None, False
    for pk, username in (SystemVersion.objects.filter(system_id=version.system_id, ver__lte=version.ver)
                         .order_by('ver').values_list('pk', 'creator__username')):
        has_it = pk in tagged
        if has_it and not had_it:
            added_by = username
        had_it = has_it
    return added_by


# The commit hash in a coding agent's citation (GitHub/GitLab /commit/<sha>, SourceForge /ci/<sha>/)
_COMMIT_SHA_RE = re.compile(r'/(?:commit|commits|ci)/([0-9a-f]{7,40})\b')


def collector_branch(version) -> str:
    """The default branch the collector last saw for *version*'s repository ('' if unknown)."""
    info = (RepositoryInfo.objects.filter(sourcerepo_url_id=version.sourcerepo_url_id)
            .select_related('current').first())
    return (info.current.branch_default_name if info and info.current else '') or ''


class Command(DbdbBaseCommand):
    help = "Show how the CommitRules split one repository's commits, or seed rules for new coding agents"

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument('slug', nargs='?', help='System slug whose source repository to check')
        parser.add_argument('--weeks', type=int, default=None,
                            help='Weeks of history to read (default: REPO_ACTIVITY_BACKFILL_WEEKS)')
        parser.add_argument('--verbose', action='store_true',
                            help='List every agent or bot commit with the id of the rule that decided it')
        parser.add_argument('--seed-missing', action='store_true',
                            help='Create the default rules for coding agents (and bots) that have none')
        parser.add_argument('--recheck-agents', action='store_true',
                            help="Re-test each system's coding agents against the current rules, e.g. after "
                                 "fixing a rule that credited the wrong commits. The collector only ever adds agents.")
        parser.add_argument('--apply', action='store_true',
                            help='With --recheck-agents: re-cite or remove the agents that no longer match')
        parser.add_argument('--untag', action='store_true',
                            help="With --recheck-agents: also remove the ai-assisted tag from systems left with "
                                 "no coding agents, when the bot account added it (in a new version)")

    def handle(self, *args, **options):
        for flag in ('apply', 'untag'):
            if options[flag] and not options['recheck_agents']:
                raise CommandError(f"--{flag} only works with --recheck-agents")
        if options['seed_missing']:
            self._seed_missing()
        if options['recheck_agents']:
            self._recheck_agents(options['slug'], options['apply'])
            self._untag_orphans(options['slug'], options['apply'] and options['untag'])
        elif options['slug']:
            self._check(options['slug'], options['weeks'] or settings.REPO_ACTIVITY_BACKFILL_WEEKS,
                        options['verbose'])
        elif not options['seed_missing']:
            raise CommandError("Give a system slug, --seed-missing or --recheck-agents")

    def _seed_missing(self):
        created = 0
        if not CommitRule.objects.filter(kind=CommitRule.Kind.BOT).exists():
            for spec in bot_rule_specs():
                CommitRule.objects.create(**spec)
                created += 1
        for agent in AttributeOption.objects.filter(attribute__slug='agent').order_by('name'):
            if agent.commit_rules.exists():
                continue
            for spec in agent_rule_specs(agent.slug, agent.name):
                CommitRule.objects.create(agent=agent, **spec)
                created += 1
            self.stdout.write(f"Created default rules for {agent.name}")
        self.stdout.write(self.style.SUCCESS(f"{created} rule(s) created"))

    def _recheck_agents(self, slug, apply):
        """Check each current version's coding agents against the commit it cites.

        When the cited commit no longer matches, the repo's default branch is
        scanned again: the agent is re-cited if another commit still credits it,
        else removed. Systems left with no agents keep their AI tag (see _untag_orphans).
        """
        rows = (SystemVersionCodingAgent.objects
                .filter(system_version__is_current=True, citation__isnull=False,
                        system_version__sourcerepo_url__isnull=False)
                .select_related('agent', 'citation', 'system_version__system', 'system_version__sourcerepo_url')
                .order_by('system_version__system__name', 'agent__name'))
        if slug:
            rows = rows.filter(system_version__system__slug=slug)
        rules = CommitRules.load()
        by_version = defaultdict(list)
        for row in rows:
            by_version[row.system_version].append(row)

        checked = stale = recited = removed = unknown = 0
        for version, version_rows in by_version.items():
            name = version.system.name
            try:
                collector = get_collector(version.sourcerepo_url)
                collector.clone_url(version.sourcerepo_url.url, pull=False)
                repo = collector._repo
            except Exception as exc:
                self.stderr.write(f"{name}: skipped ({exc})")
                unknown += len(version_rows)
                continue
            rescan = None
            for row in version_rows:
                checked += 1
                sha = _COMMIT_SHA_RE.search(row.citation.url)
                try:
                    commit = repo.commit(sha.group(1)) if sha else None
                except Exception:
                    commit = None
                if commit is None:
                    self.stdout.write(f"{name}: {row.agent.name} cites {row.citation.url}, "
                                      "which isn't in the local clone (not checked)")
                    unknown += 1
                    continue
                credited = rules.agents(commit.author.name or '', commit.author.email or '',
                                        message_trailers(commit.message), commit.hexsha)
                if row.agent in credited:
                    continue
                stale += 1
                if rescan is None:
                    branch = (collector_branch(version) or None)
                    rescan = collector.get_coding_agent_commits(branch)
                hexsha = rescan.get(row.agent)
                if hexsha:
                    url = collector.get_commit_url(collector_branch(version) or '', hexsha)
                    self.stdout.write(f"{name}: {row.agent.name} no longer matches {commit.hexsha[:12]}; "
                                      f"re-cite {url}")
                    if apply:
                        row.citation, _ = CitationUrl.objects.get_or_create(url=url)
                        row.save(update_fields=['citation'])
                    recited += 1
                else:
                    self.stdout.write(f"{name}: {row.agent.name} no longer matches {commit.hexsha[:12]} "
                                      f"({commit.author.name}, {commit.committed_datetime:%Y-%m-%d}) "
                                      "or any other commit; remove")
                    if apply:
                        row.delete()
                    removed += 1

        verb = '' if apply else ' (dry run: add --apply to change them)'
        self.stdout.write(self.style.SUCCESS(
            f"{checked} agent(s) checked: {stale} no longer match their commit, {recited} re-cited, "
            f"{removed} removed, {unknown} not checked{verb}"))

    def _untag_orphans(self, slug, untag):
        """Current versions tagged ai-assisted that have no coding agents.

        The collector adds the tag (as the bot account, in a new version) when it
        first finds an agent, so once the agents are gone the tag has no evidence
        either. With *untag* a new version drops it, but only where the bot added
        it: a tag an editor added is left alone.
        """
        tag = AttributeOption.objects.filter(attribute__slug='tag', slug=_AI_TAG).first()
        if tag is None:
            return
        versions = (SystemVersion.objects.filter(is_current=True, tags=tag, coding_agent_entries__isnull=True)
                    .select_related('system').order_by('system__name'))
        if slug:
            versions = versions.filter(system__slug=slug)
        bot = settings.DBDB_BOT_ACCOUNT
        bot_user = get_user_model().objects.filter(username=bot).first() if untag else None
        if untag and bot_user is None:
            raise CommandError(f"Bot account {bot!r} (DBDB_BOT_ACCOUNT) not found")
        for version in versions:
            name = version.system.name
            tagger = _tagged_by(version, tag)
            if tagger != bot:
                self.stdout.write(self.style.WARNING(
                    f"{name} has no coding agents but is tagged {_AI_TAG} by {tagger or 'an unknown editor'}; "
                    "left alone"))
            elif untag:
                new_version = clone_system_version(
                    version, creator=bot_user,
                    comment=f"Removed {_AI_TAG} tag: no coding agents remain after rechecking the commit rules")
                new_version.tags.remove(tag)
                finalize_new_version(new_version, old_logo=version.logo)
                self.stdout.write(f"{name}: removed the {_AI_TAG} tag in v{new_version.ver}")
            else:
                self.stdout.write(self.style.WARNING(
                    f"{name} has no coding agents but is still tagged {_AI_TAG} (added by {bot}); "
                    "add --apply --untag to remove it"))

    def _check(self, slug, weeks, verbose):
        version = (SystemVersion.objects
                   .filter(system__slug=slug, is_current=True, sourcerepo_url__isnull=False)
                   .select_related('sourcerepo_url').first())
        if version is None:
            raise CommandError(f"No current version of {slug!r} with a source repository")
        repo_info = (RepositoryInfo.objects.filter(sourcerepo_url_id=version.sourcerepo_url_id)
                     .select_related('current').first())
        branch = (repo_info.current.branch_default_name if repo_info and repo_info.current else '') or None

        collector = get_collector(version.sourcerepo_url)
        collector.clone_url(version.sourcerepo_url.url, pull=False)
        repo = collector._repo
        rev = activity.resolve_default_branch(repo, branch)
        since = timezone.now() - timedelta(weeks=weeks)

        rules = CommitRules.load()
        all_rules = rules.agent_rules + rules.bot_rules
        hits, decided, totals = Counter(), Counter(), Counter()
        for rec in activity.iter_git_log(activity.git_log(repo, rev, since)):
            for rule in all_rules:
                if rule.matches(rec.name, rec.email, rec.trailers):
                    hits[rule.id] += 1
            match = rules.classify(rec.name, rec.email, rec.trailers, rec.sha)
            totals[match.kind] += 1
            if match.rule:
                decided[match.rule.id] += 1
                if verbose:
                    self.stdout.write(f"  {rec.sha[:12]}  {rec.timestamp:%Y-%m-%d}  {match.kind:<5}  "
                                      f"rule #{match.rule.id}  {rec.name} <{rec.email}>")

        self.stdout.write(f"\n{version.sourcerepo_url.url} ({rev}), last {weeks} weeks, "
                          f"{len(all_rules)} enabled rules\n")
        self.stdout.write(f"{'rule':>6}  {'kind':<5}  {'agent':<10}  {'target':<12}  "
                          f"{'hits':>6}  {'decided':>7}  pattern")
        for rule in all_rules:
            agent = rule.agent.slug if rule.agent else ''
            self.stdout.write(f"{'#' + str(rule.id):>6}  {rule.kind:<5}  {agent:<10}  {rule.target:<12}  "
                              f"{hits[rule.id]:>6}  {decided[rule.id]:>7}  {rule.pattern.pattern}")
        total = sum(totals.values())
        self.stdout.write(self.style.SUCCESS(
            f"\n{total:,} commits: Other={totals[OTHER]:,}  Coding Agent={totals[AGENT]:,}  Bot={totals[BOT]:,}"))
        self.stdout.write("hits = commits the rule matches; decided = commits it classified "
                          "(the first matching agent rule, else the first bot rule)")
