"""Step 4: measure candidate rules (candidates.py) against the collected commits.

For each candidate, counts the Other commits it would reclassify ("Other hits"),
the already-classified commits it also matches ("already": a bot rule hitting
agent commits changes nothing, since agent rules win), and the top authors and
repos it hits, so false positives stand out. Writes <out>/rules_report.md and
prints it.

    uv run python scripts/commit-checker/measure.py output/2027-01-01
    uv run python scripts/commit-checker/measure.py output/2027-01-01 --only E6,B3 --examples 10
"""
import argparse
import importlib.util
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

# Trailer lines as rules.py parses them, but also indented ones (squashed PR bodies)
INDENTED_TRAILER = re.compile(r'^[ \t]+([A-Za-z0-9][A-Za-z0-9_-]*)[ \t]*:(.+)$', re.MULTILINE)


def load_candidates(path):
    spec = importlib.util.spec_from_file_location('candidates', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.CANDIDATES


def compile_rule(rule):
    flags = re.IGNORECASE | (re.MULTILINE | re.DOTALL if rule['target'] == 'message' else 0)
    return (re.compile(rule['key'], re.IGNORECASE) if rule['target'] == 'trailer' else None,
            re.compile(rule['pattern'], flags))


def matches(rule, key, pattern, commit, trailers):
    target = rule['target']
    if target == 'author_name':
        return bool(pattern.search(commit['name'].strip()))
    if target == 'author_email':
        return bool(pattern.search(commit['email'].strip()))
    if target == 'message':
        return bool(pattern.search(commit['msg']))
    return any(key.fullmatch(k) and pattern.search(v) for k, v in trailers)


def cell(text):
    return str(text).replace('|', '\\|')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('out', help='Directory holding commits.jsonl')
    parser.add_argument('--candidates', default=str(Path(__file__).parent / 'candidates.py'))
    parser.add_argument('--only', default='', help='Comma-separated candidate ids to measure')
    parser.add_argument('--examples', type=int, default=3, help='Top authors to list per rule')
    args = parser.parse_args()
    out = Path(args.out)

    candidates = load_candidates(args.candidates)
    if args.only:
        wanted = set(args.only.split(','))
        candidates = [c for c in candidates if c['id'] in wanted]
    compiled = [(c, *compile_rule(c)) for c in candidates]

    totals, moved = Counter(), Counter()
    hits, already = Counter(), defaultdict(Counter)
    authors, repos = defaultdict(Counter), defaultdict(set)
    for line in open(out / 'commits.jsonl'):
        commit = json.loads(line)
        totals[commit['kind']] += 1
        trailers = [tuple(t) for t in commit['trailers']]
        trailers += [(k, v.strip()) for k, v in INDENTED_TRAILER.findall(commit['msg'])]
        decided = None
        for rule, key, pattern in compiled:
            if not matches(rule, key, pattern, commit, trailers):
                continue
            if commit['kind'] == 'other':
                hits[rule['id']] += 1
                authors[rule['id']][commit['name']] += 1
                repos[rule['id']].add(commit['repo'].rstrip('/').rsplit('/', 1)[-1])
            else:
                already[rule['id']][commit['kind']] += 1
            if decided is None or (decided == 'bot' and rule['kind'] == 'agent'):
                decided = rule['kind']
        if commit['kind'] == 'other' and decided:
            moved[decided] += 1

    lines = [
        f"# Candidate CommitRules measured on {out.name}\n",
        f"Current split: Coding Agent {totals['agent']:,} · Bot {totals['bot']:,} · Other {totals['other']:,}\n",
        f"With every candidate below: **{moved['agent']:,} Other → Coding Agent, {moved['bot']:,} Other → Bot**.\n",
        "`Other hits` = commits now Other that the rule matches; `already` = matches among commits already "
        "classified. Indented trailer lines count as trailers here (rules.py's parser may not read them).\n",
    ]
    section = None
    for rule, _, _ in compiled:
        if rule['section'] != section:
            section = rule['section']
            lines += [f"\n## {section}\n",
                      "| id | kind | agent | target | trailer key | pattern | Other hits | already | top authors |",
                      "|---|---|---|---|---|---|---:|---|---|"]
        top = ', '.join(f"{name} ({n})" for name, n in authors[rule['id']].most_common(args.examples))
        done = ', '.join(f"{k} {v:,}" for k, v in already[rule['id']].items())
        lines.append(f"| {rule['id']} | {rule['kind']} | {rule['agent']} | {rule['target']} | "
                     f"{'`' + cell(rule['key']) + '`' if rule['key'] else ''} | `{cell(rule['pattern'])}` | "
                     f"{hits[rule['id']]:,} | {done} | {cell(top)}; {len(repos[rule['id']])} repos — "
                     f"{cell(rule['note'])} |")
    report = '\n'.join(lines) + '\n'
    (out / 'rules_report.md').write_text(report)
    print(report)
    print(f"Wrote {out / 'rules_report.md'}")


if __name__ == '__main__':
    main()
