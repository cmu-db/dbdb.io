"""Bot and coding-agent commit detection, driven by CommitRule rows (edited in the admin).

    rules = CommitRules.load()          # once per run: enabled rules, compiled
    match = rules.classify(name, email, message_trailers(message), sha)
    match.kind                          # 'agent', 'bot' or 'other'
    rules.agents(name, email, trailers) # {agent AttributeOption: rule} for the scanners

A commit is a Coding Agent commit when any agent rule matches (even if a bot
rule matches too: agents often commit as accounts like "claude[bot]"), else a
Bot commit when any bot rule matches, else Other. Every match is logged at
DEBUG level with the CommitRule id, so `--debug` shows which rule fired.

Host rules belong to editors that run other agents' models (HOST_AGENTS, i.e.
Cursor). When a host rule and another agent's rule match the same trailer, as in
"Generated-by: Cursor Grok 4.6" or "Grok Build <cursoragent@cursor.com>", only
the other agent is credited; "Made-with: Cursor" alone still credits Cursor.

The default rules (seeded by migration 0104, and by `check_commit_rules
--seed-missing` for agents added later) come from bot_rule_specs() and
agent_rule_specs(), which reproduce the hardcoded checks they replaced.
"""
from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass

LOG = logging.getLogger(__name__)

AGENT, BOT, OTHER = 'agent', 'bot', 'other'

# "Key: value" lines anywhere in a commit message; rules decide which keys count
_TRAILER_LINE_RE = re.compile(r'^([A-Za-z0-9][A-Za-z0-9_-]*)[ \t]*:(.+)$', re.MULTILINE)

# Trailer keys that carry agent attribution. Signed-off-by is deliberately left
# out: thousands of people use it as a DCO sign-off.
DEFAULT_TRAILER_KEY = r'co-authored?-by|made-with|generated-(?:by|with)|powered-by|ai-author'

# Coding agents that are editors running other agents' models: their default
# trailer rules are host rules (see CommitRule.host)
HOST_AGENTS = frozenset({'cursor'})


def message_trailers(message: str) -> list[tuple[str, str]]:
    """(key, value) for every "Key: value" line in a commit message, values stripped."""
    return [(key, value.strip()) for key, value in _TRAILER_LINE_RE.findall(message or '')]


# ── default rules ─────────────────────────────────────────────────────────

NOREPLY_NOTES = "Trailer names the agent with a noreply/bot email (e.g. versioned model names)"


def noreply_email(slug: str) -> str:
    """Regex for the rest of a trailer, after '<', that is an agent's noreply or bot address.

    GitHub gives every person who hides their email <id+login@users.noreply.github.com>,
    so that domain only counts for a [bot] account or the agent's own login: it keeps
    "Isaac Abotsi <abotsi@users.noreply.github.com>" from crediting the Isaac agent
    while "Copilot <175728472+Copilot@users.noreply.github.com>" still credits Copilot.
    """
    s = re.escape(slug.lower())
    return (rf'(?:[^>]*\[bot\]'
            rf'|(?![^>]*users\.noreply\.github\.com)[^>]*(?:noreply|no-reply)'
            rf'|(?:\d+\+)?{s}@users\.noreply\.github\.com>)')


def bot_rule_specs() -> list[dict]:
    """The bot rules the old GIT_ACTIVITY_BOT_AUTHORS setting implied: '[bot]' accounts
    plus dependabot, renovate and github-actions, in the author name or email."""
    specs = []
    for token, note in ((r'\[bot\]', "GitHub App accounts"), ('dependabot', ''),
                        ('renovate', ''), ('github-actions', '')):
        for target in ('author_name', 'author_email'):
            specs.append({'kind': BOT, 'target': target, 'trailer_key': '', 'pattern': token, 'notes': note})
    return specs


def agent_rule_specs(slug: str, name: str) -> list[dict]:
    """The rules that reproduce the old hardcoded checks for one coding agent.

    Exact identities (slug or name, optionally with a [bot] suffix) keep human
    names like "Claude Devarenne <claude.d@gmail.com>" from matching; the
    looser slug checks need an email domain or a noreply/bot address.
    """
    s = re.escape(slug.lower())
    names = s if name.lower() == slug.lower() else f'{s}|{re.escape(name.lower())}'
    ident = rf'(?:{names})(?: ?\[bot\])?'
    word = rf'\b{s}\b'
    trailer = {'kind': AGENT, 'target': 'trailer', 'trailer_key': DEFAULT_TRAILER_KEY,
               'host': slug.lower() in HOST_AGENTS}
    return [
        {'kind': AGENT, 'target': 'author_name', 'trailer_key': '', 'pattern': rf'^{ident}$',
         'notes': "Commit author is the agent itself"},
        {**trailer, 'pattern': rf'^{ident}\s*<', 'notes': "Trailer name is exactly the agent"},
        {**trailer, 'pattern': rf'<[^<>@]*@[^<>]*{word}[^<>]*>', 'notes': "Trailer email domain names the agent"},
        {**trailer, 'pattern': rf'^[^<]*{word}[^<]*<{noreply_email(slug)}', 'notes': NOREPLY_NOTES},
        {**trailer, 'pattern': rf'^[^<]*{word}[^<]*$', 'notes': "Bare trailer value (no email) names the agent"},
    ]


# ── matching ──────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Rule:
    """A compiled CommitRule."""
    id: int
    kind: str
    target: str
    agent: object | None        # AttributeOption for agent rules
    key: re.Pattern | None      # trailer rules only
    pattern: re.Pattern
    host: bool = False          # yields to other agents matching the same trailer

    def matches(self, name: str, email: str, trailers: list[tuple[str, str]]) -> bool:
        if self.target == 'author_name':
            return bool(self.pattern.search(name.strip()))
        if self.target == 'author_email':
            return bool(self.pattern.search(email.strip()))
        return any(self.key.fullmatch(k) and self.pattern.search(v) for k, v in trailers)

    def describe(self) -> str:
        return f"CommitRule #{self.id} ({self.kind}/{self.target})"


@dataclass(frozen=True)
class Match:
    kind: str                   # AGENT, BOT or OTHER
    rule: Rule | None = None    # the first rule that decided it


class CommitRules:
    """The enabled CommitRules, compiled once; agent rules are checked before bot rules."""

    def __init__(self, rules: list[Rule], fingerprint: str = ''):
        self.agent_rules = [r for r in rules if r.kind == AGENT]
        self.bot_rules = [r for r in rules if r.kind == BOT]
        self.fingerprint = fingerprint

    def __len__(self):
        return len(self.agent_rules) + len(self.bot_rules)

    @classmethod
    def load(cls) -> CommitRules:
        from dbdb.core.models import CommitRule

        rows = list(CommitRule.objects.filter(enabled=True).select_related('agent').order_by('id'))
        rules = []
        for row in rows:
            try:
                key = re.compile(row.trailer_key, re.IGNORECASE) if row.target == 'trailer' else None
                rules.append(Rule(row.id, row.kind, row.target, row.agent, key,
                                  re.compile(row.pattern, re.IGNORECASE), row.host))
            except re.error as exc:
                # The admin validates regexes, but rows can be written other ways
                LOG.warning("Skipping CommitRule #%d: invalid regex: %s", row.id, exc)
        digest = hashlib.sha1(repr([
            (r.id, r.kind, r.target, r.agent_id, r.trailer_key, r.pattern) for r in rows
        ]).encode()).hexdigest()
        LOG.debug("Loaded %d CommitRules (fingerprint %s)", len(rules), digest[:12])
        return cls(rules, digest)

    def agents(self, name: str, email: str, trailers, sha: str = '') -> dict:
        """{agent: first matching rule} for every coding agent this commit is credited to.

        Trailers are checked one at a time: when a host rule (an editor such as
        Cursor) and another agent's rule match the same trailer, the host's
        match is dropped, so "Generated-by: Cursor Grok 4.6" credits Grok only.
        """
        matched = set()     # ids of the rules that count
        for rule in self.agent_rules:
            if rule.target != 'trailer' and rule.matches(name, email, trailers):
                matched.add(rule.id)
        trailer_rules = [r for r in self.agent_rules if r.target == 'trailer']
        for key, value in trailers:
            hits = [r for r in trailer_rules if r.key.fullmatch(key) and r.pattern.search(value)]
            guests = {r.agent for r in hits if not r.host}
            for rule in hits:
                if rule.host and guests - {rule.agent}:
                    LOG.debug("%s yields to %s in %s trailer %r", rule.describe(),
                              ', '.join(sorted(a.slug for a in guests - {rule.agent})), sha[:12], value)
                    continue
                matched.add(rule.id)

        found = {}
        for rule in self.agent_rules:   # in rule order, so each agent keeps its first rule
            if rule.id in matched and rule.agent not in found:
                found[rule.agent] = rule
                LOG.debug("%s matched %s author=%s agent=%s", rule.describe(), sha[:12], name, rule.agent.slug)
        return found

    def classify(self, name: str, email: str, trailers, sha: str = '') -> Match:
        """AGENT if any agent rule matches, else BOT if any bot rule matches, else OTHER."""
        for rules in (self.agent_rules, self.bot_rules):
            for rule in rules:
                if rule.matches(name, email, trailers):
                    LOG.debug("%s matched %s author=%s", rule.describe(), sha[:12], name)
                    return Match(rule.kind, rule)
        return Match(OTHER)
