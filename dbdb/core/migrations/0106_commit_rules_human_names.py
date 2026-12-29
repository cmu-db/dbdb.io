"""Stop CommitRules from crediting coding agents for people who share their name.

- The default "noreply" trailer rule of every agent no longer counts a GitHub
  user noreply address (<id+login@users.noreply.github.com>, which any person
  can have) unless it is a [bot] account or the agent's own login. It credited
  Isaac for "Isaac Abotsi <abotsi@users.noreply.github.com>" and Devin for
  "Devin Petersohn <devin-petersohn@users.noreply.github.com>".
- Isaac (Databricks) only appears in trailers, as "Isaac <no-reply@databricks.com>"
  or a bare "Isaac", so its exact-name rules, which matched a person committing
  as "Isaac <nasnoisaac@gmail.com>" in 2021-22, are disabled.
- Grok only appears in trailers ("Grok Build ..."), so its author-name rule,
  which matched a Yandex employee committing as "grok" in 2022, is disabled.
- New rules for agent identities no rule matched (found by
  `check_commit_rules --recheck-agents`): Copilot and Cursor committing as the
  author, and Gemini as "Gemini Agent <gemini@google.com>" or the
  gemini-code-assist login (which the noreply rule no longer covers).

Rules an admin has edited since they were seeded are left alone.
"""
import re

from django.db import migrations

_NOREPLY_NOTES = "Trailer names the agent with a noreply/bot email (e.g. versioned model names)"


def _old_noreply(slug):
    return rf'^[^<]*\b{re.escape(slug.lower())}\b[^<]*<[^>]*(?:noreply|no-reply|\[bot\])'


def _new_noreply(slug):
    # A frozen copy of agent_rule_specs()'s noreply rule in dbdb/core/utils/repositories/rules.py
    s = re.escape(slug.lower())
    return (rf'^[^<]*\b{s}\b[^<]*<(?:[^>]*\[bot\]'
            rf'|(?![^>]*users\.noreply\.github\.com)[^>]*(?:noreply|no-reply)'
            rf'|(?:\d+\+)?{s}@users\.noreply\.github\.com>)')


def _exact(slug):
    return rf'(?:{re.escape(slug)})(?: ?\[bot\])?'


# (agent slug, target, seeded pattern, why it's disabled)
_DISABLE = [
    ('isaac', 'author_name', rf'^{_exact("isaac")}$',
     "people commit as 'Isaac' (e.g. Isaac <nasnoisaac@gmail.com> in BusTub, TiDB, RisingWave)"),
    ('isaac', 'trailer', rf'^{_exact("isaac")}\s*<',
     "a co-author named just 'Isaac' is usually a person; the agent is Isaac <no-reply@databricks.com>"),
    ('grok', 'author_name', rf'^{_exact("grok")}$',
     "a person commits as 'grok' (grok@yandex-team.ru in YDB, 2022)"),
]
_DISABLED_NOTE = " (disabled: {})"

_TRAILER_KEY = r'co-authored?-by|made-with|generated-(?:by|with)|powered-by|ai-author'
# (agent slug, spec)
_ADD = [
    ('copilot', {'target': 'author_email', 'trailer_key': '',
                 'pattern': r'^\d+\+copilot@users\.noreply\.github\.com$',
                 'notes': "Copilot's coding agent as the commit author (copilot-swe-agent[bot])"}),
    ('cursor', {'target': 'author_email', 'trailer_key': '', 'pattern': r'^cursoragent@cursor\.com$',
                'notes': "Cursor's agent as the commit author (Cursor Agent)"}),
    ('gemini', {'target': 'trailer', 'trailer_key': _TRAILER_KEY, 'host': False,
                'pattern': r'<(?:\d+\+)?gemini-code-assist(?:\[bot\])?@users\.noreply\.github\.com>',
                'notes': "Gemini Code Assist's GitHub login, under any trailer name"}),
    ('gemini', {'target': 'trailer', 'trailer_key': _TRAILER_KEY, 'host': False,
                'pattern': r'<gemini@google\.com>', 'notes': "Gemini Agent <gemini@google.com>"}),
]


def _noreply_rules(CommitRule, pattern_for):
    for rule in CommitRule.objects.filter(kind='agent', target='trailer', notes=_NOREPLY_NOTES).select_related('agent'):
        yield rule, pattern_for(rule.agent.slug)


def forwards(apps, schema_editor):
    CommitRule = apps.get_model('core', 'CommitRule')
    for rule, _ in _noreply_rules(CommitRule, _old_noreply):
        if rule.pattern == _old_noreply(rule.agent.slug):
            rule.pattern = _new_noreply(rule.agent.slug)
            rule.save(update_fields=['pattern'])
    for slug, target, pattern, why in _DISABLE:
        for rule in CommitRule.objects.filter(agent__slug=slug, target=target, pattern=pattern, enabled=True):
            rule.enabled = False
            rule.notes += _DISABLED_NOTE.format(why)
            rule.save(update_fields=['enabled', 'notes'])
    AttributeOption = apps.get_model('core', 'AttributeOption')
    agents = {a.slug: a for a in AttributeOption.objects.filter(attribute__slug='agent', slug__in=[a for a, _ in _ADD])}
    for slug, spec in _ADD:
        if slug in agents:
            CommitRule.objects.get_or_create(kind='agent', agent=agents[slug], target=spec['target'],
                                             pattern=spec['pattern'], defaults=spec)


def backwards(apps, schema_editor):
    CommitRule = apps.get_model('core', 'CommitRule')
    for rule, _ in _noreply_rules(CommitRule, _new_noreply):
        if rule.pattern == _new_noreply(rule.agent.slug):
            rule.pattern = _old_noreply(rule.agent.slug)
            rule.save(update_fields=['pattern'])
    for slug, target, pattern, why in _DISABLE:
        suffix = _DISABLED_NOTE.format(why)
        for rule in CommitRule.objects.filter(agent__slug=slug, target=target, pattern=pattern, enabled=False):
            rule.enabled = True
            rule.notes = rule.notes.removesuffix(suffix)
            rule.save(update_fields=['enabled', 'notes'])
    for slug, spec in _ADD:
        CommitRule.objects.filter(kind='agent', agent__slug=slug, target=spec['target'], pattern=spec['pattern'],
                                  notes=spec['notes']).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0105_repositoryinfo_source'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
