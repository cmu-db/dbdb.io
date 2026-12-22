"""Candidate CommitRules for measure.py: edit this list, rerun, and read the report.

Each entry is a dict:

    section  report heading the rule is listed under
    id       short label for the report
    kind     'agent' or 'bot'
    agent    the agent AttributeOption slug (agent rules), '' for bot rules
    target   'author_name', 'author_email', 'trailer', or 'message' (the whole commit
             message; the CommitRule model has no such target yet, so a message rule
             can't be added in the admin until it does)
    key      trailer key regex (trailer rules only), matched with fullmatch
    pattern  value regex, case-insensitive re.search (re.MULTILINE | re.DOTALL for message rules)
    note     why the rule exists

The entries below are the December 2026 proposals that had not been made into CommitRules
when this directory was written; drop the ones the admin already has before measuring.
"""

TRAILER_KEY = r'co-authored?-by|made-with|generated-(?:by|with)|powered-by|ai-author'
ASSISTED_KEY = r'assist(?:ed|ant)-by|ai-assisted-by'
ANY_KEY = f'{TRAILER_KEY}|{ASSISTED_KEY}'

CANDIDATES = [
    # ── existing agents ─────────────────────────────────────────────────
    {'section': 'Existing agents', 'id': 'E1', 'kind': 'agent', 'agent': 'claude', 'target': 'trailer',
     'key': ASSISTED_KEY, 'pattern': r'\bclaude\b', 'note': 'Assisted-by trailers'},
    {'section': 'Existing agents', 'id': 'E2', 'kind': 'agent', 'agent': 'codex', 'target': 'trailer',
     'key': ASSISTED_KEY, 'pattern': r'\bcodex\b', 'note': 'Assisted-by trailers'},
    {'section': 'Existing agents', 'id': 'E3', 'kind': 'agent', 'agent': 'copilot', 'target': 'trailer',
     'key': ASSISTED_KEY, 'pattern': r'\bcopilot\b', 'note': 'Assisted-by trailers'},
    {'section': 'Existing agents', 'id': 'E4', 'kind': 'agent', 'agent': 'gemini', 'target': 'trailer',
     'key': ASSISTED_KEY, 'pattern': r'\bgemini\b', 'note': 'Assisted-by trailers'},
    {'section': 'Existing agents', 'id': 'E5', 'kind': 'agent', 'agent': 'cursor', 'target': 'trailer',
     'key': ASSISTED_KEY, 'pattern': r'\bcursor\b', 'note': 'Assisted-by trailers'},
    {'section': 'Existing agents', 'id': 'E6', 'kind': 'agent', 'agent': 'claude', 'target': 'trailer',
     'key': ANY_KEY, 'pattern': r'^claude[ -](?:code|opus|sonnet|haiku|fable)\b',
     'note': 'Versioned model names with any email'},
    {'section': 'Existing agents', 'id': 'E7', 'kind': 'agent', 'agent': 'claude', 'target': 'trailer',
     'key': r'claude-session', 'pattern': r'claude\.ai/code', 'note': 'Claude Code session links'},
    {'section': 'Existing agents', 'id': 'E8', 'kind': 'agent', 'agent': 'claude', 'target': 'trailer',
     'key': ANY_KEY, 'pattern': r'^[^<]*\bclaude\b[^<]*<[^>]*-bot@', 'note': 'Company Claude bot accounts'},
    {'section': 'Existing agents', 'id': 'E9', 'kind': 'agent', 'agent': 'cursor', 'target': 'author_name',
     'key': '', 'pattern': r'^cursor agent$', 'note': 'Cursor background agent'},
    {'section': 'Existing agents', 'id': 'E10', 'kind': 'agent', 'agent': 'cursor', 'target': 'author_email',
     'key': '', 'pattern': r'@cursor\.(?:com|sh)$', 'note': 'Cursor background agent'},
    {'section': 'Existing agents', 'id': 'E11', 'kind': 'agent', 'agent': 'codex', 'target': 'author_email',
     'key': '', 'pattern': r'^codex@openai\.com$', 'note': 'Codex cloud agent'},
    {'section': 'Existing agents', 'id': 'E12', 'kind': 'agent', 'agent': 'claude', 'target': 'author_email',
     'key': '', 'pattern': r'^yb-csi@yugabyte\.com$', 'note': 'YugabyteDB csi-fix (Claude Opus)'},

    # ── agents with no named product ────────────────────────────────────
    {'section': 'Agents with no named product', 'id': 'G1', 'kind': 'agent', 'agent': '*', 'target': 'author_name',
     'key': '', 'pattern': r'^(?:groene ai|actuele ai|blau-ai|turso agent|perfloop agent|pi-agent|libdb agent|'
                           r'clickgapai|clickgap (?:ai )?bot)$', 'note': 'Named agent accounts'},
    {'section': 'Agents with no named product', 'id': 'G2', 'kind': 'agent', 'agent': '*', 'target': 'trailer',
     'key': r'ai-use', 'pattern': r'level', 'note': 'ReadySet AI-Use: level:N'},
    {'section': 'Agents with no named product', 'id': 'G3', 'kind': 'agent', 'agent': '*', 'target': 'trailer',
     'key': r'disclosure', 'pattern': r'\bAI has assisted\b', 'note': 'YottaDB disclosure trailer'},
    {'section': 'Agents with no named product', 'id': 'G4', 'kind': 'agent', 'agent': '*', 'target': 'trailer',
     'key': ANY_KEY, 'pattern': r'^AI$', 'note': 'Co-authored-by: AI'},
    {'section': 'Agents with no named product', 'id': 'G5', 'kind': 'agent', 'agent': '*', 'target': 'trailer',
     'key': ANY_KEY, 'pattern': r'<[^>]*@openai\.com>', 'note': 'GPT-* <noreply@openai.com>'},

    # ── message body ────────────────────────────────────────────────────
    {'section': 'Message body', 'id': 'M1', 'kind': 'agent', 'agent': 'claude', 'target': 'message', 'key': '',
     'pattern': r'generated with \[?claude code|written (?:by|with) (?:an ai agent \()?claude code|assisted by claude',
     'note': 'Claude Code footers'},
    {'section': 'Message body', 'id': 'M2', 'kind': 'agent', 'agent': 'cursor', 'target': 'message', 'key': '',
     'pattern': r'written by \[cursor', 'note': 'Cursor footer'},
    {'section': 'Message body', 'id': 'M3', 'kind': 'agent', 'agent': 'isaac', 'target': 'message', 'key': '',
     'pattern': r'written by isaac\b', 'note': 'Isaac footer'},
    {'section': 'Message body', 'id': 'M4', 'kind': 'agent', 'agent': 'coderabbit', 'target': 'message', 'key': '',
     'pattern': r'coderabbit-ai-generated', 'note': 'CodeRabbit marker'},
    {'section': 'Message body', 'id': 'M5', 'kind': 'agent', 'agent': 'claude', 'target': 'message', 'key': '',
     'pattern': r'produced fully automatically by csi-fix', 'note': 'YugabyteDB csi-fix'},
    {'section': 'Message body', 'id': 'M6', 'kind': 'agent', 'agent': '*', 'target': 'message', 'key': '',
     'pattern': r'generative ai tooling\?\s*(?:<!--.*?-->\s*)?yes\b', 'note': 'Spark PR template answer'},
    {'section': 'Message body', 'id': 'M7', 'kind': 'bot', 'agent': '', 'target': 'message', 'key': '',
     'pattern': r'\A\[ga-(?:bump-dep|format-pr)\]|\A\[CP\]\[AUTO\]',
     'note': 'Dolt / OceanBase automation under people\'s names'},

    # ── bots ────────────────────────────────────────────────────────────
    {'section': 'Bots', 'id': 'B1', 'kind': 'bot', 'agent': '', 'target': 'author_name', 'key': '',
     'pattern': r'^robot[-_]', 'note': 'robot-* accounts'},
    {'section': 'Bots', 'id': 'B2', 'kind': 'bot', 'agent': '', 'target': 'author_email', 'key': '',
     'pattern': r'^robot[-_@]|^robo@', 'note': 'robot-* accounts'},
    {'section': 'Bots', 'id': 'B3', 'kind': 'bot', 'agent': '', 'target': 'author_name', 'key': '',
     'pattern': r'(?:^|[-_ ])(?:ro)?bot$|\bbuildbot\b|^ydbot$|^roboturso$', 'note': '...bot names'},
    {'section': 'Bots', 'id': 'B4', 'kind': 'bot', 'agent': '', 'target': 'author_email', 'key': '',
     'pattern': r'[-_+.]bot@|^bot@|^[a-z0-9-]*bot@users\.noreply\.github\.com$|\+[a-z0-9-]*bot@users\.noreply',
     'note': '...bot emails'},
    {'section': 'Bots', 'id': 'B5', 'kind': 'bot', 'agent': '', 'target': 'author_name', 'key': '',
     'pattern': r'^elasticsearchmachine$|^jenkins promoter$|^releaser$|release[-_ ]bot|^lance release$|build team$',
     'note': 'Named automation accounts'},
    {'section': 'Bots', 'id': 'B6', 'kind': 'bot', 'agent': '', 'target': 'author_email', 'key': '',
     'pattern': r'^actions?@github\.com$|^teamcity@|^noreply\+\d+@fb\.com$',
     'note': 'GitHub Actions, TeamCity, Meta generated accounts'},
]
