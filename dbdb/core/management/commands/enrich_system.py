"""
enrich_system — fill missing SystemVersion fields using an LLM.

Usage:
    python manage.py enrich_system <keyword> [<keyword> ...] [options]

A keyword made of digits only matches System.id exactly (``enrich_system 123``
selects the system with id=123, not slugs containing "123"). Any other keyword
matches every system whose slug contains it (case-insensitive).

For each empty field on the current SystemVersion, the command:
  1. Crawls the system's known URLs (system_url, docs_url, sourcerepo_url, wikipedia_url)
  2. Passes crawled text + the full Feature/Attribute taxonomy to an LLM
  3. Validates the LLM-suggested citations via fetch_url_metadata()
  4. Saves a new SystemVersion with approved=False (pending) containing only the
     suggested values for fields that were empty — existing data is never overwritten
     unless a field is requested explicitly (--fields or --force-field)

For each missing Feature, the LLM selects the options and also gives a short
description of how the system implements them and URLs documenting them, which
are saved on the SystemFeature.

When description or history is requested although it already has text, the LLM
is given the current text and its citations and asked to revise it (keeping the
accurate facts and removing time-sensitive claims such as the latest release),
not to write it from scratch. For example:

    python manage.py enrich_system couchdb --fields history --enricher chatgpt

--fields='*' refreshes every field at once: description and history are revised,
the other text, year, and attribute fields are asked for again, and every
missing Feature is filled. URL fields are only filled when empty, so a known
URL is never replaced by one the LLM guessed.

With --start-year-from-git, a missing start_year is taken from the year of the
first commit in the system's sourcerepo_url (any git host), reusing the clone in
DBDB_SOURCEREPO_DIRECTORY, and the repo URL is added as its citation. The LLM
is only asked for start_year if that fails.

With --per-feature, a system that has a docs_url is enriched from its
documentation: the LLM extracts the table of contents from the links on that
page (stored as CitationUrls), then for each missing Feature picks the page that
covers it best. Only the text of that page is given to the LLM for the feature,
and it becomes the feature's citation. A feature without a usable page is
enriched from the README and --include-urls pages instead. --debug shows which
page each feature was given.
"""
import logging
import re
import sys
import time
from urllib.parse import urljoin, urlparse
from argparse import ArgumentParser

from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import CommandError
from django.db.models import Q
from django.utils import timezone
from dbdb.core.management.base import ALL_FIELDS_WILDCARD, EnricherBaseCommand
from django.db import transaction

from dbdb.core.models import (
    Attribute, CitationUrl,
    Feature, FeatureOption,
    System, SystemFeature, SystemVersion, AttributeOption,
)
from dbdb.core.utils.citations import (
    crawl_citation, crawl_citation_url, get_citation_links, get_citation_main_text,
    normalize_url, process_citation_url,
)
from dbdb.core.utils.enrichment import (
    BaseEnricher, DOCS_CONTENTS_TOOL, DOCS_PAGE_SELECTION_TOOL,
    build_system_enrichment_tool, build_url_extraction_tool,
)
from dbdb.core.utils.enrichment.schema import feature_key
from dbdb.core.utils.log import TRACE
from dbdb.core.utils.repositories import GitHubCollector
from dbdb.core.utils.repository import get_repo_start_year
from dbdb.core.utils.versions import clone_system_version, finalize_new_version

LOG = logging.getLogger(__name__)
User = get_user_model()


# Fields the command can fill — text, integer, simple char, and URL-FK fields.
# M2M attribute fields (project_types, licenses, oses, written_in) are handled
# separately because they require AttributeOption lookups.
SIMPLE_TEXT_FIELDS = ('description', 'history')
INT_FIELDS = ('start_year', 'end_year')
URL_FK_FIELDS = ('system_url', 'docs_url', 'blog_url', 'sourcerepo_url', 'wikipedia_url', 'twitter_url')
M2M_ATTR_FIELDS = ('project_types', 'licenses', 'oses', 'written_in', 'tags')
ALL_FIELDS = SIMPLE_TEXT_FIELDS + INT_FIELDS + URL_FK_FIELDS + M2M_ATTR_FIELDS
# Maps M2M field name → Attribute slug
M2M_ATTR_SLUGS = {
    'project_types': 'project-type',
    'licenses':      'license',
    'oses':          'os',
    'written_in':    'programming-language',
    'tags':          'tag'
}
# Maps M2M field name → the M2M citation field on SystemVersion
FIELD_CITATION_MAP = {
    'description': 'description_citations',
    'history':     'history_citations',
    'start_year':  'start_year_citations',
    'end_year':    'end_year_citations',
}


def _is_field_empty(version: SystemVersion, field: str) -> bool:
    """Return True if a targetable field on *version* is empty/null."""
    if field in URL_FK_FIELDS:
        return getattr(version, f'{field}_id') is None
    if field in M2M_ATTR_FIELDS:
        return not getattr(version, field).exists()
    if field == 'features':
        return False  # checked separately per-feature
    val = getattr(version, field, None)
    if val is None:
        return True
    return str(val).strip() == ''


def _get_missing_fields(version: SystemVersion, requested: list[str] | None,
                        force: set[str] | None = None) -> list[str]:
    """Return the subset of requested fields (or all) that are empty, plus any forced fields."""
    if requested:
        fields = list(requested)
    else:
        fields = [f for f in ALL_FIELDS if _is_field_empty(version, f)]
    for f in (force or ()):
        if f not in fields:
            fields.append(f)
    return fields



def _refresh_all_fields(version: SystemVersion) -> list[str]:
    """
    The fields requested by --fields=*: every text, year, and attribute field, so
    that existing values are refreshed (description and history are revised), but
    only the URL fields that are empty, so that a known URL is never replaced by
    one the LLM guessed.
    """
    return [f for f in ALL_FIELDS if f not in URL_FK_FIELDS or _is_field_empty(version, f)]


def _crawl_existing_urls(
    version: SystemVersion,
    system: System,
    recrawl_after: int = 7,
    skip_spamcheck: bool = False,
) -> dict[str, str]:
    """Crawl the system's known URL fields; return {url: text_excerpt}."""
    crawled = {}
    cutoff = timezone.now() - timedelta(days=recrawl_after)
    for field in URL_FK_FIELDS:
        citation: CitationUrl | None = getattr(version, field)
        if citation is None:
            continue
        text = crawl_citation_url(citation, system=system, recrawl_cutoff=cutoff, skip_spamcheck=skip_spamcheck)
        if text:
            crawled[citation.url] = text
    return crawled



def _query_systems_missing_field(field: str):
    """Return a queryset of Systems whose current version has *field* empty/null.

    *field* may be a regular SystemVersion field name or a Feature slug, in
    which case systems whose current version has no selected FeatureOption for
    that Feature are returned.
    """
    from django.db.models import Q
    sv_qs = SystemVersion.objects.filter(is_current=True)
    if field in URL_FK_FIELDS:
        sv_qs = sv_qs.filter(**{f'{field}_id__isnull': True})
    elif field in M2M_ATTR_FIELDS:
        sv_qs = sv_qs.filter(**{f'{field}__isnull': True})
    elif field in SIMPLE_TEXT_FIELDS:
        sv_qs = sv_qs.filter(Q(**{f'{field}__isnull': True}) | Q(**{field: ''}))
    elif field in INT_FIELDS:
        sv_qs = sv_qs.filter(**{f'{field}__isnull': True})
    else:
        # Feature slug — exclude versions that already have options set for it
        sv_with_feature = (
            SystemFeature.objects
            .filter(feature__slug=field)
            .exclude(options=None)
            .values_list('version_id', flat=True)
        )
        sv_qs = sv_qs.exclude(id__in=sv_with_feature)
    return System.objects.filter(versions__in=sv_qs).order_by('name')


def _feature_selection(value) -> tuple[list[str], str, list[str]]:
    """(option slugs, description, citation URLs) of one feature in the LLM's answer.

    The answer is normally {'options': ..., 'description': ..., 'citations': [...]};
    a bare slug or list of slugs is accepted too. There are no options if the
    LLM said that the sources do not cover the feature or gave no evidence for it.
    """
    if not isinstance(value, dict):
        value = {'options': value}
    if value.get('covered') is False or not str(value.get('evidence', 'not given')).strip():
        return [], '', []
    options = value.get('options') or []
    if isinstance(options, str):
        options = [options]
    citations = [u for u in (value.get('citations') or []) if isinstance(u, str) and u.strip()]
    return [o for o in options if o], (value.get('description') or '').strip(), citations


def _feature_citations(enrichment: dict, features: list[Feature]) -> list[dict]:
    """The citations given inside each feature, as {'url', 'fields'} entries for validation."""
    entries = []
    for feature in features:
        key = feature_key(feature)
        if key in enrichment:
            options, _, citations = _feature_selection(enrichment[key])
            if options:  # otherwise the feature is not saved
                entries.extend({'url': url, 'fields': [key]} for url in citations)
    return entries


def _parse_number(value) -> int:
    """The number of a link or page in the LLM's answer, or 0 (none) if it is not one."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _store_docs_page(url: str, title: str) -> CitationUrl | None:
    """The CitationUrl of a documentation page, created (but not fetched) if new. None if unusable."""
    # A URL is stored with or without a trailing slash, depending on the site's redirects
    citation = CitationUrl.objects.filter(url__in=(url, url + '/')).first()
    if citation is None:
        if len(url) > CitationUrl._meta.get_field('url').max_length:
            return None
        max_title = CitationUrl._meta.get_field('last_title').max_length
        return CitationUrl.objects.create(url=url, last_title=title[:max_title] or None)
    if citation.status in (CitationUrl.Status.DEAD, CitationUrl.Status.SPAM, CitationUrl.Status.IGNORE):
        return None
    return citation


def _get_missing_features(version: SystemVersion) -> list[Feature]:
    """Return Features that have no options set on *version*."""
    existing_feature_ids = set(
        SystemFeature.objects.filter(version=version)
        .exclude(options=None)
        .values_list('feature_id', flat=True)
    )
    features = Feature.objects.exclude(id__in=existing_feature_ids).prefetch_related('options').order_by('category', 'label')
    return list(features)


class Command(EnricherBaseCommand):
    help = 'Fill missing SystemVersion fields using an LLM and save a pending version'
    keywords_help = ('One or more systems to match: a numeric keyword matches System.id exactly, '
                     'anything else matches slugs containing it')
    fields_help = ('Comma-separated list of field names or Feature slugs to target, even if already '
                   f'populated. Use {ALL_FIELDS_WILDCARD!r} to refresh every field (only empty URL fields) '
                   'and fill every missing Feature.')

    def add_arguments(self, parser: ArgumentParser):
        super().add_arguments(parser)
        parser.add_argument('--per-feature', action='store_true',
                            help='One LLM call per missing Feature (slower, more targeted), using the page of '
                                 "the system's docs_url that covers the Feature best")
        parser.add_argument('--missing', metavar='FIELD_OR_FEATURE', default=None,
                            help=f'Process every system whose current version is missing FIELD_OR_FEATURE. '
                                 f'Pass a regular field name ({", ".join(ALL_FIELDS)}) or a Feature slug '
                                 f'(e.g. data-model) to target systems missing that feature.')
        parser.add_argument('--add-tag', metavar='TAG', default=None,
                            help='Create a new approved SystemVersion adding TAG to the target '
                                 'systems (matched by name or slug). Skips LLM enrichment.')
        parser.add_argument('--start-year-from-git', action='store_true',
                            help="If start_year is missing, use the year of the first commit in the "
                                 "system's sourcerepo_url (reusing the clone in DBDB_SOURCEREPO_DIRECTORY) "
                                 "instead of asking the LLM. Falls back to the LLM if it cannot be determined.")

    def handle(self, *args, **options):
        seen = {}
        missing_field = options.get('missing')
        add_tag = options.get('add_tag')

        # Resolve tag option before building the system list
        tag_option = None
        if add_tag:
            tag_option = (
                AttributeOption.objects
                .filter(attribute__slug='tag')
                .filter(Q(name=add_tag) | Q(slug=add_tag))
                .first()
            )
            if tag_option is None:
                raise CommandError(f"No tag found with name or slug '{add_tag}'")
            self.stdout.write(f"Tag: {tag_option.name} (slug={tag_option.slug})")

        if missing_field:
            if missing_field not in ALL_FIELDS:
                if not Feature.objects.filter(slug=missing_field).exists():
                    raise CommandError(
                        f"'{missing_field}' is not a recognised field or Feature slug. "
                        f"Valid fields: {', '.join(ALL_FIELDS)}"
                    )
            for system in _query_systems_missing_field(missing_field):
                seen[system.pk] = system
        else:
            if not options['keywords']:
                raise CommandError("Provide at least one KEYWORD or use --missing=FIELD")
            for keyword in options['keywords']:
                if keyword.isdigit():
                    qs = System.objects.filter(id=int(keyword))
                else:
                    qs = System.objects.filter(slug__icontains=keyword)
                if not qs.exists():
                    raise CommandError(f"No system found with keyword '{keyword}'")
                for system in qs:
                    seen.setdefault(system.pk, system)
        systems = list(seen.values())

        mode = options['mode']
        do_enrich = mode in ('enrich', 'both')
        do_extract_urls = mode in ('extract-urls', 'both')

        limit = options['limit']
        sleep_secs = options['sleep']
        processed = 0
        prev_did_work = False
        for system in systems:
            if limit is not None and processed >= limit:
                break
            if do_enrich and system.pending_version():
                LOG.warning("Skipping '%s': has a pending (unapproved) SystemVersion", system.slug)
                continue
            if sleep_secs and prev_did_work:
                time.sleep(sleep_secs)
            did_work = False
            try:
                system.refresh_from_db()
                try:
                    current = SystemVersion.objects.prefetch_related(
                        'project_types', 'licenses', 'oses', 'written_in',
                        'features', 'features__options',
                    ).get(system=system, is_current=True)
                except SystemVersion.DoesNotExist:
                    raise CommandError(f"No current SystemVersion for '{system.slug}'")
                if add_tag:
                    did_work = self._add_tag_one(system, current, tag_option, options)
                else:
                    if do_enrich:
                        did_work |= self._enrich_one(system, current, options)
                    if do_extract_urls:
                        did_work |= self._extract_urls_one(system, current, options)
                processed += 1
            except Exception as e:
                did_work = True  # work was started before the failure
                if not options['skip_errors']:
                    raise
                self.stderr.write(self.style.ERROR(f"Error enriching '{system.slug}': {e}"))
            prev_did_work = did_work

    def _add_tag_one(self, system: System, current: SystemVersion, tag_option: AttributeOption, options: dict) -> bool:
        dry_run: bool = options['dry_run']

        if current.tags.filter(pk=tag_option.pk).exists():
            self.stdout.write(f"  '{system.name}' already has tag '{tag_option.name}', skipping")
            return False

        self.stdout.write(f"  Adding tag '{tag_option.name}' to '{system.name}'...")

        if dry_run:
            self.stdout.write(self.style.WARNING("  [DRY RUN] Would create new approved SystemVersion"))
            return True

        with transaction.atomic():
            new_sv = clone_system_version(
                current,
                username=settings.DBDB_BOT_ACCOUNT,
                comment=f"Added tag '{tag_option.name}'",
                approved=True,
                attribute_options=[tag_option],
            )
            finalize_new_version(new_sv)

        self.stdout.write(self.style.SUCCESS(
            f"  Created SystemVersion #{new_sv.ver} for '{system.name}'"
        ))
        return True

    def _extract_urls_one(self, system: System, current: SystemVersion, options: dict, *, enricher=None) -> bool:
        dry_run: bool = options['dry_run']

        if current.system_url_id is None:
            LOG.info("Skipping '%s': no system_url to crawl", system.slug)
            return False

        if current.system_url.status in (CitationUrl.Status.DEAD, CitationUrl.Status.SPAM):
            LOG.info("Skipping '%s': system_url status is %s", system.slug, CitationUrl.Status(current.system_url.status).name)
            return False

        homepage_domain = urlparse(current.system_url.url).netloc.lower().removeprefix('www.')
        if homepage_domain == 'github.com':
            LOG.info("Skipping '%s': system_url is github.com (would extract GitHub's own blog/docs)", system.slug)
            return False

        # Determine which URL fields are missing on the current version.
        # Also check the existing pending version so we don't overwrite fields
        # that were already filled by a prior _enrich_one() call.
        url_fields = ['docs_url', 'blog_url', 'twitter_url']
        missing = [f for f in url_fields if _is_field_empty(current, f)]
        pending = system.pending_version()
        if pending:
            missing = [f for f in missing if _is_field_empty(pending, f)]
        if not missing:
            self.stdout.write(f"  '{system.name}': all URL fields already set, skipping extraction")
            return False

        # Past this point we crawl the homepage and call the LLM.
        cutoff = timezone.now() - timedelta(days=options['recrawl_after'])
        crawl_citation_url(
            current.system_url,
            system=system,
            recrawl_cutoff=cutoff,
            skip_spamcheck=options['skip_spamcheck'],
        )

        try:
            raw_html = current.system_url.content.raw
        except AttributeError:
            raw_html = ''

        if not raw_html:
            # crawl_citation_url may have served cached text without saving raw HTML
            # (e.g. URLs crawled before the raw field existed). Force a fresh fetch.
            _, info = process_citation_url(
                current.system_url,
                system=system,
                skip_spamcheck=options['skip_spamcheck'],
            )
            raw_html = (info or {}).get('raw') or ''

        if not raw_html:
            LOG.info("Skipping '%s': could not retrieve homepage content", system.slug)
            return True  # crawling was attempted; count as work to avoid rapid retries

        if enricher is None:
            enricher = BaseEnricher.create(options['enricher'])
        enricher.set_context(name=system.name)

        tool = build_url_extraction_tool(system, missing)
        expected_keys = set(tool['input_schema']['properties'].keys())
        prompts = enricher.build_homepage_url_prompt(system.name, raw_html, missing)
        result = {}
        for prompt in prompts:
            chunk_result = enricher.call_llm(prompt, tool, model_override=options.get('model'), dry_run=dry_run)
            for key, val in chunk_result.items():
                if val and key not in result:
                    result[key] = val
            if all(result.get(k) for k in expected_keys):
                break

        # Resolve CitationUrl FK fields via a shared loop
        url_fk_fields = [f for f in ('docs_url', 'blog_url', 'twitter_url') if f in missing]
        new_urls: dict = {}
        for field in url_fk_fields:
            url_str = (result.get(field) or '').strip()
            if not url_str:
                continue
            if not url_str.startswith(('http://', 'https://')):
                url_str = urljoin(current.system_url.url, url_str)
            try:
                norm = normalize_url(url_str)
                existing = CitationUrl.objects.filter(url=norm).first()
                if existing:
                    if existing.status in (CitationUrl.Status.DEAD, CitationUrl.Status.SPAM):
                        LOG.warning("%s: %r has status %s, skipping", field, url_str, CitationUrl.Status(existing.status).name)
                    else:
                        new_urls[field] = existing
                else:
                    citation = CitationUrl.objects.create(url=norm, status=CitationUrl.Status.UNKNOWN)
                    citation, info = process_citation_url(citation, system=system, skip_spamcheck=options['skip_spamcheck'])
                    if info is None or info['status'] == CitationUrl.Status.VALID:
                        if info is not None:
                            citation.save()
                        new_urls[field] = citation
                    else:
                        LOG.warning("%s: %r is unreachable, skipping", field, url_str)
                        citation.delete()
            except Exception as e:
                LOG.warning("%s: could not validate %r: %s", field, url_str, e)

        if dry_run:
            url_parts = [f"{f}={new_urls.get(f)!r}" for f in ('docs_url', 'blog_url', 'twitter_url')]
            self.stdout.write(f"  [DRY RUN] {', '.join(url_parts)}")
            return True

        if not new_urls:
            self.stdout.write(f"  '{system.name}': nothing extracted from homepage")
            return True

        new_comment = f"URL extraction by enrich_system: {', '.join(new_urls.keys())}"

        bot_user = User.objects.get(username=settings.DBDB_BOT_ACCOUNT)
        with transaction.atomic():
            pending = system.pending_version()
            if pending:
                new_sv = pending
                self.stdout.write(f"  Reusing existing pending SystemVersion #{new_sv.ver}")
                if new_sv.comment:
                    new_sv.comment = f"{new_sv.comment}\n{new_comment}"
                else:
                    new_sv.comment = new_comment
            else:
                new_sv = clone_system_version(
                    current,
                    approved=False,
                    creator=bot_user,
                    comment=new_comment,
                )
            for field, citation in new_urls.items():
                setattr(new_sv, field, citation)
            new_sv.save()

        url_parts = [f"{f}={new_urls.get(f)}" for f in ('docs_url', 'blog_url', 'twitter_url')]
        self.stdout.write(self.style.SUCCESS(
            f"  Extracted for '{system.name}': {', '.join(url_parts)}"
        ))
        return True

    def _enrich_one(self, system: System, current: SystemVersion, options: dict) -> bool:
        dry_run: bool = options['dry_run']
        requested_fields: list[str] | None = (
            [f.strip() for f in options['fields'].split(',')]
            if options['fields'] else None
        )
        refresh_all = requested_fields is not None and ALL_FIELDS_WILDCARD in requested_fields

        self.stdout.write(f"System: {system.name} (current ver #{current.ver})")
        enricher = BaseEnricher.create(options['enricher'])

        # --- 2. Identify missing fields ---
        skip_fields = set(options['skip_field'])
        force_fields = set(options.get('force_field') or [])
        missing_features = [f for f in _get_missing_features(current) if f.slug not in skip_fields]
        if refresh_all:
            # --fields=* requests every field, even populated ones, and every missing feature
            candidate_fields = _get_missing_fields(current, _refresh_all_fields(current), force=force_fields)
        elif requested_fields is not None:
            # --fields restricts features too: only those whose slug is listed
            feature_slugs = {f.slug for f in Feature.objects.all()}
            missing_features = [f for f in missing_features if f.slug in requested_fields]
            requested_fields = [f for f in requested_fields if f not in feature_slugs]
            candidate_fields = (
                _get_missing_fields(current, requested_fields, force=force_fields)
                if requested_fields else list(force_fields)
            )
        else:
            candidate_fields = _get_missing_fields(current, None, force=force_fields)
        missing_fields = [f for f in candidate_fields if f not in skip_fields]

        if not missing_fields and not missing_features:
            self.stdout.write(self.style.SUCCESS("All fields are already filled. Nothing to do."))
            return False

        if missing_fields:
            self.stdout.write(f"Missing fields: {', '.join(missing_fields)}")
        if missing_features:
            self.stdout.write(f"Missing features: {len(missing_features)} of {Feature.objects.count()}")

        # --- 2b. Derive start_year from the source repo's first commit ---
        git_start_year: int | None = None
        sourcerepo: CitationUrl | None = current.sourcerepo_url
        if options.get('start_year_from_git') and 'start_year' in missing_fields:
            if sourcerepo is None:
                self.stdout.write("  No sourcerepo_url; start_year will be left to the LLM")
            else:
                git_start_year = get_repo_start_year(sourcerepo.url)
                if git_start_year:
                    missing_fields.remove('start_year')
                    self.stdout.write(f"  start_year={git_start_year} from first commit in {sourcerepo.url}")
                else:
                    self.stdout.write(f"  Could not get first commit year from {sourcerepo.url}; "
                                      f"start_year will be left to the LLM")

        need_llm = bool(missing_fields or missing_features)
        enrichment: dict = {}
        valid_citations: dict = {}
        if need_llm:
            enrichment, valid_citations = self._call_llm_for_system(
                system, current, enricher, missing_fields, missing_features, options,
            )

        # --- 7. Dry-run exit ---
        if dry_run:
            return True

        if git_start_year is None and not need_llm:
            return False

        # --- 8. Build and save pending SystemVersion ---
        bot_user = User.objects.get(username=settings.DBDB_BOT_ACCOUNT)
        source = f"model: {enricher.get_last_model()}" if need_llm else "git first commit"

        with transaction.atomic():
            existing_pending = system.pending_version()
            if existing_pending:
                new_sv = existing_pending
                self.stdout.write(f"Reusing existing pending SystemVersion #{new_sv.ver}")
            else:
                new_sv = clone_system_version(
                    current,
                    approved=False,
                    creator=bot_user,
                    comment=f"Auto-enriched by enrich_system ({source})",
                )

            changed_fields: list[str] = []
            if git_start_year is not None:
                new_sv.start_year = git_start_year
                new_sv.start_year_citations.add(sourcerepo)
                changed_fields.append('start_year')
                self.stdout.write(f"  cite  start_year: {sourcerepo.url}")

            # Apply simple text / int fields
            for field in SIMPLE_TEXT_FIELDS:
                if field in missing_fields:
                    val = enrichment.get(field, '')
                    if val:
                        setattr(new_sv, field, val)
                        changed_fields.append(field)

            for field in INT_FIELDS:
                if field in missing_fields:
                    val = enrichment.get(field)
                    if val:
                        try:
                            setattr(new_sv, field, int(val))
                            changed_fields.append(field)
                        except (TypeError, ValueError):
                            LOG.warning(f"  {field}: LLM returned non-integer {val!r}, skipping")

            # Apply URL FK fields — validate each LLM-suggested URL before use
            for field in URL_FK_FIELDS:
                if field not in missing_fields:
                    continue
                url_str = (enrichment.get(field) or '').strip()
                if not url_str:
                    continue
                try:
                    norm = normalize_url(url_str)
                    existing = CitationUrl.objects.filter(url=norm).first()
                    if existing:
                        if existing.status in (CitationUrl.Status.DEAD, CitationUrl.Status.SPAM):
                            LOG.warning(f"  {field}: existing citation {url_str!r} has status {CitationUrl.Status(existing.status).name}, skipping")
                        else:
                            setattr(new_sv, field, existing)
                            changed_fields.append(field)
                        continue
                    # New URL: create, validate, keep only if reachable
                    citation = CitationUrl.objects.create(url=norm, status=CitationUrl.Status.UNKNOWN)
                    citation, info = process_citation_url(citation, system=system, skip_spamcheck=options['skip_spamcheck'])
                    if info is None:
                        # Merged into an existing CitationUrl
                        setattr(new_sv, field, citation)
                        changed_fields.append(field)
                    elif info['status'] == CitationUrl.Status.VALID:
                        citation.save()
                        setattr(new_sv, field, citation)
                        changed_fields.append(field)
                    else:
                        LOG.warning(f"  {field}: {url_str!r} is unreachable (status={citation.get_status_display()}), skipping")
                        citation.delete()
                except Exception as e:
                    LOG.warning(f"  {field}: could not validate {url_str!r}: {e}")

            # Apply M2M attribute fields
            for field, attr_slug in M2M_ATTR_SLUGS.items():
                if field not in missing_fields:
                    continue
                slugs = enrichment.get(field, [])
                if not slugs:
                    self.stdout.write(f"  attr  {field}: (empty, skipping)")
                    continue
                opts = list(
                    AttributeOption.objects.filter(
                        attribute__slug=attr_slug,
                        slug__in=slugs,
                    )
                )
                if opts:
                    getattr(new_sv, field).add(*opts)
                    self.stdout.write(f"  attr  {field}: {', '.join(o.name for o in opts)}")
                    changed_fields.append(field)
                else:
                    self.stdout.write(f"  attr  {field}: no matching options for slugs {slugs}")

            # Attach citations to citation M2M fields
            for norm_url, (cite_obj, fields) in valid_citations.items():
                for field in fields:
                    cite_m2m = FIELD_CITATION_MAP.get(field)
                    if cite_m2m:
                        getattr(new_sv, cite_m2m).add(cite_obj)
                        self.stdout.write(f"  cite  {field}: {norm_url}")

            # Create SystemFeature rows for suggested features
            features_filled = []
            for feature in missing_features:
                key = feature_key(feature)
                option_slugs, feature_desc, _ = _feature_selection(enrichment.get(key))
                if not option_slugs:
                    continue
                opts = list(
                    FeatureOption.objects.filter(
                        feature=feature,
                        slug__in=[s.lower() for s in option_slugs],
                    )
                )
                if not opts:
                    LOG.warning(f"No matching options for feature {feature.slug}: {option_slugs}")
                    continue
                sf, _ = SystemFeature.objects.get_or_create(
                    version=new_sv,
                    feature=feature,
                    defaults={'system': None},
                )
                sf.options.set(opts)
                if feature_desc:
                    sf.description = feature_desc
                    sf.save(update_fields=['description'])
                feature_cites = [cite_obj for cite_obj, fields in valid_citations.values() if key in fields]
                if feature_cites:
                    sf.citations.add(*feature_cites)
                self.stdout.write(f"  feat  {feature.label}: {', '.join(o.value for o in opts)}")
                for cite_obj in feature_cites:
                    self.stdout.write(f"  cite  {feature.label}: {cite_obj.url}")
                features_filled.append(feature.slug)

            # Update comment with the list of changed fields, appending to any existing text
            all_changed = changed_fields + [f"feature:{s}" for s in features_filled]
            new_comment = f"Auto-enriched by enrich_system ({source})"
            if all_changed:
                new_comment += f": {', '.join(all_changed)}"
            if existing_pending and new_sv.comment:
                new_sv.comment = f"{new_sv.comment}\n{new_comment}"
            else:
                new_sv.comment = new_comment
            new_sv.save()

        verb = "Updated" if existing_pending else "Created"
        self.stdout.write(self.style.SUCCESS(
            f"\n{verb} pending SystemVersion #{new_sv.ver} for '{system.name}'"
        ))
        fields_filled = [
            f for f in missing_fields
            if enrichment.get(f) not in (None, '', [], {})
        ]
        if git_start_year is not None:
            fields_filled.insert(0, 'start_year')
        if fields_filled:
            self.stdout.write(f"Fields filled: {', '.join(fields_filled)}")
        if features_filled:
            self.stdout.write(f"Features set: {', '.join(features_filled)}")
        from django.contrib.sites.models import Site
        domain = Site.objects.get_current().domain
        self.stdout.write(f"Review and approve: http://{domain}{new_sv.get_diff_url()}")
        return True

    def _call_llm_for_system(self, system: System, current: SystemVersion, enricher: BaseEnricher,
                             missing_fields: list[str], missing_features: list[Feature],
                             options: dict) -> tuple[dict, dict]:
        """Gather context, call the LLM for *missing_fields*/*missing_features*, and validate
        the suggested citations. Returns (enrichment, valid_citations)."""
        dry_run: bool = options['dry_run']
        model_override: str | None = options['model']
        per_feature: bool = options['per_feature']
        enrichment: dict = {}
        feature_pages: dict[str, CitationUrl] = {}  # feature key -> documentation page it was filled from

        # --- 3. Crawl existing URLs (opt-in via --include-urls) ---
        crawled_pages: dict[str, str] = {}
        if options['include_urls']:
            self.stdout.write("Crawling existing URLs...")
            crawled_pages = _crawl_existing_urls(current, system, recrawl_after=options['recrawl_after'], skip_spamcheck=options['skip_spamcheck'])
            self.stdout.write(f"  Crawled {len(crawled_pages)} page(s)")

        # --- 3b. Fetch README from GitHub source repo ---
        sourcerepo: CitationUrl | None = current.sourcerepo_url
        if sourcerepo and 'github.com' in sourcerepo.url.lower():
            try:
                token = getattr(settings, 'GITHUB_API_TOKEN', None) or None
                collector = GitHubCollector(token=token, delete_on_exit=False)
                collector.clone_url(sourcerepo.url, pull=False)
                readme = collector.get_readme()
                if readme:
                    crawled_pages[f"{sourcerepo.url}/README.md"] = readme
                    self.stdout.write(f"  Fetched README.md from {sourcerepo.url} ({len(readme):,} chars)")
                else:
                    self.stdout.write(f"  No README.md found in {sourcerepo.url}")
            except Exception:
                LOG.warning("Could not fetch README from %s", sourcerepo.url, exc_info=True)
        else:
            LOG.warning(f"Not retrieving {system.name} README [sourcerepo={sourcerepo}]")

        # --- 4. Load taxonomy ---
        features = list(Feature.objects.prefetch_related('options').order_by('category', 'label'))
        missing_sv_fields = [f for f in missing_fields if f in M2M_ATTR_SLUGS]
        attributes = list(
            Attribute.objects
            .filter(sv_field__in=missing_sv_fields)
            .prefetch_related('options')
            .order_by('name')
        )

        # --- 4b. Text fields to revise rather than rewrite ---
        # A description or history requested although it already has text (via
        # --fields or --force-field) is given to the LLM to improve, not replace
        revise_fields = [f for f in SIMPLE_TEXT_FIELDS
                         if f in missing_fields and not _is_field_empty(current, f)]
        if revise_fields:
            self.stdout.write(f"Revising existing text: {', '.join(revise_fields)}")

        # --- 5. Call LLM ---

        org_names = [o.name for o in current.developer_orgs.all()]
        enricher.set_context(name=system.name, organization=org_names[0] if org_names else '')

        if not per_feature:
            # Single comprehensive call
            if missing_features and current.docs_url_id:
                self.stdout.write(self.style.WARNING(
                    "  Not using the system's documentation pages for its features; add --per-feature to do so"))
            self.stdout.write("Calling LLM (single call)...")
            prompt = enricher.build_system_prompt(system=system, current_version=current,
                                                  fields=missing_fields + (['features'] if missing_features else []),
                                                  features=missing_features, attributes=attributes,
                                                  crawled_pages=crawled_pages, revise_fields=revise_fields)
            LOG.log(TRACE, prompt)
            # sys.exit(1)
            try:
                tool = build_system_enrichment_tool(missing_fields, missing_features, attributes)
                enrichment = enricher.call_llm(prompt, tool, model_override, dry_run=dry_run)
            except Exception as e:
                raise CommandError(f"LLM call failed: {e}")
        else:
            # Per-feature calls — merge results into enrichment dict
            if missing_fields:
                self.stdout.write("Calling LLM for metadata fields...")
                prompt = enricher.build_system_prompt(system=system, current_version=current, fields=missing_fields,
                                                      features=[], attributes=attributes, crawled_pages=crawled_pages,
                                                      revise_fields=revise_fields)
                try:
                    tool = build_system_enrichment_tool(missing_fields, [], attributes)
                    enrichment = enricher.call_llm(prompt, tool, model_override, dry_run=dry_run)
                except Exception as e:
                    raise CommandError(f"LLM call failed: {e}")

            enrichment.setdefault('citations', [])
            docs_pages = self._get_docs_contents(system, current, enricher, options) if missing_features else []
            page_texts: dict[int, tuple[CitationUrl, str]] = {}
            mapping: list[str] = []
            for feature in missing_features:
                page, page_text = None, ''
                if docs_pages:
                    page, page_text, reason = self._select_docs_page(
                        system, feature, enricher, docs_pages, page_texts, options)
                else:
                    reason = 'no documentation pages'
                mapping.append(f"{feature.slug} -> " + (
                    f"{page.url} ({page.last_title or 'no title'})" if page else f"fallback ({reason})"))
                LOG.debug("Docs page: %s", mapping[-1])

                self.stdout.write(f"  Calling LLM for feature: {feature.label}")
                if page:
                    prompt = enricher.build_feature_prompt(system, feature, {page.url: page_text}, docs_page=True)
                else:
                    prompt = enricher.build_feature_prompt(system, feature, crawled_pages)
                try:
                    feature_tool = build_system_enrichment_tool([], [feature], [], citations=page is None)
                    result = enricher.call_llm(prompt, feature_tool, model_override, dry_run=dry_run)
                    key = feature_key(feature)
                    if page:
                        # The page is the only citation, not the URLs the LLM suggests
                        option_slugs, description, _ = _feature_selection(result.get(key))
                        if option_slugs:
                            enrichment[key] = {'options': option_slugs, 'description': description}
                            feature_pages[key] = page
                        continue
                    if key in result:
                        enrichment[key] = result[key]
                    enrichment['citations'].extend(result.get('citations', []))
                except Exception as e:
                    LOG.warning(f"LLM call failed for feature {feature.slug}: {e}")
            if mapping:
                LOG.debug("Docs pages used for %s:\n%s", system.name, '\n'.join(f"  {m}" for m in mapping))

        # --- 6. Validate citations ---
        self.stdout.write("Validating citations...")
        raw_citations = list(enrichment.get('citations') or []) + _feature_citations(enrichment, missing_features)
        valid_citations = enricher.validate_citations(raw_citations, system, skip_spamcheck=options['skip_spamcheck'])
        self.stdout.write(f"  {len(valid_citations)}/{len(raw_citations)} citations valid")

        # Drop citations that are simply the system's own known URLs — those are
        # already stored as FK fields and should not also appear as free citations.
        known_urls = {
            c.url
            for field in URL_FK_FIELDS
            if (c := getattr(current, field)) is not None
        }
        before = len(valid_citations)
        valid_citations = {url: val for url, val in valid_citations.items() if url not in known_urls}
        if len(valid_citations) < before:
            self.stdout.write(f"  Excluded {before - len(valid_citations)} known system URL(s) from citations")

        # Added last because a feature's page is always cited, even if it is the docs_url itself
        for key, page in feature_pages.items():
            valid_citations.setdefault(page.url, (page, []))[1].append(key)
        return enrichment, valid_citations

    def _get_docs_contents(self, system: System, current: SystemVersion, enricher: BaseEnricher,
                           options: dict) -> list[tuple[CitationUrl, str]]:
        """The (page, title) table of contents of the system's docs_url, extracted by the LLM
        from the links on that page. Empty if there is no docs_url or it cannot be used."""
        docs: CitationUrl | None = current.docs_url
        if docs is None:
            LOG.debug("%s has no docs_url", system.name)
            return []

        self.stdout.write(f"Extracting documentation contents from {docs.url}...")
        docs_id = docs.pk
        try:
            docs, content = crawl_citation(
                docs, system=system, skip_spamcheck=options['skip_spamcheck'],
                recrawl_cutoff=timezone.now() - timedelta(days=options['recrawl_after']),
            )
            if docs.pk != docs_id:
                # Merged into another CitationUrl: the old one no longer exists, so
                # it must not be copied from *current* to the new version
                for field in URL_FK_FIELDS:
                    if getattr(current, f'{field}_id') == docs_id:
                        setattr(current, field, docs)
            links = get_citation_links(docs, content) if content else []
            if not links:
                self.stdout.write(f"  No links found on {docs.url}")
                return []
            prompt = enricher.build_docs_contents_prompt(system, docs.url, links)
            result = enricher.call_llm(prompt, DOCS_CONTENTS_TOOL, options['model'], dry_run=options['dry_run'])
        except Exception as e:
            LOG.warning(f"Could not get the documentation contents from {docs.url}: {e}")
            return []
        if options['dry_run']:
            return []

        pages: dict[int, tuple[CitationUrl, str]] = {}
        entries = [e for e in (result.get('pages') or []) if isinstance(e, dict)]
        for entry in entries:
            if len(pages) >= settings.DBDB_ENRICHMENT_DOCS_MAX_PAGES:
                break
            number = _parse_number(entry.get('link'))
            if not 1 <= number <= len(links):
                LOG.debug("Dropping documentation page with unknown link number %r", entry.get('link'))
                continue
            url, link_text = links[number - 1]
            title = str(entry.get('title') or link_text).strip()
            citation = _store_docs_page(url, title)
            if citation is None:
                LOG.debug("Dropping unusable documentation page %s", url)
                continue
            pages.setdefault(citation.pk, (citation, title))
        LOG.debug("Documentation links of %s: %d collected, %d selected by the LLM, %d kept, %d dropped",
                  system.name, len(links), len(entries), len(pages), len(entries) - len(pages))
        self.stdout.write(f"  Found {len(pages)} documentation page(s)")
        return list(pages.values())

    def _select_docs_page(self, system: System, feature: Feature, enricher: BaseEnricher,
                          docs_pages: list[tuple[CitationUrl, str]],
                          page_texts: dict[int, tuple[CitationUrl, str]],
                          options: dict) -> tuple[CitationUrl | None, str, str]:
        """Let the LLM pick the page of *docs_pages* for *feature* and fetch it.

        Returns (page, text, ''), or (None, '', reason) if there is no usable page.
        *page_texts* keeps the pages fetched so far, by their number."""
        try:
            prompt = enricher.build_docs_selection_prompt(system, feature, [(c.url, t) for c, t in docs_pages])
            result = enricher.call_llm(prompt, DOCS_PAGE_SELECTION_TOOL, options['model'])
        except Exception as e:
            LOG.warning(f"Could not select a documentation page for feature {feature.slug}: {e}")
            return None, '', 'page selection failed'

        number = _parse_number(result.get('page'))
        if not 1 <= number <= len(docs_pages):
            return None, '', 'no page selected'

        if number not in page_texts:
            citation, text = docs_pages[number - 1][0], ''
            try:
                citation, content = crawl_citation(
                    citation, system=system, skip_spamcheck=options['skip_spamcheck'],
                    recrawl_cutoff=timezone.now() - timedelta(days=options['recrawl_after']),
                )
                if content:
                    text = get_citation_main_text(citation, content, settings.DBDB_ENRICHMENT_DOCS_CHARS)
            except Exception as e:
                LOG.warning(f"Could not fetch documentation page {citation.url}: {e}")
            page_texts[number] = (citation, text)
        citation, text = page_texts[number]
        if not text:
            return None, '', f"could not read {citation.url}"
        return citation, text, ''
