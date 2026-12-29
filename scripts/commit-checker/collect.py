"""Step 1: classify every default-branch commit of the active, locally cloned repositories.

Reads the existing clones under settings.DBDB_SOURCEREPO_DIRECTORY (never clones or
fetches), runs the enabled CommitRules exactly as the site does, and writes one JSON
object per commit to <out>/commits.jsonl:

    {"repo", "sha", "ts", "name", "email", "kind", "rule", "trailers", "msg"}

kind is 'agent', 'bot' or 'other'; rule is the deciding CommitRule id (or null);
msg is the first --max-message characters of the message (trailers are parsed from
the whole message).

    uv run python scripts/commit-checker/collect.py --since 2027-01-01
"""
import argparse
import json
import os
import sys
from collections import Counter
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'dbdb.settings')

import django  # noqa: E402

django.setup()

import git  # noqa: E402
from django.conf import settings  # noqa: E402

from dbdb.core.models import RepositoryInfo  # noqa: E402
from dbdb.core.utils.repositories import activity  # noqa: E402
from dbdb.core.utils.repositories.rules import CommitRules, message_trailers  # noqa: E402
from dbdb.core.utils.repositories.sourceforge import SourceForgeCollector  # noqa: E402

LEVELS = {name.lower(): value for value, name in RepositoryInfo.ActivityLevel.choices}


def clone_dir(url: str) -> str:
    """Same layout as RepoCollector.clone_url(): <root>/<org>/<repo>, or <root>/sourceforge.net/<project>."""
    if SourceForgeCollector.match_url(url):
        return os.path.join(settings.DBDB_SOURCEREPO_DIRECTORY, 'sourceforge.net', SourceForgeCollector.shortname(url))
    parts = [p for p in urlparse(url).path.strip('/').split('/') if p]
    if parts and parts[-1].endswith('.git'):
        parts[-1] = parts[-1][:-4]
    name = '/'.join(parts[-2:]) if len(parts) >= 2 else (parts[-1] if parts else url.rstrip('/').split('/')[-1])
    return os.path.join(settings.DBDB_SOURCEREPO_DIRECTORY, name)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--since', default=f'{date.today().year}-01-01', help='First commit date (YYYY-MM-DD)')
    parser.add_argument('--until', default=None, help='Last commit date (YYYY-MM-DD), default: now')
    parser.add_argument('--min-level', default='low', choices=list(LEVELS),
                        help='Least activity level of the repositories to scan (default: low)')
    parser.add_argument('--out', default=None, help='Output directory (default: scripts/commit-checker/output/<since>)')
    parser.add_argument('--max-message', type=int, default=4000, help='Characters of each message to keep')
    args = parser.parse_args()

    out_dir = Path(args.out or Path(__file__).parent / 'output' / args.since)
    out_dir.mkdir(parents=True, exist_ok=True)
    rules = CommitRules.load()
    print(f"{len(rules)} enabled CommitRules (fingerprint {rules.fingerprint[:12]}), clones in "
          f"{settings.DBDB_SOURCEREPO_DIRECTORY}")

    infos = (RepositoryInfo.objects.filter(activity_level__gte=LEVELS[args.min_level])
             .select_related('sourcerepo_url', 'current'))
    log_args = [f'--since={args.since}T00:00:00Z', '--no-merges', f'--format={activity.GIT_LOG_FORMAT}']
    if args.until:
        log_args.insert(1, f'--until={args.until}T23:59:59Z')

    totals, scanned, missing, failed = Counter(), 0, [], []
    with open(out_dir / 'commits.jsonl', 'w') as out:
        for info in infos:
            url = info.sourcerepo_url.url
            path = clone_dir(url)
            if not os.path.isdir(path):
                missing.append(url)
                continue
            try:
                repo = git.Repo(path)
                branch = info.activity_branch or (info.current.branch_default_name if info.current else '')
                rev = activity.resolve_default_branch(repo, branch or None)
                raw = repo.git.log(rev, *log_args)
            except Exception as exc:
                failed.append(f"{url}: {exc}")
                continue
            scanned += 1
            for record in raw.split('\x1e'):
                parts = record.lstrip('\n').split('\x1f', 4)
                if len(parts) != 5 or not parts[1].strip().isdigit():
                    continue
                sha, ts, name, email, message = parts
                trailers = message_trailers(message)
                match = rules.classify(name, email, trailers, sha)
                totals[match.kind] += 1
                out.write(json.dumps({
                    'repo': url, 'sha': sha, 'ts': int(ts), 'name': name, 'email': email,
                    'kind': match.kind, 'rule': match.rule.id if match.rule else None,
                    'trailers': trailers, 'msg': message[:args.max_message],
                }, ensure_ascii=False) + '\n')

    print(f"{scanned} repositories scanned, {len(missing)} without a local clone, {len(failed)} failed")
    for line in failed:
        print("  FAILED", line)
    print(f"Coding Agent={totals['agent']:,}  Bot={totals['bot']:,}  Other={totals['other']:,}")
    print(f"Wrote {out_dir / 'commits.jsonl'}")


if __name__ == '__main__':
    main()
