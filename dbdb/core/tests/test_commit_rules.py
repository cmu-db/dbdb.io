"""CommitRules: matching, defaults (parity with the old hardcoded checks), model, admin, command, scanners."""
import importlib
import io
import os
import re
import shutil
import tempfile
from datetime import UTC, datetime, timedelta
from unittest import mock

import git
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from dbdb.core.models import (
    Attribute, AttributeOption, CitationUrl, CommitRule, RepositoryInfo, System, SystemVersion,
    SystemVersionCodingAgent,
)
from dbdb.core.utils.repositories.generic import GenericGitCollector
from dbdb.core.utils.repositories.rules import (
    AGENT, BOT, OTHER, CommitRules, Rule, agent_rule_specs, bot_rule_specs, message_trailers,
)

# Migration 0104 starts with a digit, so import it by path
_m0104 = importlib.import_module('dbdb.core.migrations.0104_repository_activity')
_m0106 = importlib.import_module('dbdb.core.migrations.0106_commit_rules_human_names')

# Bot rules the migration seeds: the defaults plus its extra bot rules
SEEDED_BOTS = len(bot_rule_specs()) + sum(1 for slug, spec in _m0104._EXTRA_RULES if slug is None)

AGENTS = [('aider', 'Aider'), ('claude', 'Claude'), ('codex', 'Codex'),
          ('copilot', 'Copilot'), ('cursor', 'Cursor'), ('gemini', 'Gemini')]


def in_memory_rules(agents=()):
    """CommitRules from the default specs without touching the database (for SimpleTestCase)."""
    rules, next_id = [], 1
    options = [(AttributeOption(pk=i + 1, slug=slug, name=name), slug, name) for i, (slug, name) in enumerate(agents)]
    specs = [(None, spec) for spec in bot_rule_specs()]
    specs += [(option, spec) for option, slug, name in options for spec in agent_rule_specs(slug, name)]
    for agent, spec in specs:
        key = re.compile(spec['trailer_key'], re.IGNORECASE) if spec['target'] == 'trailer' else None
        rules.append(Rule(next_id, spec['kind'], spec['target'], agent, key, re.compile(spec['pattern'], re.IGNORECASE),
                          spec.get('host', False)))
        next_id += 1
    return CommitRules(rules, 'test')


def _agent_options():
    attribute, _ = Attribute.objects.get_or_create(slug='agent', defaults={'name': 'Coding Agents'})
    return {slug: AttributeOption.objects.create(attribute=attribute, slug=slug, name=name) for slug, name in AGENTS}


def _seed_agent_rules(options):
    for option in options.values():
        for spec in agent_rule_specs(option.slug, option.name):
            CommitRule.objects.create(agent=option, **spec)


# ── the old hardcoded agent check, kept verbatim to prove the default rules match it ──

_OLD_TRAILER_RE = re.compile(
    r'^(?:co-authored?-by|made-with|generated-(?:by|with)|powered-by|ai-author)\s*:(.+)$',
    re.IGNORECASE | re.MULTILINE)
_OLD_EMAIL_RE = re.compile(r'<[^@]+@([^>]+)>')
_OLD_BOT_EMAIL_RE = re.compile(r'noreply|no-reply|\[bot\]', re.IGNORECASE)


def _old_agent_matches(slug, name, author, message):
    pattern = re.compile(r'\b' + re.escape(slug) + r'\b', re.IGNORECASE)
    ids = {slug.lower(), name.lower(), slug.lower() + '[bot]', slug.lower() + ' [bot]'}
    if author.strip().lower() in ids:
        return True
    for val in _OLD_TRAILER_RE.findall(message):
        val = val.strip()
        if '<' in val:
            if val[:val.index('<')].strip().lower() in ids:
                return True
            m = _OLD_EMAIL_RE.search(val)
            if m and (pattern.search(m.group(1)) or (_OLD_BOT_EMAIL_RE.search(m.group(0)) and pattern.search(val[:val.index('<')].strip().lower()))):
                return True
        elif pattern.search(val):
            return True
    return False


# (author name, commit message) pairs covering every branch of the old check
PARITY_CASES = [
    ('Claude', 'Fix'),
    ('claude[bot]', 'Fix'),
    ('Copilot [bot]', 'Fix'),
    ('Claude Warren', 'Fix'),                                                      # a person named Claude
    ('RZA', 'Fix\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>'),     # versioned model name
    ('RZA', 'Fix\n\nCo-authored-by: Claude <noreply@anthropic.com>'),
    ('RZA', 'Fix\n\nCo-authored-by: Claude Devarenne <claude.devarenne@gmail.com>'),  # a person
    ('RZA', 'Fix\n\nCo-authored-by: Someone <bot@claude.ai>'),                      # email domain
    ('RZA', 'Fix\n\nMade-with: Cursor'),                                            # bare value
    ('RZA', 'Fix\n\nGenerated-with: openGemini tools'),                             # not a word match
    ('RZA', 'Fix\n\nGenerated-by: Gemini CLI'),
    ('RZA', 'Fix\n\nSigned-off-by: Claude <noreply@anthropic.com>'),                # DCO key never counts
    ('RZA', 'Fix\n\nCo-authored-by: copilot-swe-agent[bot] <198982749+Copilot@users.noreply.github.com>'),
    ('RZA', 'Fix\n\nCo-authored-by: aider (gpt-5) <noreply@aider.chat>'),
    ('RZA', 'Fix\n\nAI-Author: Codex'),
    ('RZA', 'Fix\n\nPowered-By : Claude'),
    ('RZA', 'Mentions Claude in the prose: but not as a trailer key we know'),
    ('Codex Team', 'Fix\n\nCo-authored-by: Ghostface <ghostface@wu.example>'),
]


class MessageTrailersTestCase(SimpleTestCase):

    def test_parses_key_value_lines(self):
        message = 'Subject\n\nBody text\nCo-authored-by: GZA <gza@wu.example>\nMade-with : Cursor\n'
        self.assertEqual(message_trailers(message),
                         [('Co-authored-by', 'GZA <gza@wu.example>'), ('Made-with', 'Cursor')])
        self.assertEqual(message_trailers(''), [])


class DefaultRulesTestCase(SimpleTestCase):

    def test_agent_rules_match_the_old_hardcoded_check(self):
        rules = in_memory_rules(AGENTS)
        for author, message in PARITY_CASES:
            found = {a.slug for a in rules.agents(author, 'x@wu.example', message_trailers(message))}
            expected = {slug for slug, name in AGENTS if _old_agent_matches(slug, name, author, message)}
            self.assertEqual(found, expected, (author, message))

    def test_bot_rules_match_the_old_bot_list(self):
        rules = in_memory_rules()
        for name, email, bot in (
                ('dependabot[bot]', '49699333+dependabot[bot]@users.noreply.github.com', True),
                ('Renovate Bot', 'bot@renovateapp.com', True),
                ('GitHub Actions', 'github-actions@github.com', True),
                ('Mr. Robot', 'x[bot]@example.com', True),
                ('Method Man', '12345+methodman@users.noreply.github.com', False),
                ('Inspectah Deck', 'deck@wu.example', False)):
            self.assertEqual(rules.classify(name, email, []).kind, BOT if bot else OTHER, name)

    def test_agent_beats_bot(self):
        rules = in_memory_rules(AGENTS)
        match = rules.classify('claude[bot]', '1+claude[bot]@users.noreply.github.com', [])
        self.assertEqual(match.kind, AGENT)
        self.assertEqual(match.rule.agent.slug, 'claude')

    def test_matches_are_logged_with_the_rule_id(self):
        rules = in_memory_rules(AGENTS)
        with self.assertLogs('dbdb.core.utils.repositories.rules', level='DEBUG') as logs:
            match = rules.classify('dependabot[bot]', 'd@x', [], sha='0123456789abcdef')
        self.assertIn(f'CommitRule #{match.rule.id} (bot/author_name) matched 0123456789ab author=dependabot[bot]',
                      logs.output[0])


class HostAgentTestCase(SimpleTestCase):
    """Cursor's rules are host rules: a model agent named in the same trailer takes the credit."""

    def setUp(self):
        self.rules = in_memory_rules(AGENTS + [('grok', 'Grok')])

    def _credited(self, *trailers, name='Ghostface Killah', email='ghostface@example.com'):
        return sorted(a.slug for a in self.rules.agents(name, email, list(trailers)))

    def test_default_cursor_trailer_rules_are_host_rules(self):
        self.assertTrue(all(spec['host'] for spec in agent_rule_specs('cursor', 'Cursor') if spec['target'] == 'trailer'))
        self.assertFalse(any(spec.get('host') for spec in agent_rule_specs('claude', 'Claude')))

    def test_model_in_the_same_trailer_takes_the_credit(self):
        self.assertEqual(self._credited(('Generated-by', 'Cursor Grok 4.6')), ['grok'])
        self.assertEqual(self._credited(('Generated-by', 'Cursor (Claude Opus 5.5, Grok 4.7)')), ['claude', 'grok'])
        self.assertEqual(self._credited(('Generated-by', 'Cursor (Gemini 4 Neon)')), ['gemini'])

    def test_cursor_alone_keeps_the_credit(self):
        self.assertEqual(self._credited(('Made-with', 'Cursor')), ['cursor'])
        self.assertEqual(self._credited(('Co-authored-by', 'Cursor <cursoragent@cursor.com>')), ['cursor'])
        self.assertEqual(self._credited(('Generated-by', 'Cursor (Auto)')), ['cursor'])

    def test_separate_trailers_credit_both(self):
        self.assertEqual(self._credited(('Co-authored-by', 'Cursor <cursoragent@cursor.com>'),
                                        ('Co-authored-by', 'Claude <noreply@anthropic.com>')), ['claude', 'cursor'])

    def test_commit_is_still_a_coding_agent_commit(self):
        match = self.rules.classify('Inspectah Deck', 'deck@example.com', [('Generated-by', 'Cursor Grok 4.6')])
        self.assertEqual(match.kind, AGENT)

    def test_yield_is_logged(self):
        with self.assertLogs('dbdb.core.utils.repositories.rules', level='DEBUG') as logs:
            self._credited(('Generated-by', 'Cursor Grok 4.6'))
        self.assertTrue(any('yields to grok' in line for line in logs.output), logs.output)


class CommitRuleModelTestCase(TestCase):

    def setUp(self):
        self.claude = _agent_options()['claude']

    def _errors(self, **fields):
        with self.assertRaises(ValidationError) as ctx:
            CommitRule(**fields).full_clean()
        return ctx.exception.message_dict

    def test_validation(self):
        self.assertIn('pattern', self._errors(kind='bot', target='author_name', pattern='[unclosed'))
        self.assertIn('trailer_key', self._errors(kind='agent', agent=self.claude, target='trailer',
                                                  trailer_key='co-(by', pattern='claude'))
        self.assertIn('trailer_key', self._errors(kind='agent', agent=self.claude, target='trailer', pattern='x'))
        self.assertIn('trailer_key', self._errors(kind='bot', target='author_name', trailer_key='x', pattern='x'))
        self.assertIn('agent', self._errors(kind='agent', target='author_name', pattern='claude'))
        self.assertIn('agent', self._errors(kind='bot', agent=self.claude, target='author_name', pattern='x'))
        self.assertIn('host', self._errors(kind='bot', target='author_name', pattern='x', host=True))
        self.assertIn('host', self._errors(kind='agent', agent=self.claude, target='author_email',
                                           pattern='x', host=True))
        CommitRule(kind='agent', agent=self.claude, target='trailer', trailer_key='co-authored-by',
                   pattern='claude').full_clean()   # valid

    def test_seeded_bot_rules(self):
        # Migration 0104 seeds the default bot rules plus its extra bot rules
        # (the test database has no 'agent' Attribute, so no coding agents or their rules)
        self.assertEqual(CommitRule.objects.filter(kind=CommitRule.Kind.BOT).count(), SEEDED_BOTS)
        self.assertTrue(CommitRule.objects.filter(pattern=r'^flakyclaw@pingcap\.com$', kind='bot').exists())

    def test_migration_adds_new_agents_with_rules(self):
        # Re-run 0104's data steps now that the 'agent' Attribute exists, as on a real database
        CommitRule.objects.all().delete()
        _m0104.add_coding_agents(apps, None)
        _m0104.add_coding_agents(apps, None)    # idempotent
        new = AttributeOption.objects.filter(attribute__slug='agent', slug__in=[a[0] for a in _m0104._NEW_AGENTS])
        self.assertEqual(new.count(), len(_m0104._NEW_AGENTS))
        self.assertTrue(all(option.icon.startswith('fa-') for option in new))
        _m0104.seed_commit_rules(apps, None)
        rules = CommitRules.load()
        cases = [
            ('Ghostface', 'g@x', [('Co-authored-by', 'Mistral Vibe <vibe@mistral.ai>')], 'mistral-vibe'),
            ('Ghostface', 'g@x', [('Co-authored-by', 'Vibe Nuage Agent <vibe@mistral.ai>')], 'mistral-vibe'),
            ('Raekwon', 'r@x', [('Co-authored-by', 'TRAE CLI <traecli@bytedance.com>')], 'trae'),
            ('Raekwon', 'r@x', [('Amp-Thread-ID', 'https://ampcode.com/threads/T-1')], 'amp'),
            ('Devin AI', 'devin@example.com', [], 'devin'),
            ('Method Man', 'm@x', [('Co-authored-by', 'Isaac <no-reply@databricks.com>')], 'isaac'),
            ('Method Man', 'm@x', [('Generated-by', 'Kiro CLI')], 'kiro'),
            ('Method Man', 'm@x', [('Co-authored-by', 'Junie <junie@jetbrains.com>')], 'junie'),
            ('U-God', 'u@x', [('Generated-by', 'Grok Build (Auto agent)')], 'grok'),
            ('U-God', 'u@x', [('Co-authored-by', 'Grok')], 'grok'),
            ('Groene AI', '270696204+groeneai@users.noreply.github.com', [], 'groeneai'),
            ('Masta Killa', 'ci-robots+groeneai_bot@clickhouse.com', [], 'groeneai'),
            ('Masta Killa', 'mk@x', [('Co-authored-by', 'Groene AI <ci-robots+groeneai_bot@clickhouse.com>')],
             'groeneai'),
        ]
        for name, email, trailers, slug in cases:
            match = rules.classify(name, email, trailers)
            self.assertEqual((match.kind, match.rule.agent.slug), (AGENT, slug), (name, trailers))
        self.assertEqual(rules.classify('flaky-claw', 'flakyclaw@pingcap.com', []).kind, BOT)
        self.assertEqual(rules.classify('Isaac Hayes', 'isaac@example.com', []).kind, OTHER)

        # Cursor's seeded trailer rules are host rules, so Grok takes the credit
        # even when Grok Build signs with Cursor's email
        cursor_rules = CommitRule.objects.filter(agent__slug='cursor')
        self.assertTrue(cursor_rules.filter(target='trailer').exists())
        self.assertFalse(cursor_rules.filter(target='trailer', host=False).exists())
        for trailer in ('Grok Build <cursoragent@cursor.com>', 'Cursor Grok 4.6'):
            credited = rules.agents('U-God', 'u@x', [('Co-authored-by', trailer)])
            self.assertEqual([a.slug for a in credited], ['grok'], trailer)
        credited = rules.agents('U-God', 'u@x', [('Co-authored-by', 'Cursor <cursoragent@cursor.com>')])
        self.assertEqual([a.slug for a in credited], ['cursor'])
        # Groene AI commits co-authored by Claude credit both agents
        credited = rules.agents('Groene AI', '270696204+groeneai@users.noreply.github.com',
                                [('Co-Authored-By', 'Claude Opus 5.5 <noreply@anthropic.com>')])
        self.assertEqual(sorted(a.slug for a in credited), ['claude', 'groeneai'])
        # xAI employees and Elasticsearch's GROK processor are not Grok commits
        self.assertEqual(rules.classify('Mikhail', 'm@x.ai', [('Signed-off-by', 'Mikhail <m@x.ai>')]).kind, OTHER)

    def test_migration_stops_crediting_people_named_like_agents(self):
        # 0104's seeded rules, then 0106's fixes, as on a real database
        CommitRule.objects.all().delete()
        _m0104.add_coding_agents(apps, None)
        _m0104.seed_commit_rules(apps, None)
        edited = CommitRule.objects.get(agent__slug='devin', notes=_m0106._NOREPLY_NOTES)
        edited.pattern += '|ghostface'     # an admin's edit is left alone
        edited.save()
        people = [
            ('Isaac', 'nasnoisaac@gmail.com', []),
            ('Method Man', 'm@x', [('Co-authored-by', 'Isaac <nasnoisaac@gmail.com>')]),
            ('Method Man', 'm@x', [('Co-authored-by', 'Isaac Abotsi <abotsi@users.noreply.github.com>')]),
            ('Method Man', 'm@x', [('Co-authored-by', 'Isaac T Wong <20441794+isaactwong@users.noreply.github.com>')]),
            ('grok', 'grok@yandex-team.ru', []),
        ]
        before = CommitRules.load()
        self.assertTrue(all(before.classify(*person).kind == AGENT for person in people))

        _m0106.forwards(apps, None)
        rules = CommitRules.load()
        for person in people:
            self.assertEqual(rules.classify(*person).kind, OTHER, person)
        for name, email, trailers, slug in [
                ('Method Man', 'm@x', [('Co-authored-by', 'Isaac <no-reply@databricks.com>')], 'isaac'),
                ('Method Man', 'm@x', [('Generated-by', 'Isaac (Claude Opus 5.5)')], 'isaac'),
                ('U-God', 'u@x', [('Generated-by', 'Grok Build (Auto agent)')], 'grok'),
                ('RZA', 'r@x', [('Co-authored-by', 'Copilot <175728472+Copilot@users.noreply.github.com>')], 'copilot'),
                ('RZA', 'r@x', [('Co-authored-by', 'Devin <1+devin-ai-integration[bot]@users.noreply.github.com>')],
                 'devin'),
                ('RZA', 'r@x', [('Co-authored-by', 'Claude Opus 5.5 <noreply@anthropic.com>')], 'claude'),
                ('copilot-swe-agent[bot]', '198982749+Copilot@users.noreply.github.com', [], 'copilot'),
                ('Cursor Agent', 'cursoragent@cursor.com', [], 'cursor'),
                ('RZA', 'r@x', [('Co-authored-by', 'Gemini 4 Neon <200291788+gemini-code-assist@users.noreply.github.com>')],
                 'gemini'),
                ('RZA', 'r@x', [('Co-authored-by', 'Gemini Agent <gemini@google.com>')], 'gemini')]:
            self.assertIn(slug, {a.slug for a in rules.agents(name, email, trailers)}, trailers)
        edited.refresh_from_db()
        self.assertTrue(edited.pattern.endswith('|ghostface'))
        self.assertIn('disabled:', CommitRule.objects.get(agent__slug='grok', target='author_name').notes)
        # Fresh defaults match what the migration writes
        for slug in ('isaac', 'copilot'):
            spec = next(s for s in agent_rule_specs(slug, slug) if s['notes'] == _m0106._NOREPLY_NOTES)
            self.assertEqual(spec['pattern'], _m0106._new_noreply(slug))

        _m0106.backwards(apps, None)
        self.assertEqual(CommitRules.load().fingerprint, before.fingerprint)

    def test_fingerprint_follows_enabled_rule_changes(self):
        before = CommitRules.load().fingerprint
        rule = CommitRule.objects.filter(kind='bot').first()
        rule.notes = 'Only a note'
        rule.save()
        self.assertEqual(CommitRules.load().fingerprint, before)
        rule.pattern = 'cappadonna'
        rule.save()
        changed = CommitRules.load().fingerprint
        self.assertNotEqual(changed, before)
        rule.enabled = False
        rule.save()
        self.assertNotEqual(CommitRules.load().fingerprint, changed)

    def test_invalid_rows_are_skipped_when_loading(self):
        CommitRule.objects.create(kind='bot', target='author_name', pattern='[broken')   # bypasses clean()
        with self.assertLogs('dbdb.core.utils.repositories.rules', level='WARNING'):
            rules = CommitRules.load()
        self.assertEqual(len(rules.bot_rules), SEEDED_BOTS)


class CommitRuleAdminTestCase(TestCase):
    fixtures = ['adminuser.json']

    def setUp(self):
        self.client.force_login(get_user_model().objects.get(username='admin'))
        self.options = _agent_options()
        _seed_agent_rules({'claude': self.options['claude']})

    def test_changelist_and_filters(self):
        url = reverse('admin:core_commitrule_changelist')
        self.assertEqual(self.client.get(url).status_code, 200)
        for query, count in (({'kind__exact': 'bot'}, SEEDED_BOTS),
                             ({'kind__exact': 'agent'}, 5),
                             ({'agent__id__exact': self.options['claude'].pk}, 5),
                             ({'enabled__exact': '0'}, 0)):
            response = self.client.get(url, query)
            self.assertEqual(response.context['cl'].result_count, count, query)

    def test_change_form_and_validation(self):
        rule = CommitRule.objects.filter(kind='agent').first()
        self.assertEqual(self.client.get(reverse('admin:core_commitrule_change', args=[rule.pk])).status_code, 200)
        add = reverse('admin:core_commitrule_add')
        self.assertEqual(self.client.get(add).status_code, 200)
        form = {'kind': 'agent', 'target': 'author_name', 'pattern': '[bad', 'enabled': 'on', 'notes': ''}
        response = self.client.post(add, form)
        self.assertContains(response, 'Invalid regular expression')
        self.assertContains(response, 'Coding Agent rules need an agent')
        form.update(pattern=r'^ghostface$', agent=self.options['gemini'].pk)
        self.assertEqual(self.client.post(add, form).status_code, 302)
        self.assertTrue(CommitRule.objects.filter(pattern='^ghostface$', agent=self.options['gemini']).exists())


class _RepoMixin:

    def _repo(self, commits):
        path = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, path, ignore_errors=True)
        repo = git.Repo.init(path, initial_branch='main')
        for when, name, email, message in commits:
            self._commit(repo, when, name, email, message)
        return repo

    @staticmethod
    def _commit(repo, when, name, email, message):
        # Explicit identity: CI runners have no git user.name/user.email configured
        stamp = f'@{int(when.timestamp())} +0000'
        with repo.git.custom_environment(
                GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email, GIT_AUTHOR_DATE=stamp,
                GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email, GIT_COMMITTER_DATE=stamp):
            repo.git.commit('--allow-empty', '-m', message)


class ScannerTestCase(_RepoMixin, TestCase):
    """The coding-agent scanners read the same CommitRules as activity collection."""

    def setUp(self):
        self.options = _agent_options()
        _seed_agent_rules(self.options)
        now = datetime.now(tz=UTC)
        self.repo = self._repo([
            (now - timedelta(days=30), 'RZA', 'rza@wu.example', 'Start'),
            (now - timedelta(days=20), 'RZA', 'rza@wu.example', 'A\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>'),
            (now - timedelta(days=10), 'GZA', 'gza@wu.example', 'B\n\nMade-with: Cursor'),
            (now - timedelta(days=5), 'claude[bot]', '1+claude[bot]@users.noreply.github.com', 'C'),
        ])
        self.collector = GenericGitCollector()
        self.collector._repo = self.repo

    def test_stats_first_and_latest(self):
        examined, stats = self.collector.get_coding_agent_stats()
        self.assertEqual(examined, 4)
        self.assertEqual({a.slug: v[0] for a, v in stats.items()}, {'claude': 2, 'cursor': 1})
        first = self.collector.get_first_coding_agent_commit()
        self.assertEqual(first[1], 'Claude')
        latest = self.collector.get_coding_agent_commits('main')
        self.assertEqual(latest[self.options['claude']], self.repo.head.commit.hexsha)

    def test_disabled_rules_stop_matching(self):
        CommitRule.objects.filter(agent=self.options['cursor']).update(enabled=False)
        _, stats = self.collector.get_coding_agent_stats()
        self.assertEqual({a.slug for a in stats}, {'claude'})


class RefetchTestCase(_RepoMixin, TestCase):
    """Re-using a clone moves its local branch to origin, so new upstream commits are scanned."""

    def test_refetch_moves_local_branch(self):
        options = _agent_options()
        _seed_agent_rules(options)
        now = datetime.now(tz=UTC)
        upstream = self._repo([(now - timedelta(days=9), 'RZA', 'rza@wu.example', 'Start')])
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        url = f'file://{upstream.working_dir}'
        with self.settings(DBDB_SOURCEREPO_DIRECTORY=root):
            GenericGitCollector().clone_url(url)
            self._commit(upstream, now, 'RZA', 'rza@wu.example',
                         'A\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>')
            collector = GenericGitCollector()
            collector.clone_url(url)
            self.assertEqual(collector._repo.head.commit.hexsha, upstream.head.commit.hexsha)
            self.assertEqual(collector.get_coding_agent_commits('main'),
                             {options['claude']: upstream.head.commit.hexsha})
            self.assertFalse(collector.sync_local_branch())

            # HEAD on a branch origin doesn't have (e.g. an unborn master): switch to origin/HEAD's
            collector._repo.git.symbolic_ref('HEAD', 'refs/heads/cappadonna')
            self.assertTrue(collector.sync_local_branch())
            self.assertEqual(collector._repo.active_branch.name, 'main')
            self.assertEqual(collector._repo.head.commit.hexsha, upstream.head.commit.hexsha)

            # HEAD naming an invalid ref, as a failed clone checkout leaves it
            with open(os.path.join(collector._repo.git_dir, 'HEAD'), 'w') as fh:
                fh.write('ref: refs/heads/.invalid\n')
            self.assertTrue(collector.sync_local_branch())
            self.assertEqual(collector._repo.active_branch.name, 'main')

            # A truly detached HEAD is left alone
            collector._repo.git.checkout('--quiet', '--detach', 'HEAD~1')
            self.assertFalse(collector.sync_local_branch())

    def test_refetch_prunes_deleted_branch_blocking_new_one(self):
        upstream = self._repo([(datetime.now(tz=UTC), 'Method Man', 'meth@wu.example', 'Tical')])
        upstream.git.branch('inspectah/deck')
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        url = f'file://{upstream.working_dir}'
        with self.settings(DBDB_SOURCEREPO_DIRECTORY=root):
            GenericGitCollector().clone_url(url)
            # Upstream deletes "inspectah/deck" and creates "inspectah/deck/uncontrolled"
            upstream.git.branch('-D', 'inspectah/deck')
            upstream.git.branch('inspectah/deck/uncontrolled')
            collector = GenericGitCollector()
            collector.clone_url(url)
            names = {r.name for r in collector._repo.remotes.origin.refs}
            self.assertIn('origin/inspectah/deck/uncontrolled', names)
            self.assertNotIn('origin/inspectah/deck', names)

    def test_commit_only_fetch_is_recloned(self):
        upstream = self._repo([(datetime.now(tz=UTC), 'GZA', 'gza@wu.example', 'Liquid Swords')])
        sha = upstream.head.commit.hexsha
        upstream.git.config('uploadpack.allowReachableSHA1InWant', 'true')
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        url = f'file://{upstream.working_dir}'
        with self.settings(DBDB_SOURCEREPO_DIRECTORY=root):
            GenericGitCollector().clone_url(url, commit=sha)
            again = GenericGitCollector()
            again.clone_url(url, commit=sha)     # still commit-only: fetched in place
            self.assertEqual(again._repo.commit(sha).message, 'Liquid Swords\n')
            self.assertEqual(again._repo.remotes, [])
            full = GenericGitCollector()
            full.clone_url(url)
            self.assertEqual([r.name for r in full._repo.remotes], ['origin'])
            self.assertEqual(full._repo.head.commit.hexsha, sha)


class CheckCommitRulesCommandTestCase(_RepoMixin, TestCase):
    fixtures = ['adminuser.json']

    def setUp(self):
        self.options = _agent_options()

    def test_seed_missing_only_fills_gaps(self):
        _seed_agent_rules({'claude': self.options['claude']})
        out = io.StringIO()
        call_command('check_commit_rules', '--seed-missing', stdout=out)
        self.assertEqual(CommitRule.objects.filter(kind='agent').count(), 5 * len(AGENTS))
        self.assertNotIn('Created default rules for Claude', out.getvalue())
        self.assertIn('Created default rules for Gemini', out.getvalue())
        self.assertEqual(CommitRule.objects.filter(kind='bot').count(), SEEDED_BOTS)   # already there

    def test_report_for_one_repo(self):
        _seed_agent_rules(self.options)
        admin = get_user_model().objects.get(username='admin')
        system = System.objects.create(name='Shaolin DB', slug='shaolin-db')
        citation = CitationUrl.objects.create(url='https://github.com/wu-tang/shaolin')
        RepositoryInfo.objects.create(sourcerepo_url=citation)
        SystemVersion.objects.create(system=system, is_current=True, approved=True, creator=admin,
                                     sourcerepo_url=citation)
        now = datetime.now(tz=UTC)
        repo = self._repo([
            (now - timedelta(days=3), 'RZA', 'rza@wu.example', 'A\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>'),
            (now - timedelta(days=2), 'dependabot[bot]', 'd[bot]@users.noreply.github.com', 'Bump'),
            (now - timedelta(days=1), 'GZA', 'gza@wu.example', 'By hand'),
        ])
        collector = mock.Mock(_repo=repo)
        out = io.StringIO()
        with mock.patch('dbdb.core.management.commands.check_commit_rules.get_collector', return_value=collector):
            call_command('check_commit_rules', 'shaolin-db', '--verbose', stdout=out)
        text = out.getvalue()
        collector.clone_url.assert_called_once_with('https://github.com/wu-tang/shaolin', pull=False)
        self.assertIn('3 commits: Other=1  Coding Agent=1  Bot=1', text)
        noreply_rule = CommitRule.objects.get(agent=self.options['claude'], pattern__contains='noreply')
        self.assertIn(f'agent  rule #{noreply_rule.pk}  RZA <rza@wu.example>', text)
        self.assertRegex(text, rf'#{noreply_rule.pk}\s+agent\s+claude\s+trailer\s+1\s+1')

    def test_recheck_agents_recites_or_removes_stale_agents(self):
        _seed_agent_rules(self.options)
        admin = get_user_model().objects.get(username='admin')
        system = System.objects.create(name='Shaolin DB', slug='shaolin-db')
        citation = CitationUrl.objects.create(url='https://github.com/wu-tang/shaolin')
        version = SystemVersion.objects.create(system=system, is_current=True, approved=True, creator=admin,
                                               sourcerepo_url=citation)
        now = datetime.now(tz=UTC)
        repo = self._repo([
            (now - timedelta(days=3), 'Claude', 'claude.person@wu.example', 'By a person'),
            (now - timedelta(days=2), 'RZA', 'rza@wu.example', 'A\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>'),
            (now - timedelta(days=1), 'GZA', 'gza@wu.example', 'By hand\n\nMade-with: Cursor'),
        ])
        person, agent_commit, cursor_commit = (c.hexsha for c in reversed(list(repo.iter_commits('HEAD'))))

        def cite(slug, sha):
            url, _ = CitationUrl.objects.get_or_create(url=f'https://github.com/wu-tang/shaolin/commit/{sha}')
            return SystemVersionCodingAgent.objects.create(system_version=version, agent=self.options[slug],
                                                           citation=url)
        claude = cite('claude', person)     # wrong commit, but another one credits Claude
        cite('gemini', person)              # nothing credits Gemini
        cite('cursor', cursor_commit)       # still right
        # The person's commit used to match Claude; the rule is now disabled
        CommitRule.objects.filter(agent=self.options['claude'], target='author_name').update(enabled=False)

        collector = GenericGitCollector()
        collector._repo = repo
        collector.clone_url = mock.Mock()
        collector.get_commit_url = lambda branch, sha: f'https://github.com/wu-tang/shaolin/commit/{sha}'
        target = 'dbdb.core.management.commands.check_commit_rules.get_collector'
        with mock.patch(target, return_value=collector):
            out = io.StringIO()
            call_command('check_commit_rules', '--recheck-agents', stdout=out)
            self.assertIn('3 agent(s) checked: 2 no longer match their commit, 1 re-cited, 1 removed', out.getvalue())
            self.assertIn('(dry run', out.getvalue())
            self.assertEqual(SystemVersionCodingAgent.objects.filter(system_version=version).count(), 3)

            call_command('check_commit_rules', '--recheck-agents', '--apply', stdout=io.StringIO())
        self.assertEqual(sorted(SystemVersionCodingAgent.objects.filter(system_version=version)
                                .values_list('agent__slug', flat=True)), ['claude', 'cursor'])
        claude.refresh_from_db()
        self.assertTrue(claude.citation.url.endswith(agent_commit))

        with self.assertRaises(CommandError):
            call_command('check_commit_rules', '--apply')
        with self.assertRaises(CommandError):
            call_command('check_commit_rules', '--untag')

    def test_untag_only_removes_the_bots_tag(self):
        from dbdb.core.utils.versions import clone_system_version
        admin = get_user_model().objects.get(username='admin')
        bot = get_user_model().objects.create(username='dbdb-bot')
        tags, _ = Attribute.objects.get_or_create(slug='tag', defaults={'name': 'Tags'})
        ai = AttributeOption.objects.create(attribute=tags, slug='ai-assisted', name='AI Assisted')
        current = {}
        for name, tagger in (('Shaolin DB', bot), ('Wu Tang DB', admin)):
            system = System.objects.create(name=name, slug=name.lower().replace(' ', '-'))
            first = SystemVersion.objects.create(system=system, is_current=True, approved=True, creator=admin)
            tagged = clone_system_version(first, creator=tagger, comment='Tagged')
            tagged.tags.add(ai)
            current[system.slug] = clone_system_version(tagged, creator=admin, comment='Later edit')

        out = io.StringIO()
        call_command('check_commit_rules', '--recheck-agents', '--untag', stdout=out)   # no --apply: dry run
        self.assertIn('Shaolin DB has no coding agents but is still tagged ai-assisted (added by dbdb-bot)',
                      out.getvalue())
        self.assertIn('Wu Tang DB has no coding agents but is tagged ai-assisted by admin; left alone', out.getvalue())
        self.assertEqual(SystemVersion.objects.filter(system__slug='shaolin-db').count(), 3)

        call_command('check_commit_rules', '--recheck-agents', '--apply', '--untag', stdout=io.StringIO())
        shaolin = SystemVersion.objects.get(system__slug='shaolin-db', is_current=True)
        self.assertEqual(shaolin.ver, current['shaolin-db'].ver + 1)
        self.assertEqual(shaolin.creator, bot)
        self.assertFalse(shaolin.tags.filter(pk=ai.pk).exists())
        wutang = SystemVersion.objects.get(system__slug='wu-tang-db', is_current=True)
        self.assertEqual(wutang.pk, current['wu-tang-db'].pk)
        self.assertTrue(wutang.tags.filter(pk=ai.pk).exists())
