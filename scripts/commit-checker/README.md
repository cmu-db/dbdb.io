# Commit checker: find coding agents and bots the CommitRules miss

The Source Repo Activity charts split every commit into **Coding Agent**, **Bot**
or **Other** using the `CommitRule` rows in the admin
(`dbdb/core/utils/repositories/rules.py`). New agents and bots show up every
year, so commits that should be Coding Agent or Bot slowly pile up as Other.
These scripts go through a year of commits and help you find the rules that are
missing. They write nothing to the database.

They were first run in December 2026 on 586,172 commits from 329 repositories.
That run led to the agent options and extra rules in migration
`0104_repository_activity.py`. The proposals from it that were not
implemented are still listed in `candidates.py`.

## Before you start

- Run everything from the repository root with the root `uv` environment
  (`uv run python ...`). `collect.py` loads Django with the settings in `.env`,
  so it reads the configured database. It only reads.
- The repositories must already be cloned under `DBDB_SOURCEREPO_DIRECTORY`
  (`/mnt/synology/pavlo/dbdb/`). The scripts never clone or fetch, so update the
  clones first:
  `uv run python manage.py collect_repo_info --activity`.
- Step 3 needs [ollama](https://ollama.com) running locally with a capable model.
  The 2026 run used `qwen3.8:latest` (`ollama pull <model>`), and any newer
  instruction model will do (`--model`).

## Steps

Use the first day of the year you want to check, e.g. `2027-01-01`. Output goes
to `scripts/commit-checker/output/<date>/`, which git ignores.

```bash
# 1. Classify every default-branch commit of the active repos (Low activity
#    and up) with today's CommitRules. Takes about 2 minutes.
uv run python scripts/commit-checker/collect.py --since 2027-01-01

# 2. Show the signals among the Other commits: new trailer keys
#    (Assisted-by, AI-Use, ...), co-author identities, "Generated with ..."
#    lines in messages, and bot-looking authors. Read this output carefully;
#    it is where most new rules come from.
uv run python scripts/commit-checker/mine.py scripts/commit-checker/output/2027-01-01

# 3. Ask the LLM for a second opinion. Both passes can be resumed (Ctrl-C and
#    rerun). The authors pass takes about 15 minutes; the commits pass is
#    1,600 calls at about 3 s each.
uv run python scripts/commit-checker/llm_check.py scripts/commit-checker/output/2027-01-01 authors
uv run python scripts/commit-checker/llm_check.py scripts/commit-checker/output/2027-01-01 commits
uv run python scripts/commit-checker/llm_check.py scripts/commit-checker/output/2027-01-01 summary

# 4. Put candidate rules in candidates.py and measure them. The report lists
#    how many Other commits each rule would reclassify and whose commits they
#    are, so false positives (real people) stand out.
uv run python scripts/commit-checker/measure.py scripts/commit-checker/output/2027-01-01
```

Run the steps in a loop. Read `mine.py` and the LLM `summary`, add a candidate
to `candidates.py`, and rerun `measure.py` (it takes seconds). Use `--only ID,ID`
to look at one rule, and `--examples N` to list more of its authors.

## What to look for

- **A new coding agent** (a co-author such as `Foo Agent <noreply@foo.ai>`, an
  author account, or a `Generated-by: Foo` trailer):
  1. Add it as an option of the *Coding Agent* Attribute, with a Font Awesome
     icon from `static/core/fonts/icons.json`. Use a data migration like the
     `_NEW_AGENTS` list in migration 0104.
  2. Create its default rules with
     `uv run python manage.py check_commit_rules --seed-missing`.
     Adding an option does not create rules by itself.
  3. Add rules in the admin for identities the defaults miss.
- **A new attribution trailer key** (e.g. `Assisted-by`): add it to the trailer
  key of the trailer rules that should read it.
- **A bot account** (release, sync, import, CI): add a bot rule on its author
  name or email in the admin.
- **The LLM is often wrong.** It flags people with corporate emails or with
  scripted commit subjects (dependency bumps), and it misses agents that only
  sign in the message body. Check every candidate's top authors in the
  `measure.py` report before adding a rule.
- **Agent names that are also first names** (Isaac, Devin, Junie, Claude): keep
  their rules tied to an email or exact identity. The generic noreply rule
  matches people's `@users.noreply.github.com` addresses.

## Check a rule on one repository, then apply

```bash
uv run python manage.py check_commit_rules <system-slug> --verbose
```

This lists every Coding Agent and Bot commit together with the id of the
CommitRule that decided it.

Changing the rules changes their fingerprint. The next
`collect_repo_info --activity` run then rebuilds every repository's weekly
activity from its full backfill.

## Files

| File | What it does |
|---|---|
| `collect.py` | Step 1: classify commits with the live CommitRules and write `commits.jsonl` |
| `mine.py` | Step 2: show trailer keys, co-authors, disclosure lines and bot-like authors among Other commits; write `authors.json` |
| `llm_check.py` | Step 3: ollama passes over authors and commits; write `llm_authors.jsonl` and `llm_commits.jsonl`; `summary` prints them |
| `candidates.py` | Candidate rules to measure; edit this file |
| `measure.py` | Step 4: measure the candidates and write `rules_report.md` |
