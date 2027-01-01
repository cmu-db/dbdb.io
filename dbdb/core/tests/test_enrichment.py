"""
Tests for the enrich_system management command's attribute-loading logic.

Attribute.sv_field stores the SystemVersion M2M field name (e.g. 'licenses'),
NOT the Attribute slug (e.g. 'license').  The query in enrich_system.handle()
must filter by sv_field__in=<sv-field-names> — the keys of M2M_ATTR_SLUGS —
not by the dict values, which are Attribute slugs used later for option lookups.
"""
import os
import shutil
import subprocess
import tempfile
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from dbdb.core.management.commands.enrich_system import (
    M2M_ATTR_SLUGS,
    Command as EnrichSystemCommand,
)
from dbdb.core.management.commands.enrich_organization import (
    Command as EnrichOrgCommand,
    _validate_crunchbase_url,
    _validate_linkedin_url,
)
from dbdb.core.models import Attribute, AttributeOption, CitationUrl, CitationUrlContent, Organization, System, SystemVersion
from dbdb.core.utils.enrichment.base import BaseEnricher
from dbdb.core.utils.repository import get_repo_start_year
from dbdb.core.utils.versions import clone_system_version

User = get_user_model()

_FIXTURES = [
    'adminuser.json',
    'core_features.json',
    'core_attributes.json',
    'core_system.json',
]

_ORG_FIXTURES = _FIXTURES + ['core_organizations.json']


def _options(**overrides):
    opts = {
        'dry_run': False,
        'recrawl_after': 7,
        'skip_spamcheck': True,
        'enricher': 'mock',
        'model': None,
        'skip_field': [],
        'force_field': [],
        'fields': None,
        'per_feature': False,
        'include_urls': False,
        'mode': 'extract-urls',
    }
    opts.update(overrides)
    return opts


class MockEnricher(BaseEnricher):
    """LLM backend that returns a fixed dict without making any API calls."""

    def __init__(self, response: dict):
        self._response = response

    def call_llm(self, user_prompt, tool_schema, model_override=None, dry_run=False):
        return dict(self._response)


def _load_attributes_for_missing_fields(missing_fields: list[str]) -> list[Attribute]:
    """Mirror the production query from enrich_system.handle()."""
    missing_sv_fields = [f for f in missing_fields if f in M2M_ATTR_SLUGS]
    return list(
        Attribute.objects
        .filter(sv_field__in=missing_sv_fields)
        .order_by('sv_field')
    )


class EnrichSystemAttributeLoadingTestCase(TestCase):

    fixtures = ['core_features.json', 'core_attributes.json']

    def test_loads_only_the_requested_m2m_attributes(self):
        attrs = _load_attributes_for_missing_fields(['licenses', 'oses'])
        sv_fields = [a.sv_field for a in attrs]
        self.assertIn('licenses', sv_fields)
        self.assertIn('oses', sv_fields)
        self.assertNotIn('project_types', sv_fields)
        self.assertNotIn('written_in', sv_fields)

    def test_loads_all_m2m_attributes_when_all_fields_missing(self):
        attrs = _load_attributes_for_missing_fields(list(M2M_ATTR_SLUGS.keys()))
        returned_sv_fields = {a.sv_field for a in attrs}
        for sv_field in M2M_ATTR_SLUGS:
            if Attribute.objects.filter(sv_field=sv_field).exists():
                self.assertIn(
                    sv_field, returned_sv_fields,
                    f"Attribute with sv_field='{sv_field}' should be loaded when that field is missing",
                )

    def test_loads_no_attributes_when_no_m2m_fields_missing(self):
        attrs = _load_attributes_for_missing_fields(['description', 'history', 'start_year'])
        self.assertEqual(attrs, [])

    def test_sv_field_stores_field_names_not_attribute_slugs(self):
        """
        Regression guard: Attribute.sv_field stores SV field names ('licenses'),
        not Attribute slugs ('license').  Filtering by M2M_ATTR_SLUGS.values()
        is therefore wrong and returns far fewer results than filtering by keys.
        """
        correct = Attribute.objects.filter(sv_field__in=list(M2M_ATTR_SLUGS.keys()))
        regressed = Attribute.objects.filter(sv_field__in=list(M2M_ATTR_SLUGS.values()))
        self.assertGreater(
            correct.count(), regressed.count(),
            "sv_field__in=keys must match more Attributes than sv_field__in=values; "
            "if equal, the fixture data or M2M_ATTR_SLUGS may have changed",
        )


# ---------------------------------------------------------------------------
# SystemVersion.twitter_handle property tests
# ---------------------------------------------------------------------------

class TwitterHandlePropertyTestCase(TestCase):

    fixtures = _FIXTURES

    def _make_sv_with_url(self, url):
        citation = CitationUrl.objects.create(url=url, status=CitationUrl.Status.UNKNOWN)
        sv = SystemVersion.objects.filter(is_current=True).first()
        sv.twitter_url = citation
        return sv

    def test_twitter_com_url(self):
        sv = self._make_sv_with_url('https://twitter.com/sqlite')
        self.assertEqual(sv.twitter_handle, '@sqlite')

    def test_x_com_url(self):
        sv = self._make_sv_with_url('https://x.com/sqlite')
        self.assertEqual(sv.twitter_handle, '@sqlite')

    def test_url_with_at_prefix(self):
        sv = self._make_sv_with_url('https://twitter.com/@sqlite')
        self.assertEqual(sv.twitter_handle, '@sqlite')

    def test_unrecognised_domain_returns_none(self):
        sv = self._make_sv_with_url('https://example.com/nottwitter')
        self.assertIsNone(sv.twitter_handle)

    def test_no_twitter_url_returns_none(self):
        sv = SystemVersion.objects.filter(is_current=True).first()
        sv.twitter_url = None
        sv.twitter_url_id = None
        self.assertIsNone(sv.twitter_handle)


# ---------------------------------------------------------------------------
# _validate_linkedin_url unit tests
# ---------------------------------------------------------------------------

class ValidateLinkedInUrlTestCase(TestCase):

    def test_company_url_accepted(self):
        result = _validate_linkedin_url('https://www.linkedin.com/company/wu-tang-financial')
        self.assertEqual(result, 'https://www.linkedin.com/company/wu-tang-financial')

    def test_in_url_accepted(self):
        result = _validate_linkedin_url('https://linkedin.com/in/rza')
        self.assertEqual(result, 'https://www.linkedin.com/in/rza')

    def test_school_url_accepted(self):
        result = _validate_linkedin_url('https://www.linkedin.com/school/shaolin-school')
        self.assertEqual(result, 'https://www.linkedin.com/school/shaolin-school')

    def test_non_linkedin_returns_none(self):
        self.assertIsNone(_validate_linkedin_url('https://example.com/company/foo'))

    def test_empty_returns_none(self):
        self.assertIsNone(_validate_linkedin_url(''))


# ---------------------------------------------------------------------------
# _validate_crunchbase_url unit tests
# ---------------------------------------------------------------------------

class ValidateCrunchbaseUrlTestCase(TestCase):

    def test_organization_url_accepted(self):
        result = _validate_crunchbase_url('https://www.crunchbase.com/organization/ol-dirty-bastard-corp')
        self.assertEqual(result, 'https://www.crunchbase.com/organization/ol-dirty-bastard-corp')

    def test_person_url_accepted(self):
        result = _validate_crunchbase_url('https://crunchbase.com/person/rza')
        self.assertEqual(result, 'https://www.crunchbase.com/person/rza')

    def test_trailing_slash_stripped(self):
        result = _validate_crunchbase_url('https://www.crunchbase.com/organization/wu-tang/')
        self.assertEqual(result, 'https://www.crunchbase.com/organization/wu-tang')

    def test_non_crunchbase_returns_none(self):
        self.assertIsNone(_validate_crunchbase_url('https://example.com/organization/foo'))

    def test_empty_returns_none(self):
        self.assertIsNone(_validate_crunchbase_url(''))


# ---------------------------------------------------------------------------
# HomepageUrlSystemExtractionTestCase
# ---------------------------------------------------------------------------

_HOMEPAGE_HTML = (
    '<html><head></head><body>'
    '<a href="https://sqlite.org/docs">Docs</a>'
    '<a href="https://twitter.com/sqlite">Twitter</a>'
    '</body></html>'
)

_NO_OP_CRAWL = patch(
    'dbdb.core.management.commands.enrich_system.crawl_citation_url',
    return_value='',
)


@override_settings(DBDB_BOT_ACCOUNT='admin')
class HomepageUrlSystemExtractionTestCase(TestCase):

    fixtures = _FIXTURES

    def setUp(self):
        self.system = System.objects.get(slug='sqlite')
        self.current = SystemVersion.objects.get(system=self.system, is_current=True)
        self.admin_user = User.objects.get(username='admin')

        # Create a homepage CitationUrl and pre-populate its HTML content
        self.homepage = CitationUrl.objects.create(
            url='https://sqlite.org/',
            status=CitationUrl.Status.VALID,
        )
        CitationUrlContent.objects.create(citation=self.homepage, raw=_HOMEPAGE_HTML)

        # Wire the current version to the homepage
        self.current.system_url = self.homepage
        self.current.save(update_fields=['system_url'])

        self.cmd = EnrichSystemCommand()

    def _call(self, enricher, **opt_overrides):
        opts = _options(**opt_overrides)
        with _NO_OP_CRAWL:
            self.cmd._extract_urls_one(self.system, self.current, opts, enricher=enricher)

    def test_extracts_docs_url_creates_pending_version(self):
        # Pre-create the docs CitationUrl so the code reuses it (bypasses HTTP)
        docs_citation = CitationUrl.objects.create(
            url='https://sqlite.org/docs',
            status=CitationUrl.Status.VALID,
        )
        enricher = MockEnricher({'docs_url': 'https://sqlite.org/docs'})
        self._call(enricher)

        pending = self.system.pending_version()
        self.assertIsNotNone(pending, "A pending SystemVersion should have been created")
        self.assertEqual(pending.docs_url_id, docs_citation.pk)

    def test_extracts_twitter_handle_from_url(self):
        CitationUrl.objects.create(
            url='https://twitter.com/sqlite',
            status=CitationUrl.Status.VALID,
        )
        enricher = MockEnricher({'twitter_url': 'https://twitter.com/sqlite'})
        self._call(enricher)

        pending = self.system.pending_version()
        self.assertIsNotNone(pending)
        self.assertEqual(pending.twitter_handle, '@sqlite')

    def test_skips_when_all_fields_already_set(self):
        docs_citation = CitationUrl.objects.create(
            url='https://sqlite.org/docs',
            status=CitationUrl.Status.VALID,
        )
        blog_citation = CitationUrl.objects.create(
            url='https://sqlite.org/blog',
            status=CitationUrl.Status.VALID,
        )
        twitter_citation = CitationUrl.objects.create(
            url='https://twitter.com/sqlite',
            status=CitationUrl.Status.VALID,
        )
        self.current.docs_url = docs_citation
        self.current.blog_url = blog_citation
        self.current.twitter_url = twitter_citation
        self.current.save(update_fields=['docs_url', 'blog_url', 'twitter_url'])

        enricher = MockEnricher({'docs_url': 'https://sqlite.org/docs', 'twitter_url': 'https://twitter.com/sqlite'})
        self._call(enricher)

        self.assertIsNone(self.system.pending_version())

    def test_skips_when_no_system_url(self):
        self.current.system_url = None
        self.current.save(update_fields=['system_url'])

        enricher = MockEnricher({'twitter_url': 'https://twitter.com/sqlite'})
        self._call(enricher)

        self.assertIsNone(self.system.pending_version())

    def test_dry_run_does_not_create_pending_version(self):
        enricher = MockEnricher({'twitter_url': 'https://twitter.com/sqlite'})
        self._call(enricher, dry_run=True)

        self.assertIsNone(self.system.pending_version())

    def test_both_modes_share_single_pending_version(self):
        CitationUrl.objects.create(
            url='https://twitter.com/sqlite',
            status=CitationUrl.Status.VALID,
        )
        # Simulate what _enrich_one() would create: a pending SystemVersion
        pending = clone_system_version(
            self.current,
            approved=False,
            creator=self.admin_user,
            comment='enrich_one result',
        )

        # Now _extract_urls_one() should reuse the existing pending, not create a second
        enricher = MockEnricher({'twitter_url': 'https://twitter.com/sqlite'})
        self._call(enricher)

        all_pending = SystemVersion.objects.filter(system=self.system, approved=False)
        self.assertEqual(all_pending.count(), 1, "Only one pending SystemVersion should exist")
        pending.refresh_from_db()
        self.assertEqual(pending.twitter_handle, '@sqlite')

    def test_extracts_blog_url_creates_pending_version(self):
        blog_citation = CitationUrl.objects.create(
            url='https://sqlite.org/blog',
            status=CitationUrl.Status.VALID,
        )
        enricher = MockEnricher({'blog_url': 'https://sqlite.org/blog'})
        self._call(enricher)

        pending = self.system.pending_version()
        self.assertIsNotNone(pending, "A pending SystemVersion should have been created")
        self.assertEqual(pending.blog_url_id, blog_citation.pk)

    def test_invalid_docs_url_not_saved(self):
        # Patch process_citation_url to simulate an unreachable URL
        dead_result = {'status': CitationUrl.Status.DEAD}
        with patch(
            'dbdb.core.management.commands.enrich_system.process_citation_url',
            side_effect=lambda citation, **kw: (citation, dead_result),
        ):
            enricher = MockEnricher({'docs_url': 'https://this-url-fails.invalid/'})
            self._call(enricher)

        self.assertIsNone(self.system.pending_version())

    def test_dead_existing_docs_url_not_assigned(self):
        CitationUrl.objects.create(
            url='https://sqlite.org/docs',
            status=CitationUrl.Status.DEAD,
        )
        enricher = MockEnricher({'docs_url': 'https://sqlite.org/docs'})
        self._call(enricher)

        self.assertIsNone(self.system.pending_version())

    def test_dead_existing_blog_url_not_assigned(self):
        CitationUrl.objects.create(
            url='https://sqlite.org/blog',
            status=CitationUrl.Status.DEAD,
        )
        enricher = MockEnricher({'blog_url': 'https://sqlite.org/blog'})
        self._call(enricher)

        self.assertIsNone(self.system.pending_version())

    def test_relative_docs_url_resolved_against_homepage(self):
        docs_citation = CitationUrl.objects.create(
            url='https://sqlite.org/docs',
            status=CitationUrl.Status.VALID,
        )
        enricher = MockEnricher({'docs_url': '/docs'})
        self._call(enricher)

        pending = self.system.pending_version()
        self.assertIsNotNone(pending)
        self.assertEqual(pending.docs_url_id, docs_citation.pk)


# ---------------------------------------------------------------------------
# HomepageUrlOrgExtractionTestCase
# ---------------------------------------------------------------------------

_ORG_HOMEPAGE_HTML = (
    '<html><body>'
    '<a href="https://www.linkedin.com/company/wu-tang-financial">LinkedIn</a>'
    '</body></html>'
)

_NO_OP_ORG_CRAWL = patch(
    'dbdb.core.management.commands.enrich_organization.crawl_citation_url',
    return_value='',
)


@override_settings(DBDB_BOT_ACCOUNT='admin')
class HomepageUrlOrgExtractionTestCase(TestCase):

    fixtures = _ORG_FIXTURES

    def setUp(self):
        self.org = Organization.objects.get(slug='wu-tang-financial')

        self.homepage = CitationUrl.objects.create(
            url='https://wu-tang-financial.example/',
            status=CitationUrl.Status.VALID,
        )
        CitationUrlContent.objects.create(citation=self.homepage, raw=_ORG_HOMEPAGE_HTML)

        self.org.url = self.homepage
        self.org.linkedin_url = None
        self.org.save(update_fields=['url', 'linkedin_url'])

        self.cmd = EnrichOrgCommand()

    def _call(self, enricher, **opt_overrides):
        opts = _options(**opt_overrides)
        with _NO_OP_ORG_CRAWL:
            self.cmd._extract_urls_one(self.org, opts, enricher=enricher)

    def test_extracts_valid_linkedin_url(self):
        linkedin_url = 'https://www.linkedin.com/company/wu-tang-financial'
        CitationUrl.objects.create(url=linkedin_url, status=CitationUrl.Status.VALID)

        enricher = MockEnricher({'linkedin_url': linkedin_url})
        self._call(enricher)

        self.org.refresh_from_db()
        self.assertIsNotNone(self.org.linkedin_url_id)
        self.assertEqual(self.org.linkedin_url.url, linkedin_url)

    def test_rejects_invalid_linkedin_url(self):
        enricher = MockEnricher({'linkedin_url': 'https://example.com/notlinkedin'})
        self._call(enricher)

        self.org.refresh_from_db()
        self.assertIsNone(self.org.linkedin_url_id)

    def test_extracts_crunchbase_url(self):
        crunchbase_url = 'https://www.crunchbase.com/organization/wu-tang-financial'
        enricher = MockEnricher({'crunchbase_url': crunchbase_url})
        self._call(enricher)

        self.org.refresh_from_db()
        self.assertIsNotNone(self.org.crunchbase_url_id)
        self.assertEqual(self.org.crunchbase_url.url, crunchbase_url)

    def test_rejects_invalid_crunchbase_url(self):
        enricher = MockEnricher({'crunchbase_url': 'https://example.com/org/foo'})
        self._call(enricher)

        self.org.refresh_from_db()
        self.assertIsNone(self.org.crunchbase_url_id)

    def test_skips_when_both_urls_already_set(self):
        linkedin = CitationUrl.objects.create(
            url='https://www.linkedin.com/company/wu-tang-financial',
            status=CitationUrl.Status.VALID,
        )
        crunchbase = CitationUrl.objects.create(
            url='https://www.crunchbase.com/organization/wu-tang-financial',
            status=CitationUrl.Status.IGNORE,
        )
        self.org.linkedin_url = linkedin
        self.org.crunchbase_url = crunchbase
        self.org.save(update_fields=['linkedin_url', 'crunchbase_url'])

        did_work = False
        opts = _options()
        with _NO_OP_ORG_CRAWL:
            did_work = self.cmd._extract_urls_one(self.org, opts, enricher=MockEnricher({}))

        self.assertFalse(did_work, "_extract_urls_one should return False when all fields are set")

    def test_skips_when_linkedin_already_set(self):
        existing = CitationUrl.objects.create(
            url='https://www.linkedin.com/company/existing',
            status=CitationUrl.Status.VALID,
        )
        self.org.linkedin_url = existing
        self.org.save(update_fields=['linkedin_url'])

        enricher = MockEnricher({'linkedin_url': 'https://www.linkedin.com/company/wu-tang-financial'})
        self._call(enricher)

        self.org.refresh_from_db()
        self.assertEqual(self.org.linkedin_url_id, existing.pk, "linkedin_url should not be overwritten")

    def test_skips_when_no_org_url(self):
        self.org.url = None
        self.org.save(update_fields=['url'])

        enricher = MockEnricher({'linkedin_url': 'https://www.linkedin.com/company/wu-tang-financial'})
        self._call(enricher)

        self.org.refresh_from_db()
        self.assertIsNone(self.org.linkedin_url_id)

    def test_dry_run_does_not_save(self):
        enricher = MockEnricher({'linkedin_url': 'https://www.linkedin.com/company/wu-tang-financial'})
        self._call(enricher, dry_run=True)

        self.org.refresh_from_db()
        self.assertIsNone(self.org.linkedin_url_id)

    def test_relative_url_rejected_by_validator(self):
        # Relative paths can't resolve to a valid linkedin/crunchbase URL, so
        # they are logged as invalid and the field is left unset.
        enricher = MockEnricher({'linkedin_url': '/company/wu-tang-financial'})
        self._call(enricher)

        self.org.refresh_from_db()
        self.assertIsNone(self.org.linkedin_url_id)


# ---------------------------------------------------------------------------
# clone_system_version M2M field copy
# ---------------------------------------------------------------------------

@override_settings(DBDB_BOT_ACCOUNT='admin')
class CloneSystemVersionM2MTestCase(TestCase):
    """
    Regression: copy.copy() shares _prefetched_objects_cache with the source
    object, so M2M fields that were prefetch_related before cloning end up
    empty on the new SystemVersion (the stale cache makes Django believe the
    through-table rows already exist).  tags is unaffected because
    enrich_system.py does not prefetch it.
    """

    fixtures = _FIXTURES

    def setUp(self):
        self.system = System.objects.get(slug='sqlite')
        self.version = SystemVersion.objects.get(system=self.system, is_current=True)
        self.admin_user = User.objects.get(username='admin')

        def _opt(attr_slug, slug, name):
            attr = Attribute.objects.get(slug=attr_slug)
            opt, _ = AttributeOption.objects.get_or_create(
                attribute=attr, slug=slug, defaults={'name': name}
            )
            return opt

        self.opt_project_type = _opt('project-type', 'commercial', 'Commercial')
        self.opt_license      = _opt('license', 'apache-2', 'Apache 2')
        self.opt_os           = _opt('os', 'linux', 'Linux')
        self.opt_written_in   = _opt('programming-language', 'c', 'C')
        self.opt_tag          = _opt('tag', 'relational', 'Relational')

        self.version.project_types.add(self.opt_project_type)
        self.version.licenses.add(self.opt_license)
        self.version.oses.add(self.opt_os)
        self.version.written_in.add(self.opt_written_in)
        self.version.tags.add(self.opt_tag)

    def _assert_m2m(self, clone):
        """Assert that all options added in setUp are present on the clone."""
        self.assertIn(self.opt_project_type, list(clone.project_types.all()))
        self.assertIn(self.opt_license,      list(clone.licenses.all()))
        self.assertIn(self.opt_os,           list(clone.oses.all()))
        self.assertIn(self.opt_written_in,   list(clone.written_in.all()))
        self.assertIn(self.opt_tag,          list(clone.tags.all()))

    def test_m2m_fields_copied_when_source_is_prefetched(self):
        """All M2M fields survive cloning even when the source was loaded with
        prefetch_related, which is how enrich_system.py always loads versions."""
        prefetched = SystemVersion.objects.prefetch_related(
            'project_types', 'licenses', 'oses', 'written_in',
            'features', 'features__options',
        ).get(pk=self.version.pk)

        clone = clone_system_version(prefetched, creator=self.admin_user, comment='test')

        self._assert_m2m(clone)

    def test_m2m_fields_copied_without_prefetch(self):
        """Baseline: M2M fields are copied correctly when source is not prefetched."""
        clone = clone_system_version(self.version, creator=self.admin_user, comment='test')

        self._assert_m2m(clone)


class EnrichSystemKeywordLookupTestCase(TestCase):
    """A numeric KEYWORD selects System.id; anything else matches slugs."""

    fixtures = _FIXTURES

    def setUp(self):
        # Its slug contains "1", so an id lookup for 1 must not pick it up
        self.ghostface = System.objects.create(name='Ghostface 1', slug='ghostface-1')
        SystemVersion.objects.create(system=self.ghostface, is_current=True, approved=True,
                                     creator=User.objects.get(username='admin'))

    def _selected(self, *keywords) -> list[str]:
        selected = []

        def record(cmd, system, current, options):
            selected.append(system.slug)
            return False

        with patch.object(EnrichSystemCommand, '_enrich_one', record):
            call_command('enrich_system', *keywords, stdout=StringIO(), stderr=StringIO())
        return selected

    def test_numeric_keyword_matches_id(self):
        self.assertEqual(self._selected('1'), ['sqlite'])

    def test_numeric_keyword_matches_new_system_id(self):
        self.assertEqual(self._selected(str(self.ghostface.id)), ['ghostface-1'])

    def test_text_keyword_matches_slug(self):
        self.assertEqual(self._selected('ghostface'), ['ghostface-1'])

    def test_unknown_id_raises(self):
        with self.assertRaisesMessage(CommandError, "No system found with keyword '999999'"):
            self._selected('999999')


# ---------------------------------------------------------------------------
# start_year from the source repository's first commit
# ---------------------------------------------------------------------------

def _git(cwd: str, *args: str, date: str | None = None) -> None:
    env = {**os.environ, 'GIT_AUTHOR_NAME': 'RZA', 'GIT_AUTHOR_EMAIL': 'rza@example.com',
           'GIT_COMMITTER_NAME': 'RZA', 'GIT_COMMITTER_EMAIL': 'rza@example.com'}
    if date:
        env['GIT_AUTHOR_DATE'] = env['GIT_COMMITTER_DATE'] = date
    subprocess.run(['git', *args], cwd=cwd, env=env, check=True, capture_output=True)


class GetRepoStartYearTestCase(TestCase):
    """get_repo_start_year() reads the cached clone in DBDB_SOURCEREPO_DIRECTORY."""

    URL = 'https://github.com/wutang/ghostface'

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        # Upstream repo with commits in 1993 and 1997
        self.upstream = os.path.join(self.root, 'upstream')
        os.makedirs(self.upstream)
        _git(self.upstream, 'init', '-q')
        _git(self.upstream, 'commit', '-q', '--allow-empty', '-m', 'Enter the Wu-Tang', date='1993-11-09T12:00:00')
        _git(self.upstream, 'commit', '-q', '--allow-empty', '-m', 'Wu-Tang Forever', date='1997-06-03T12:00:00')
        self.clone_root = os.path.join(self.root, 'clones')
        self.cached = os.path.join(self.clone_root, 'wutang', 'ghostface')
        os.makedirs(os.path.dirname(self.cached))

    def _start_year(self):
        with override_settings(DBDB_SOURCEREPO_DIRECTORY=self.clone_root):
            return get_repo_start_year(self.URL)

    def test_uses_cached_clone(self):
        _git(self.clone_root, 'clone', '-q', self.upstream, self.cached)
        self.assertEqual(self._start_year(), 1993)

    def test_shallow_clone_returns_none(self):
        _git(self.clone_root, 'clone', '-q', '--depth=1', f'file://{self.upstream}', self.cached)
        self.assertIsNone(self._start_year())

    def test_unknown_host_uses_cached_clone(self):
        cached = os.path.join(self.clone_root, 'killah', 'priest')
        _git(self.clone_root, 'clone', '-q', self.upstream, cached)
        with override_settings(DBDB_SOURCEREPO_DIRECTORY=self.clone_root):
            self.assertEqual(get_repo_start_year('https://git.example.com/killah/priest.git'), 1993)

    def test_not_a_git_repo_returns_none(self):
        with override_settings(DBDB_SOURCEREPO_DIRECTORY=self.clone_root):
            self.assertIsNone(get_repo_start_year(f'file://{self.root}/missing'))


class _NoLLMEnricher(MockEnricher):
    def call_llm(self, *args, **kwargs):
        raise AssertionError("LLM must not be called")


@override_settings(DBDB_BOT_ACCOUNT='admin')
class EnrichSystemStartYearFromGitTestCase(TestCase):

    fixtures = _FIXTURES

    def setUp(self):
        self.system = System.objects.get(slug='sqlite')
        self.current = SystemVersion.objects.get(system=self.system, is_current=True)
        self.repo = CitationUrl.objects.create(url='https://github.com/wutang/ghostface',
                                               status=CitationUrl.Status.VALID)
        self.current.start_year = None
        self.current.sourcerepo_url = self.repo
        self.current.save(update_fields=['start_year', 'sourcerepo_url'])
        self.cmd = EnrichSystemCommand(stdout=StringIO(), stderr=StringIO())

    def _run(self, enricher, year, **overrides):
        opts = _options(**{'mode': 'enrich', 'fields': 'start_year', 'start_year_from_git': True, **overrides})
        with patch.object(BaseEnricher, 'create', return_value=enricher), \
             patch('dbdb.core.management.commands.enrich_system.GitHubCollector'), \
             patch('dbdb.core.management.commands.enrich_system.get_repo_start_year',
                   return_value=year) as git_mock:
            result = self.cmd._enrich_one(self.system, self.current, opts)
        return result, git_mock

    def test_git_year_saved_without_llm(self):
        result, git_mock = self._run(_NoLLMEnricher({}), 1993)
        self.assertTrue(result)
        git_mock.assert_called_once_with(self.repo.url)
        pending = self.system.pending_version()
        self.assertEqual(pending.start_year, 1993)
        self.assertIn(self.repo, pending.start_year_citations.all())
        self.assertIn('git first commit', pending.comment)

    def test_falls_back_to_llm_when_git_fails(self):
        self._run(MockEnricher({'start_year': 2001, 'citations': []}), None)
        self.assertEqual(self.system.pending_version().start_year, 2001)

    def test_flag_off_does_not_touch_git(self):
        _, git_mock = self._run(MockEnricher({'start_year': 2001, 'citations': []}), 1993,
                                start_year_from_git=False)
        git_mock.assert_not_called()
        self.assertEqual(self.system.pending_version().start_year, 2001)

    def test_dry_run_saves_nothing(self):
        result, _ = self._run(_NoLLMEnricher({}), 1993, dry_run=True)
        self.assertTrue(result)
        self.assertIsNone(self.system.pending_version())


class _RecordingEnricher(MockEnricher):
    """MockEnricher that keeps the prompts it was sent."""

    def __init__(self, response: dict):
        super().__init__(response)
        self.prompts = []

    def call_llm(self, user_prompt, tool_schema, model_override=None, dry_run=False):
        self.prompts.append(user_prompt)
        return super().call_llm(user_prompt, tool_schema, model_override, dry_run)


@override_settings(DBDB_BOT_ACCOUNT='admin')
class EnrichSystemReviseTextTestCase(TestCase):
    """A requested description/history that already has text is revised, not rewritten."""

    fixtures = _FIXTURES

    def setUp(self):
        self.system = System.objects.get(slug='sqlite')
        self.current = SystemVersion.objects.get(system=self.system, is_current=True)
        self.current.history = 'Created by RZA in 1993. The latest version is 3.1, released in 2018.'
        self.current.save(update_fields=['history'])
        self.cite = CitationUrl.objects.create(url='https://wutang.example/history', status=CitationUrl.Status.VALID)
        self.current.history_citations.add(self.cite)
        self.cmd = EnrichSystemCommand(stdout=StringIO(), stderr=StringIO())

    def _run(self, enricher, **overrides):
        opts = _options(**{'mode': 'enrich', **overrides})
        with patch.object(BaseEnricher, 'create', return_value=enricher), \
             patch('dbdb.core.management.commands.enrich_system.GitHubCollector'):
            return self.cmd._enrich_one(self.system, self.current, opts)

    def test_existing_history_given_for_revision(self):
        enricher = _RecordingEnricher({'history': 'Created by RZA in 1993.', 'citations': []})
        self._run(enricher, fields='history')
        prompt = enricher.prompts[0]
        self.assertIn('## Existing History (to revise)\nCreated by RZA in 1993. The latest version', prompt)
        self.assertIn('- https://wutang.example/history', prompt)
        self.assertIn('## How to revise existing text', prompt)
        self.assertIn('never say which release is the latest', prompt)
        self.assertNotIn('## Missing Fields to Fill', prompt)
        self.assertIn('Revising existing text: history', self.cmd.stdout.getvalue())
        pending = self.system.pending_version()
        self.assertEqual(pending.history, 'Created by RZA in 1993.')
        # The existing citations are kept
        self.assertIn(self.cite, pending.history_citations.all())

    def test_empty_history_is_filled_not_revised(self):
        SystemVersion.objects.filter(pk=self.current.pk).update(history='')
        self.current.refresh_from_db()
        enricher = _RecordingEnricher({'history': 'Created by GZA.', 'citations': []})
        self._run(enricher, fields='history')
        prompt = enricher.prompts[0]
        self.assertIn('## Missing Fields to Fill\nhistory', prompt)
        self.assertIn('## Rules for description and history', prompt)
        self.assertIn('## Formatting rules for text', prompt)
        self.assertNotIn('(to revise)', prompt)
        self.assertNotIn('## How to revise existing text', prompt)


@override_settings(DBDB_BOT_ACCOUNT='admin')
class EnrichSystemFeatureDetailsTestCase(TestCase):
    """Missing features are saved with the LLM's description and citation URLs."""

    fixtures = _FIXTURES

    def setUp(self):
        from django.utils import timezone
        from dbdb.core.management.commands.enrich_system import _get_missing_features
        self.system = System.objects.get(slug='sqlite')
        self.current = SystemVersion.objects.get(system=self.system, is_current=True)
        self.feature = next(f for f in _get_missing_features(self.current) if f.options.exists())
        self.option = self.feature.options.first()
        # Already checked, so validation does not fetch it
        self.cite = CitationUrl.objects.create(url='https://wutang.example/docs/feature',
                                               status=CitationUrl.Status.VALID, last_checked=timezone.now())
        self.cmd = EnrichSystemCommand(stdout=StringIO(), stderr=StringIO())

    def _run(self, value):
        from dbdb.core.utils.enrichment.schema import feature_key
        enricher = _RecordingEnricher({feature_key(self.feature): value, 'citations': []})
        opts = _options(mode='enrich', fields=self.feature.slug)
        with patch.object(BaseEnricher, 'create', return_value=enricher), \
             patch('dbdb.core.management.commands.enrich_system.GitHubCollector'):
            self.cmd._enrich_one(self.system, self.current, opts)
        return enricher, self.system.pending_version().features.get(feature=self.feature)

    def test_description_and_citations_saved(self):
        options = [self.option.slug] if self.feature.multivalued else self.option.slug
        enricher, sf = self._run({'options': options, 'description': 'Ghostface uses it.',
                                  'citations': [self.cite.url]})
        self.assertIn('## How to fill each feature', enricher.prompts[0])
        self.assertIn('## Formatting rules for text', enricher.prompts[0])
        self.assertEqual(list(sf.options.all()), [self.option])
        self.assertEqual(sf.description, 'Ghostface uses it.')
        self.assertEqual(list(sf.citations.all()), [self.cite])

    def test_bare_option_slugs_still_accepted(self):
        _, sf = self._run([self.option.slug])
        self.assertEqual(list(sf.options.all()), [self.option])
        self.assertEqual(sf.description, '')
        self.assertFalse(sf.citations.exists())


@override_settings(DBDB_BOT_ACCOUNT='admin')
class EnrichSystemRefreshAllFieldsTestCase(TestCase):
    """--fields=* requests every field (only empty URL fields) and every missing feature."""

    fixtures = _FIXTURES

    def setUp(self):
        self.system = System.objects.get(slug='sqlite')
        self.current = SystemVersion.objects.get(system=self.system, is_current=True)
        self.current.history = 'Created by Method Man.'
        self.current.start_year = 2000
        self.current.system_url = CitationUrl.objects.create(url='https://wutang.example',
                                                             status=CitationUrl.Status.VALID)
        self.current.docs_url = None
        self.current.save(update_fields=['history', 'start_year', 'system_url', 'docs_url'])
        self.cmd = EnrichSystemCommand(stdout=StringIO(), stderr=StringIO())

    def test_refresh_all_fields(self):
        from dbdb.core.management.commands.enrich_system import ALL_FIELDS, _refresh_all_fields
        fields = _refresh_all_fields(self.current)
        self.assertIn('history', fields)
        self.assertIn('start_year', fields)
        self.assertIn('licenses', fields)
        self.assertIn('docs_url', fields)
        self.assertNotIn('system_url', fields)
        self.assertEqual(fields, [f for f in ALL_FIELDS if f != 'system_url' and f in fields])

    def test_wildcard_requests_populated_fields_and_missing_features(self):
        from dbdb.core.management.commands.enrich_system import _get_missing_features
        enricher = _RecordingEnricher({'history': 'Created by Method Man in 1993.', 'start_year': 1993,
                                       'citations': []})
        opts = _options(mode='enrich', fields='*', skip_field=['wikipedia_url'])
        with patch.object(BaseEnricher, 'create', return_value=enricher), \
             patch('dbdb.core.management.commands.enrich_system.GitHubCollector'):
            self.cmd._enrich_one(self.system, self.current, opts)
        prompt = enricher.prompts[0]
        self.assertIn('## Fields to Revise\ndescription, history', prompt)
        fill = prompt.split('## Missing Fields to Fill\n', 1)[1].split('\n', 1)[0].split(', ')
        self.assertIn('start_year', fill)
        self.assertIn('features', fill)
        self.assertNotIn('wikipedia_url', fill)
        for feature in _get_missing_features(self.current):
            self.assertIn(f'- {feature.slug} (', prompt)
        pending = self.system.pending_version()
        self.assertEqual(pending.history, 'Created by Method Man in 1993.')
        self.assertEqual(pending.start_year, 1993)
        self.assertEqual(pending.system_url, self.current.system_url)


class EnrichOrgRefreshAllFieldsTestCase(TestCase):
    """--fields=* requests every Organization field, but only the empty URL fields."""

    fixtures = _ORG_FIXTURES

    def setUp(self):
        self.org = Organization.objects.get(slug='wu-tang-financial')
        self.org.description = 'Old description.'
        self.org.url = CitationUrl.objects.create(url='https://wu-tang-financial.example/',
                                                  status=CitationUrl.Status.VALID)
        self.org.linkedin_url = None
        self.org.save(update_fields=['description', 'url', 'linkedin_url'])
        self.cmd = EnrichOrgCommand(stdout=StringIO(), stderr=StringIO())

    def test_refresh_all_org_fields(self):
        from dbdb.core.management.commands.enrich_organization import ORG_ALL_FIELDS, _refresh_all_org_fields
        fields = _refresh_all_org_fields(self.org)
        self.assertIn('description', fields)
        self.assertIn('linkedin_url', fields)
        self.assertNotIn('url', fields)
        self.assertEqual(set(ORG_ALL_FIELDS) - set(fields), {'url'} | {
            f for f in ('wikipedia_url', 'crunchbase_url') if getattr(self.org, f'{f}_id')})

    def test_wildcard_refreshes_populated_description(self):
        enricher = _RecordingEnricher({'description': 'A financial firm run by Raekwon.', 'citations': []})
        with patch.object(BaseEnricher, 'create', return_value=enricher):
            self.cmd._enrich_one(self.org, _options(mode='enrich', fields='*'))
        self.assertIn('description', enricher.prompts[0])
        self.assertIn('Missing fields: description', self.cmd.stdout.getvalue())
        self.org.refresh_from_db()
        self.assertEqual(self.org.description, 'A financial firm run by Raekwon.')


_DOCS = 'https://docs.wutang.example/manual'
_DOCS_HTML = """
<nav><a href="/">Home</a></nav>
<a href="/manual/indexes#btree"><img></a> <a href="/manual/indexes">Index
 Structures</a>
<a href="/manual/storage/">Storage</a>
<a href="/manual/logging">Logging</a>
<a href="/pricing">Pricing</a>
<a href="/logo.png">Logo</a>
<a href="https://shaolin.example/">Partner</a>
<a href="mailto:rza@wutang.example">Mail</a>
"""
_INDEX_TEXT = 'Ghostface indexes are B+Trees. ' * 20


class _DocsEnricher(BaseEnricher):
    """Picks documentation pages by URL and fills each feature with its first option."""

    def __init__(self, contents: list[str], choices: dict[str, str], no_options: bool = False):
        self.contents = contents  # URL paths to put in the table of contents
        self.choices = choices    # feature label -> URL path of its page
        self.no_options = no_options
        self.calls = []
        self.schemas = []

    @staticmethod
    def _number(prompt: str, path: str) -> int:
        for line in prompt.splitlines():
            if line.endswith(f'| https://docs.wutang.example{path}'):
                return int(line.split('.', 1)[0])
        return 999  # not a link on the page

    def prompts(self, tool_name: str) -> list[str]:
        return [p for name, p in self.calls if name == tool_name]

    def call_llm(self, user_prompt, tool_schema, model_override=None, dry_run=False):
        self.calls.append((tool_schema['name'], user_prompt))
        self.schemas.append(tool_schema['input_schema'])
        if tool_schema['name'] == 'save_docs_contents':
            return {'pages': [{'link': self._number(user_prompt, p), 'title': f'Title of {p}'}
                              for p in self.contents]}
        if tool_schema['name'] == 'select_docs_page':
            label = user_prompt.split('## Feature: ')[1].split('\n')[0]
            path = self.choices.get(label)
            return {'page': self._number(user_prompt, path) if path else 0}
        result = {'citations': [{'url': 'https://invented.example/', 'fields': []}]}
        for key, schema in tool_schema['input_schema']['properties'].items():
            if key.startswith('feature_'):
                options = schema['properties']['options']
                slug = (options.get('items') or options)['enum'][0]
                result[key] = {'options': [] if self.no_options else [slug], 'description': 'It does.',
                               'citations': ['https://invented.example/feature']}
        return result


@override_settings(DBDB_BOT_ACCOUNT='admin')
class EnrichSystemDocsPagesTestCase(TestCase):
    """--per-feature gives each feature the page of the docs_url that covers it best."""

    fixtures = _FIXTURES

    def setUp(self):
        from dbdb.core.management.commands.enrich_system import _get_missing_features
        self.system = System.objects.get(slug='sqlite')
        self.current = SystemVersion.objects.get(system=self.system, is_current=True)
        self.docs = CitationUrl.objects.create(url=_DOCS)
        self.current.docs_url = self.docs
        self.current.save(update_fields=['docs_url'])
        self.features = [f for f in _get_missing_features(self.current) if f.options.exists()][:2]
        self.pages = {
            _DOCS: _DOCS_HTML,
            f'{_DOCS}/indexes': f'<nav>Menu entry</nav><main>{_INDEX_TEXT}</main>',
        }
        self.redirects = {}
        self.fetched = []
        self.cmd = EnrichSystemCommand(stdout=StringIO(), stderr=StringIO())

    def _fetch(self, url, **kwargs):
        self.fetched.append(url)
        url = self.redirects.get(url, url)
        html = self.pages.get(url)
        return {
            'url': url, 'status-code': 200 if html else 404, 'content-type': 'text/html',
            'content-length': None, 'title': 'Page title', 'etag': None, 'last-modified': None,
            'cache-control': None, 'raw': html or '', 'text': html or '',
            'status': CitationUrl.Status.VALID if html else CitationUrl.Status.DEAD,
        }

    def _run(self, contents=('/manual/indexes', '/manual/storage'), choices=None, features=1,
             rendered='', no_options=False, **overrides):
        self.features = self.features[:features]
        if choices is None:
            choices = {f.label: '/manual/indexes' for f in self.features}
        enricher = _DocsEnricher(contents, choices, no_options)
        opts = _options(**{'mode': 'enrich', 'per_feature': True,
                           'fields': ','.join(f.slug for f in self.features), **overrides})
        with patch.object(BaseEnricher, 'create', return_value=enricher), \
             patch('dbdb.core.utils.citations.fetch_url_metadata', side_effect=self._fetch), \
             patch('dbdb.core.utils.citations._get_html_page', return_value=rendered) as self.render, \
             patch('dbdb.core.management.commands.enrich_system.GitHubCollector') as github:
            github.return_value.get_readme.return_value = 'README of Raekwon'
            SystemVersion.objects.filter(pk=self.current.pk).update(
                sourcerepo_url=CitationUrl.objects.get_or_create(url='https://github.com/wutang/raekwon')[0])
            self.current.refresh_from_db()
            self.cmd._enrich_one(self.system, self.current, opts)
        return enricher

    def _saved(self, i=0):
        return self.system.pending_version().features.get(feature=self.features[i])

    def assertFallback(self, enricher):
        prompt, = enricher.prompts('save_enrichment')
        self.assertIn('README of Raekwon', prompt)
        self.assertNotIn('Ghostface', prompt)

    def test_page_given_to_llm_and_cited(self):
        enricher = self._run()
        prompt, = enricher.prompts('save_enrichment')
        self.assertIn(_INDEX_TEXT.strip(), prompt)
        self.assertNotIn('README', prompt)
        self.assertNotIn('Menu entry', prompt)
        self.assertEqual([c.url for c in self._saved().citations.all()], [f'{_DOCS}/indexes'])
        self.assertEqual(self._saved().description, 'It does.')
        self.assertFalse(CitationUrl.objects.filter(url='https://invented.example/').exists())

    def test_no_citations_requested_for_chosen_page(self):
        enricher = self._run()
        prompt, = enricher.prompts('save_enrichment')
        self.assertIn('Base your answer only on the page above', prompt)
        self.assertNotIn("'citations'", prompt)
        self.assertIn('## Formatting rules for text', prompt)
        properties = enricher.schemas[-1]['properties']
        self.assertNotIn('citations', properties)
        self.assertNotIn('citations', next(iter(properties.values()))['properties'])

    def test_feature_without_options_is_not_saved(self):
        for choices in (None, {}):  # from a documentation page, and from the fallback
            with self.subTest(choices=choices):
                self._run(choices=choices, no_options=True)
                pending = self.system.pending_version()
                self.assertFalse(pending.features.filter(feature=self.features[0]).exists())
                self.assertFalse(CitationUrl.objects.filter(url__startswith='https://invented.example/feature').exists())
                pending.delete()

    def test_uncovered_feature_has_no_selection(self):
        from dbdb.core.management.commands.enrich_system import _feature_selection
        answer = {'evidence': 'GZA uses B+Trees.', 'covered': True, 'options': ['btree'], 'description': 'It does.'}
        self.assertEqual(_feature_selection(answer), (['btree'], 'It does.', []))
        for change in ({'covered': False}, {'evidence': ' '}):
            self.assertEqual(_feature_selection({**answer, **change}), ([], '', []))

    def test_hint_when_documentation_is_not_used(self):
        self._run(per_feature=False)
        self.assertIn('add --per-feature', self.cmd.stdout.getvalue())

    def test_contents_stored_without_fetching(self):
        existing = CitationUrl.objects.create(url=f'{_DOCS}/storage/', last_title='Old title')
        dead = CitationUrl.objects.create(url=f'{_DOCS}/logging', status=CitationUrl.Status.DEAD)
        enricher = self._run(contents=['/manual/indexes', '/manual/storage', '/manual/logging', '/invented'],
                             choices={})
        links, = enricher.prompts('save_docs_contents')
        self.assertIn('. Index Structures | https://docs.wutang.example/manual/indexes\n', links)
        for absent in ('shaolin', 'mailto', 'logo.png', '#btree'):
            self.assertNotIn(absent, links)
        page = CitationUrl.objects.get(url=f'{_DOCS}/indexes')
        self.assertEqual((page.last_title, page.status), ('Title of /manual/indexes', CitationUrl.Status.UNKNOWN))
        existing.refresh_from_db()
        self.assertEqual(existing.last_title, 'Old title')
        self.assertFalse(CitationUrl.objects.filter(url__in=[f'{_DOCS}/storage', 'https://docs.wutang.example/pricing']).exists())
        select, = enricher.prompts('select_docs_page')
        self.assertIn(existing.url, select)
        self.assertNotIn(dead.url, select)
        self.assertEqual([u for u in self.fetched if u.startswith(_DOCS)], [_DOCS])

    @override_settings(DBDB_ENRICHMENT_DOCS_MAX_PAGES=1)
    def test_contents_are_capped(self):
        enricher = self._run(choices={})
        self.assertNotIn('/manual/storage', enricher.prompts('select_docs_page')[0])

    def test_page_shared_by_features_is_fetched_once(self):
        self._run(features=2)
        for i in range(2):
            self.assertEqual([c.url for c in self._saved(i).citations.all()], [f'{_DOCS}/indexes'])
        self.assertEqual(self.fetched.count(f'{_DOCS}/indexes'), 1)

    def test_docs_url_itself_can_be_cited(self):
        self.pages[_DOCS] = _DOCS_HTML + f'<a href="#top">Top</a><main>{_INDEX_TEXT}</main>'
        self._run(contents=['/manual'], choices={self.features[0].label: '/manual'})
        self.assertEqual(list(self._saved().citations.all()), [self.docs])

    def test_redirected_pages_are_merged(self):
        docs = CitationUrl.objects.create(url='https://docs.wutang.example/latest')
        page = CitationUrl.objects.create(url='https://docs.wutang.example/latest/indexes')
        self.redirects = {_DOCS: docs.url, f'{_DOCS}/indexes': page.url}
        self.pages = {docs.url: _DOCS_HTML, page.url: self.pages[f'{_DOCS}/indexes']}
        self._run()
        self.assertEqual(self.system.pending_version().docs_url, docs)
        self.assertEqual(list(self._saved().citations.all()), [page])

    def test_page_rendered_when_html_has_no_links(self):
        self.pages[_DOCS] = '<div id="app"></div>'
        enricher = self._run(rendered=_DOCS_HTML)
        self.assertEqual(len(enricher.prompts('select_docs_page')), 1)
        self.assertEqual(self.render.call_count, 1)

    def test_fallback_without_docs_url(self):
        SystemVersion.objects.filter(pk=self.current.pk).update(docs_url=None)
        enricher = self._run()
        self.assertFallback(enricher)
        self.assertEqual(len(enricher.calls), 1)

    def test_fallback_with_empty_contents(self):
        self.assertFallback(self._run(contents=[]))

    def test_fallback_when_no_page_selected(self):
        self.assertFallback(self._run(choices={}))

    def test_fallback_when_page_cannot_be_fetched(self):
        self.assertFallback(self._run(choices={f.label: '/manual/storage' for f in self.features}))

    def test_dry_run_creates_no_pages(self):
        enricher = self._run(dry_run=True)
        self.assertEqual([name for name, _ in enricher.calls], ['save_docs_contents', 'save_enrichment'])
        self.assertFalse(CitationUrl.objects.filter(url__startswith=f'{_DOCS}/').exists())

    def test_mapping_logged(self):
        with self.assertLogs('dbdb', 'DEBUG') as logs:
            self._run(features=2, choices={self.features[0].label: '/manual/indexes'})
        output = '\n'.join(logs.output)
        # Once when decided and once in the summary
        self.assertEqual(output.count(f'{self.features[0].slug} -> {_DOCS}/indexes (Page title)'), 2)
        self.assertEqual(output.count(f'{self.features[1].slug} -> fallback (no page selected)'), 2)
        self.assertIn('5 collected, 2 selected by the LLM, 2 kept, 0 dropped', output)


class SiteLinksTestCase(TestCase):
    """Only links to the documentation's own site are collected."""

    def _links(self, base, *hrefs):
        from dbdb.core.utils.citations import collect_page_links
        return [u for u, _ in collect_page_links(''.join(f'<a href="{h}">x</a>' for h in hrefs), base)]

    def test_code_host_limited_to_repository(self):
        self.assertEqual(
            self._links('https://github.com/wutang/gza', '/wutang/gza/wiki', '/wutang/odb', '/pricing'),
            ['https://github.com/wutang/gza/wiki'])

    def test_shared_hosting_domains_are_separate_sites(self):
        self.assertEqual(
            self._links('https://gza.readthedocs.io/en/', 'storage.html', 'https://rza.readthedocs.io/'),
            ['https://gza.readthedocs.io/en/storage.html'])


class DebugLevelTestCase(TestCase):
    """--debug leaves out prompts and page contents; --debug --debug shows them."""

    def _output(self, *flags):
        import logging
        from types import SimpleNamespace
        from dbdb.core.management.base import DbdbBaseCommand
        from dbdb.core.utils import spam

        class Command(DbdbBaseCommand):
            def handle(self, *args, **options):
                spam._run_prompt('system', '<html>Inspectah Deck</html>', 'model', 0.0)

        logger = logging.getLogger('dbdb')
        self.addCleanup(logger.setLevel, logger.level)
        stream = StringIO()
        handler = logging.StreamHandler(stream)
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        answer = SimpleNamespace(message=SimpleNamespace(content='false'))
        with patch('dbdb.core.utils.spam.chat', return_value=answer):
            call_command(Command(), *flags)
        return stream.getvalue()

    def test_debug_hides_page_contents(self):
        output = self._output('--debug')
        self.assertIn("answer='false'", output)
        self.assertNotIn('Inspectah Deck', output)

    def test_repeated_debug_shows_page_contents(self):
        self.assertIn('Inspectah Deck', self._output('--debug', '--debug'))
