"""Try the CommitRules on one repository, or create default rules for new coding agents.

    manage.py check_commit_rules duckdb                # hits per rule + Other/Agent/Bot totals
    manage.py check_commit_rules duckdb --verbose      # ...and every matched commit with its rule id
    manage.py check_commit_rules duckdb --weeks 13
    manage.py check_commit_rules --seed-missing        # default rules for agents that have none

Reads the existing local clone (no fetch) and writes nothing except with --seed-missing.
"""
from collections import Counter
from datetime import timedelta

from django.conf import settings
from django.core.management.base import CommandError
from django.utils import timezone

from dbdb.core.management.base import DbdbBaseCommand
from dbdb.core.models import AttributeOption, CommitRule, RepositoryInfo, SystemVersion
from dbdb.core.utils.repositories import activity
from dbdb.core.utils.repositories.rules import AGENT, BOT, OTHER, CommitRules, agent_rule_specs, bot_rule_specs
from dbdb.core.utils.repository import get_collector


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

    def handle(self, *args, **options):
        if options['seed_missing']:
            self._seed_missing()
        if options['slug']:
            self._check(options['slug'], options['weeks'] or settings.REPO_ACTIVITY_BACKFILL_WEEKS,
                        options['verbose'])
        elif not options['seed_missing']:
            raise CommandError("Give a system slug, or --seed-missing")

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
