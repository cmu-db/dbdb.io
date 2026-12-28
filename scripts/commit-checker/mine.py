"""Step 2: look for agent and bot signals among the commits the CommitRules left as Other.

Reads <out>/commits.jsonl from collect.py and prints:

  1. the most common trailer keys of Other commits (new attribution keys show up here,
     e.g. Assisted-by, Claude-Session, AI-Use),
  2. the values of AI-looking trailer keys and of Co-authored-by,
  3. message lines that disclose AI use ("Generated with ...", "Written by ...", 🤖),
  4. author identities that look like bots or agents,

and writes <out>/authors.json ([name, email, commits, repos] for every Other author,
most commits first) for llm_check.py.

    uv run python scripts/commit-checker/mine.py output/2027-01-01
"""
import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

# Keys that are almost never attribution; their values are not listed
COMMON_KEYS = {'signed-off-by', 'reviewed-by', 'fixes', 'closes', 'pr-url', 'change-id', 'reviewed-on',
               'tested-by', 'acked-by', 'cc', 'reported-by', 'approved-by', 'see', 'ref', 'refs', 'issue',
               'resolves', 'related', 'suggested-by', 'helped-by', 'author', 'authored-by', 'https', 'http'}
AI_KEY = re.compile(r'ai|llm|agent|assist|generat|model|session|tool|disclos|co-authored?-by|made-with|powered', re.I)
DISCLOSURE = re.compile(r'generated (?:with|by|using)|🤖|written (?:with|by|using)|assisted (?:by|with)|'
                        r'with the help of|ai[- ]generated|drafted (?:with|by)|produced (?:with|by)|'
                        r'prepared with|coding agent|ai agent', re.I)
BOTLIKE = re.compile(r'bot\b|bot@|robot|automat|\bci\b|jenkins|teamcity|buildbot|machine|release|sync|mirror|'
                     r'noreply@(?!users)|no-reply|actions|copybara|service|infra|daemon|changelog|deploy|nightly|'
                     r'autofix|agent|\bai\b|-ai\b|claude|copilot|cursor|codex|gpt|gemini|devin', re.I)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('out', help='Directory holding commits.jsonl')
    parser.add_argument('--top', type=int, default=15, help='Values to list per trailer key')
    args = parser.parse_args()
    out = Path(args.out)

    keys, values, lines = Counter(), defaultdict(Counter), Counter()
    authors, author_repos = Counter(), defaultdict(set)
    total = Counter()
    for line in open(out / 'commits.jsonl'):
        commit = json.loads(line)
        total[commit['kind']] += 1
        if commit['kind'] != 'other':
            continue
        who = (commit['name'], commit['email'])
        authors[who] += 1
        author_repos[who].add(commit['repo'])
        for key, value in commit['trailers']:
            key = key.lower()
            keys[key] += 1
            if key not in COMMON_KEYS and AI_KEY.search(key):
                # mask hashes and long numbers so identical identities group together
                values[key][re.sub(r'[0-9a-f]{12,}|\d{3,}', '#', value)[:100]] += 1
        for text in commit['msg'].splitlines():
            if DISCLOSURE.search(text):
                lines[re.sub(r'\d+', '#', text.strip())[:120]] += 1

    print(f"Commits: Coding Agent={total['agent']:,}  Bot={total['bot']:,}  Other={total['other']:,}\n")
    print("== 1. Most common trailer keys among Other commits")
    print(', '.join(f"{k} {n}" for k, n in keys.most_common(80)))
    print("\n== 2. Values of attribution-looking trailer keys")
    for key in sorted(values, key=lambda k: -sum(values[k].values())):
        if sum(values[key].values()) < 5:
            continue
        print(f"-- {key} ({sum(values[key].values())})")
        for value, n in values[key].most_common(args.top):
            print(f"   {n:>6}  {value}")
    print("\n== 3. Message lines that disclose AI use")
    for text, n in lines.most_common(80):
        print(f"   {n:>6}  {text}")
    print("\n== 4. Bot- or agent-looking author identities (2+ commits)")
    for (name, email), n in authors.most_common():
        if n >= 2 and BOTLIKE.search(f"{name} {email}"):
            print(f"   {n:>6}  {len(author_repos[(name, email)]):>3} repos  {name} <{email}>")

    with open(out / 'authors.json', 'w') as f:
        json.dump([[name, email, n, len(author_repos[(name, email)])] for (name, email), n in authors.most_common()],
                  f, ensure_ascii=False)
    print(f"\n{len(authors):,} distinct Other authors; wrote {out / 'authors.json'}")


if __name__ == '__main__':
    main()
