"""Step 3: ask a local LLM (ollama) for a second opinion on commits the CommitRules left as Other.

Two passes, each resumable (results are appended, and a rerun skips what is done):

  authors   Every Other author with at least --min-commits commits, 25 per prompt,
            with three sample subjects. Writes <out>/llm_authors.jsonl with the
            non-human ones: {"name", "email", "n", "kind": "bot|agent", "why"}.

  commits   Other commits whose message mentions an AI tool (one per repo+author, up
            to --hinted), plus --random random Other commits as a control. Writes
            <out>/llm_commits.jsonl: {"repo", "sha", "name", "email", "hinted",
            "kind": "agent|bot|human", "tool", "evidence"}.

    uv run python scripts/commit-checker/llm_check.py output/2027-01-01 authors
    uv run python scripts/commit-checker/llm_check.py output/2027-01-01 commits
    uv run python scripts/commit-checker/llm_check.py output/2027-01-01 summary

The LLM is wrong often enough (people with corporate emails, scripted dependency
bumps) that every result needs a human look before it becomes a rule.
"""
import argparse
import json
import random
import re
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

HINT = re.compile(
    r'claude|anthropic|copilot|codex|openai|chatgpt|gpt-?\d|gemini|devin|aider|windsurf|kiro|openhands|qwen|'
    r'deepseek|kimi|glm-|opencode|cline|junie|ampcode|codebuff|coderabbit|mistral|trae|isaac|llm|🤖|'
    r'ai[- ]generated|ai[- ]assist|generative ai|coding agent|ai agent|written by ai', re.I)

AUTHOR_PROMPT = (
    "You classify git commit authors. For each numbered author decide whether the account is 'human' (a person), "
    "'bot' (automation: CI, release, sync/mirror/import robots, dependency updaters, GitHub Apps), or 'agent' "
    "(an AI coding agent account such as Claude, Copilot, Cursor, Devin, Codex). A person whose real name happens "
    "to contain a word like Claude or Jenkins is human. Employees with corporate emails are human.\n\n{authors}\n\n"
    "Most authors are human. Return JSON {{\"results\":[{{\"i\":<number>,\"kind\":\"bot|agent\",\"why\":\"<few words>\"}}]}} "
    "listing ONLY the non-human authors (an empty list if all are human).")

COMMIT_PROMPT = (
    "Decide whether this git commit was authored or co-authored by an AI coding agent (Claude Code, Copilot, Cursor, "
    "Codex, Devin, Gemini, etc.), by a non-AI bot/automation, or by a human without disclosed AI help. Only say "
    "'agent' if the message itself attributes the work to an AI tool (a trailer, footer, disclosure or the author "
    "identity); mentioning an AI product as the subject of the code change does not count.\n\n"
    "Author: {name} <{email}>\nMessage:\n{msg}\n\n"
    "Return JSON {{\"kind\":\"agent|bot|human\",\"tool\":\"<AI tool or bot name or empty>\","
    "\"evidence\":\"<the exact line that shows it, or empty>\"}}")


def ask(host, model, prompt):
    body = json.dumps({'model': model, 'prompt': prompt, 'stream': False, 'think': False, 'format': 'json',
                       'options': {'temperature': 0, 'num_ctx': 8192}}).encode()
    error = None
    for _ in range(3):
        try:
            request = urllib.request.Request(f'{host}/api/generate', body, {'Content-Type': 'application/json'})
            return json.loads(json.load(urllib.request.urlopen(request, timeout=600))['response'])
        except Exception as exc:
            error = exc
    return {'error': str(error)}


def load_other(out):
    return [c for c in map(json.loads, open(out / 'commits.jsonl')) if c['kind'] == 'other']


def run_authors(args, out):
    by_author = defaultdict(list)
    for commit in load_other(out):
        by_author[(commit['name'], commit['email'])].append(commit)
    authors = sorted((a for a in by_author if len(by_author[a]) >= args.min_commits), key=lambda a: -len(by_author[a]))
    progress = out / 'llm_authors.progress'
    start = int(progress.read_text()) if progress.exists() else 0
    print(f"{len(authors):,} authors with >= {args.min_commits} Other commits; starting at {start}")
    with open(out / 'llm_authors.jsonl', 'a') as results:
        for i in range(start, len(authors), 25):
            batch = authors[i:i + 25]
            lines = []
            for j, (name, email) in enumerate(batch):
                subjects = '; '.join(c['msg'].split('\n')[0][:70] for c in by_author[(name, email)][:3])
                lines.append(f"{j}. {name} <{email}>  commits={len(by_author[(name, email)])}  "
                             f"sample subjects: {subjects}")
            response = ask(args.host, args.model, AUTHOR_PROMPT.format(authors='\n'.join(lines)))
            for result in response.get('results', []):
                try:
                    name, email = batch[int(result['i'])]
                except (KeyError, ValueError, IndexError, TypeError):
                    continue
                if result.get('kind') in ('bot', 'agent'):
                    results.write(json.dumps({'name': name, 'email': email, 'n': len(by_author[(name, email)]),
                                              'kind': result['kind'], 'why': result.get('why', '')},
                                             ensure_ascii=False) + '\n')
            results.flush()
            progress.write_text(str(i + 25))
            print(f"  {min(i + 25, len(authors))}/{len(authors)}", flush=True)


def run_commits(args, out):
    other = load_other(out)
    rng = random.Random(args.seed)
    hinted = [c for c in other if HINT.search(c['msg'])]
    rng.shuffle(hinted)
    seen, picked = set(), []
    for commit in hinted:     # one per repo+author so a few heavy authors don't dominate
        key = (commit['repo'], commit['name'])
        if key not in seen:
            seen.add(key)
            picked.append((True, commit))
    picked = picked[:args.hinted]
    picked += [(False, c) for c in rng.sample(other, min(args.random, len(other)))]
    path = out / 'llm_commits.jsonl'
    done = {json.loads(line)['sha'] for line in open(path)} if path.exists() else set()
    print(f"{len(picked):,} commits to check ({len(done):,} already done)")
    with open(path, 'a') as results:
        for n, (is_hinted, commit) in enumerate(picked):
            if commit['sha'] in done:
                continue
            response = ask(args.host, args.model, COMMIT_PROMPT.format(
                name=commit['name'], email=commit['email'], msg=commit['msg'][:3000]))
            results.write(json.dumps({'repo': commit['repo'], 'sha': commit['sha'], 'name': commit['name'],
                                      'email': commit['email'], 'hinted': is_hinted, **response},
                                     ensure_ascii=False) + '\n')
            results.flush()
            if n % 50 == 0:
                print(f"  {n}/{len(picked)}", flush=True)


def summary(args, out):
    if (out / 'llm_authors.jsonl').exists():
        print("== Non-human authors (LLM)")
        for row in sorted(map(json.loads, open(out / 'llm_authors.jsonl')), key=lambda r: -r['n']):
            print(f"  {row['n']:>6}  {row['kind']:<5}  {row['name']} <{row['email']}>  -- {row['why'][:70]}")
    if (out / 'llm_commits.jsonl').exists():
        rows = list(map(json.loads, open(out / 'llm_commits.jsonl')))
        print("\n== Commit verdicts (hinted = message mentions an AI tool; random = control sample)")
        print('  ', dict(Counter((('hinted' if r['hinted'] else 'random'), r.get('kind')) for r in rows)))
        groups = defaultdict(list)
        for r in rows:
            if r.get('kind') in ('agent', 'bot'):
                groups[(r['kind'], (r.get('tool') or '').lower()[:30])].append(r)
        print("\n== Agent/bot commits by tool")
        for (kind, tool), items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            print(f"  {len(items):>5}  {kind:<5}  {tool}")
            for r in items[:3]:
                print(f"           {r['repo'].rsplit('/', 1)[-1]} {r['sha'][:10]}  {(r.get('evidence') or '')[:100]}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('out', help='Directory holding commits.jsonl')
    parser.add_argument('mode', choices=['authors', 'commits', 'summary'])
    parser.add_argument('--model', default='qwen3.8:latest', help='ollama model (default: qwen3.8:latest)')
    parser.add_argument('--host', default='http://localhost:11434', help='ollama server')
    parser.add_argument('--min-commits', type=int, default=10, help='authors pass: least Other commits per author')
    parser.add_argument('--hinted', type=int, default=1200, help='commits pass: AI-mentioning commits to check')
    parser.add_argument('--random', type=int, default=400, help='commits pass: random control commits to check')
    parser.add_argument('--seed', type=int, default=1)
    args = parser.parse_args()
    out = Path(args.out)
    {'authors': run_authors, 'commits': run_commits, 'summary': summary}[args.mode](args, out)


if __name__ == '__main__':
    main()
