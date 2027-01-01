"""
BaseEnricher ABC — prompt builders, citation validator, and provider factory.
"""
import logging
from abc import ABC, abstractmethod

from django.conf import settings

from dbdb.core.models import Attribute, CitationUrl, Feature, System, SystemVersion
from dbdb.core.utils.citations import normalize_url, process_citation_url

from .schema import feature_key

LOG = logging.getLogger(__name__)

# Fields we never ask the LLM to fill — either too risky to auto-populate
# or expected to be set by other means (e.g. crawling, manual entry).
_PROMPT_EXCLUDED_FIELDS = frozenset({
    'system_url', 'wikipedia_url', 'sourcerepo_url', 'hosted_services',
})


# Text fields whose existing content is revised (not rewritten) when requested again
_REVISABLE_FIELDS = ('description', 'history')

# Rules for the description and history text, which must stay accurate as time passes
_TEXT_FIELD_RULES = (
    "## Rules for description and history\n"
    "- Keep only durable facts: when and where the system was created and by whom, "
    "its first public release, license changes, moves to a foundation (e.g. joining "
    "the Apache Software Foundation) or to another company, acquisitions, forks, and "
    "major architectural changes.\n"
    "- Do not list individual releases or their dates. Mention a release only if it was "
    "a major milestone (e.g. the release that first added clustering), and never say "
    "which release is the latest or most recent.\n"
    "- Do not say that the system is under active development, actively maintained, "
    "or popular, or anything else that is only true at the time of writing.\n"
)

# Formatting of all text that the site renders as Markdown
_FORMATTING_RULES = (
    "## Formatting rules for text\n"
    "These rules apply to every description and to the history:\n"
    "- Explain in prose. Do not include source code examples or snippets in any language "
    "(e.g. Python code, complete SQL statements, shell commands, or configuration files), "
    "and do not use Markdown code blocks.\n"
    "- Wrap each SQL keyword, command, or clause that you mention in Markdown backticks "
    "(e.g. `SELECT`, `CREATE INDEX`, `FOREIGN KEY`). Do not wrap ordinary words or the name SQL itself.\n"
)

# How to revise existing text instead of writing it from scratch
_REVISION_RULES = (
    "## How to revise existing text\n"
    "Improve the existing text given above instead of writing new text from scratch:\n"
    "- Keep every accurate fact, including dates, names, and organizations, and keep "
    "its order and wording where they are already clear.\n"
    "- Correct statements that are wrong, and remove those that break the rules above "
    "(e.g. \"The latest version is 2.3.0, released in December 2018\").\n"
    "- Fix grammar and awkward phrasing.\n"
    "- Add significant milestones that are missing, with citations.\n"
    "- Return the complete revised text, not only the changes.\n"
)


# How to fill each feature of the save_enrichment tool
_FEATURE_RULES = (
    "## How to fill each feature\n"
    "For each feature, set 'options' to the option slugs that apply to this system, "
    "and 'description' to one to three sentences explaining how this system implements them.\n"
    "First copy the sentence that states it into 'evidence', and set 'covered' to whether it does.\n"
    "Leave out the feature's key entirely when the system does not have the feature, when the "
    "sources do not cover it, or when you are not confident. Never write that something is not "
    "documented or not mentioned. Missing documentation is not evidence: select an option such "
    "as 'not-supported' only if a source explicitly states that the system does not support it.\n"
)

_FEATURE_CITATION_RULES = (
    "Set 'citations' to the URLs of the specific pages that document the selected options, "
    "not the system's homepage or the front page of its documentation.\n"
)


class BaseEnricher(ABC):
    _name: str = ''
    _organization: str = ''
    _last_model: str = ''

    def set_context(self, name: str = '', organization: str = '') -> None:
        self._name = name
        self._organization = organization

    def get_last_model(self) -> str:
        return self._last_model

    @abstractmethod
    def call_llm(
        self,
        user_prompt: str,
        tool_schema: dict,
        model_override: str | None = None,
        dry_run: bool = False,
    ) -> dict:
        """Invoke the provider LLM; return the parsed result dict.

        If *dry_run* is True, print the prompt that would be sent and return {}
        without making any API call.
        """

    # ------------------------------------------------------------------
    # Prompt builders
    # ------------------------------------------------------------------

    def build_system_prompt(
        self,
        system: System,
        current_version: SystemVersion,
        fields: list[str],
        features: list[Feature],
        attributes: list[Attribute],
        crawled_pages: dict[str, str],
        revise_fields: list[str] = (),
    ) -> str:
        """
        The user prompt for save_enrichment. *fields* are the fields to fill; those
        also in *revise_fields* (description or history with existing text) are
        given with their current text and citations, to be improved rather than
        rewritten from scratch.
        """
        LOG.debug(f"fields={fields}, features={features}, attributes={attributes}, revise_fields={revise_fields}")

        # Strip fields we never populate via LLM.
        active_fields = [f for f in fields if f not in _PROMPT_EXCLUDED_FIELDS]
        revise = [f for f in active_fields if f in revise_fields and f in _REVISABLE_FIELDS]
        fill = [f for f in active_fields if f not in revise]

        parts = [f"# System: {system.name}\n"]

        if current_version.description and 'description' not in revise:
            parts.append(f"## Existing Description\n{current_version.description[:500]}\n")
        if current_version.start_year:
            parts.append(f"Existing Start Year: {current_version.start_year}\n")

        for field in revise:
            title = field.replace('_', ' ').title()
            parts.append(f"## Existing {title} (to revise)\n{getattr(current_version, field)}\n")
            cited = [c.url for c in getattr(current_version, f'{field}_citations').all()]
            if cited:
                parts.append(f"### Existing {title} Citations\n" + ''.join(f"- {u}\n" for u in cited))

        if crawled_pages:
            parts.append("## Crawled Pages\n")
            for url, text in crawled_pages.items():
                parts.append(f"### {url}\n{text[:settings.DBDB_ENRICHMENT_CRAWLED_CHARS]}\n")

        if fill:
            parts.append(f"## Missing Fields to Fill\n{', '.join(fill)}\n")
        if revise:
            parts.append(f"## Fields to Revise\n{', '.join(revise)}\n")
        if any(f in _REVISABLE_FIELDS for f in active_fields):
            parts.append(_TEXT_FIELD_RULES)
        if features or any(f in _REVISABLE_FIELDS for f in active_fields):
            parts.append(_FORMATTING_RULES)
        if revise:
            parts.append(_REVISION_RULES)

        if features:
            parts.append("## Feature Taxonomy (slug → label → options)\n")
            for feature in features:
                opts = [f"{o.slug}={o.value!r}" for o in feature.options.all()]
                parts.append(f"- {feature.slug} ({feature.label}): {', '.join(opts)}\n")

        if attributes:
            parts.append("## Attribute Taxonomy (slug → name → options)\n")
            for attr in attributes:
                opts = [f"{o.slug}={o.name!r}" for o in attr.options.all()]
                parts.append(f"- {attr.sv_field} ({attr.name}): {', '.join(opts)}\n")

        if features:
            parts.append(_FEATURE_RULES + _FEATURE_CITATION_RULES)

        parts.append(
            "\nUse the save_enrichment tool to return your answer. "
            "Only fill the fields and features listed above. "
            "Provide citations for every claim you make. "
            "Use only neutral, factual language — no marketing copy or subjective assessments."
        )
        return "".join(parts)

    def build_feature_prompt(
        self,
        system: System,
        feature: Feature,
        crawled_pages: dict[str, str],
        docs_page: bool = False,
    ) -> str:
        """With *docs_page*, *crawled_pages* is the one documentation page chosen for the
        feature: more of its text is given, the answer must be based on it, and no
        citations are asked for because the page itself is the citation."""
        max_chars = settings.DBDB_ENRICHMENT_DOCS_CHARS if docs_page else settings.DBDB_ENRICHMENT_CRAWLED_CHARS
        opts = [f"{o.slug}={o.value!r}" for o in feature.options.all()]
        parts = [
            f"# System: {system.name}\n",
            f"## Feature: {feature.label} (slug: {feature.slug})\n",
            f"Options: {', '.join(opts)}\n",
        ]
        if crawled_pages:
            parts.append("## Crawled Pages\n")
            for url, text in crawled_pages.items():
                parts.append(f"### {url}\n{text[:max_chars]}\n")
        parts.append(_FEATURE_RULES)
        parts.append("Base your answer only on the page above.\n" if docs_page else _FEATURE_CITATION_RULES)
        parts.append(_FORMATTING_RULES)
        parts.append(
            f"\nUse the save_enrichment tool. Only fill the {feature_key(feature)!r} key, "
            "and use only neutral, factual language."
        )
        return "".join(parts)

    def build_docs_contents_prompt(self, system: System, docs_url: str, links: list[tuple[str, str]]) -> str:
        """Ask which of *links*, the (url, text) links on the page at *docs_url*, are documentation pages."""
        lines = ''.join(f"{i}. {text or '(no text)'} | {url}\n" for i, (url, text) in enumerate(links, 1))
        return (
            f"# System: {system.name}\n\n"
            f"## Links on {docs_url}\n{lines}\n"
            "Use the save_docs_contents tool to return the links that are pages of this system's "
            "technical documentation, each with a short descriptive title. Leave out marketing, blog, "
            "download, community, legal, and login pages, translations, and documentation of older versions. "
            f"Return at most {settings.DBDB_ENRICHMENT_DOCS_MAX_PAGES} pages, preferring those about the "
            "system's architecture, storage, indexes, query processing, transactions, and reliability."
        )

    def build_docs_selection_prompt(self, system: System, feature: Feature, pages: list[tuple[str, str]]) -> str:
        """Ask which of *pages*, the (url, title) documentation pages, best covers *feature*."""
        opts = ', '.join(o.value for o in feature.options.all())
        lines = ''.join(f"{i}. {title} | {url}\n" for i, (url, title) in enumerate(pages, 1))
        return (
            f"# System: {system.name}\n\n"
            f"## Feature: {feature.label}\n"
            + (f"{feature.description}\n" if feature.description else '')
            + f"Options: {opts}\n\n"
            f"## Documentation Pages\n{lines}\n"
            "Use the select_docs_page tool to return the number of the one page most likely to explain "
            "which of these options the system uses and how. Prefer reference and architecture pages. "
            "Return 0 rather than a general page (e.g. an overview or a getting started guide) that is "
            "unlikely to cover it."
        )

    def build_org_prompt(
        self,
        org,
        missing_fields: list[str],
        crawled_pages: dict[str, str],
    ) -> str:
        parts = [f"# Organization: {org.name}\n"]
        if crawled_pages:
            parts.append("## Crawled Pages\n")
            for url, text in crawled_pages.items():
                parts.append(f"### {url}\n{text[:settings.DBDB_ENRICHMENT_CRAWLED_CHARS]}\n")
        parts.append(f"## Missing Fields to Fill\n{', '.join(missing_fields)}\n")
        parts.append(
            "\nUse the save_org_enrichment tool to return your answer. "
            "Only fill the missing fields listed above. "
            # "Provide citations for every claim you make. "
            "Use only neutral, factual language — no marketing copy or subjective assessments."
        )
        return "".join(parts)

    def build_homepage_url_prompt(
        self,
        entity_name: str,
        homepage_content: str,
        missing_fields: list[str],
    ) -> list[str]:
        """
        Build one prompt per DBDB_ENRICHMENT_HOMEPAGE_CHARS-sized chunk of the
        homepage HTML, returned in reverse order so the page footer (where social
        and directory links usually live) is the first item in the list.

        Callers iterate the list, merge results, and stop as soon as all needed
        fields are found — so pages with footer links only cost one LLM call.
        `missing_fields` are the human-readable field names shown to the model.
        """
        chunk_size = settings.DBDB_ENRICHMENT_HOMEPAGE_CHARS
        # Split from the end so every chunk is full-sized except the last one
        # in the list (the top of the page), which holds the remainder.
        chunks = []
        end = len(homepage_content)
        while end > 0:
            start = max(0, end - chunk_size)
            chunks.append(homepage_content[start:end])
            end = start
        total = len(chunks)
        # chunks is already footer-first; no reverse needed

        field_desc = ', '.join(missing_fields)
        return [
            f"# Entity: {entity_name}\n\n"
            f"## Homepage HTML (part {idx + 1} of {total}, reading from bottom of page)\n"
            f"{chunk}\n\n"
            f"Scan the HTML above and use the save_url_extraction tool to return "
            f"the following fields if they appear as explicit links in this section: {field_desc}. "
            f"Only return URLs you find literally in the HTML — do not guess or invent them."
            for idx, chunk in enumerate(chunks)
        ]

    def build_doc_prompt(
        self,
        entity,
        crawled_pages: dict[str, str],
    ) -> str:
        parts = [f"# Entity: {entity}\n"]
        if crawled_pages:
            parts.append("## Crawled Pages\n")
            for url, text in crawled_pages.items():
                parts.append(f"### {url}\n{text[:settings.DBDB_ENRICHMENT_CRAWLED_CHARS]}\n")
        parts.append(
            "\nUse the save_doc_enrichment tool to return a clear description "
            "with concrete examples and citations. "
            "Use only neutral, factual language — no marketing copy or subjective assessments."
        )
        return "".join(parts)

    # ------------------------------------------------------------------
    # Citation validation
    # ------------------------------------------------------------------

    def validate_citations(
        self,
        raw_citations: list[dict],
        system: System,
        skip_spamcheck: bool = False,
    ) -> dict[str, tuple[CitationUrl, list[str]]]:
        valid: dict[str, tuple[CitationUrl, list[str]]] = {}

        for entry in raw_citations:
            raw_url = entry.get("url", "").strip()
            fields = entry.get("fields", [])
            if not raw_url:
                continue

            try:
                norm_url = normalize_url(raw_url)
            except Exception:
                norm_url = raw_url

            citation_obj, _ = CitationUrl.objects.get_or_create(url=norm_url)

            if citation_obj.status == CitationUrl.Status.UNKNOWN or citation_obj.last_checked is None:
                try:
                    citation_obj, result = process_citation_url(citation_obj, system=system, skip_spamcheck=skip_spamcheck)
                    if result is None:
                        norm_url = citation_obj.url
                    elif result["status"] != CitationUrl.Status.VALID:
                        LOG.warning(f"{citation_obj} status is {citation_obj.status}. Skipping...")
                    else:
                        citation_obj.status = result["status"]
                        citation_obj.last_title = result.get("title")
                        citation_obj.save(update_fields=[
                            "status", "last_title", "last_statuscode",
                            "last_contenttype", "last_contentsize",
                            "last_etag", "last_modified", "last_cachecontrol",
                        ])
                except Exception as e:
                    LOG.warning(f"Failed to fetch citation {norm_url}: {e}")
                    continue

            if citation_obj.status == CitationUrl.Status.VALID:
                # Several features may cite the same page
                known = valid.setdefault(norm_url, (citation_obj, []))[1]
                known.extend(f for f in fields if f not in known)
            else:
                LOG.debug(f"Dropping citation {norm_url}: status={citation_obj.status}")

        return valid

    # ------------------------------------------------------------------
    # Factory
    # ------------------------------------------------------------------

    # Settings key required for each enricher name (None = no key needed).
    # Keyed by the lowercase class-name stem, e.g. 'claude' for ClaudeEnricher.
    _REQUIRED_SETTING: dict[str, str | None] = {
        'claude':     'ANTHROPIC_API_KEY',
        'chatgpt':    'OPENAI_API_KEY',
        'perplexity': 'PERPLEXITY_API_KEY',
        'ollama':     None,
    }

    @classmethod
    def _get_registry(cls) -> dict[str, type["BaseEnricher"]]:
        """Return {name: subclass} by importing every non-base module in this package."""
        import importlib
        import pkgutil
        from pathlib import Path

        pkg_dir = Path(__file__).parent
        for _, mod_name, _ in pkgutil.iter_modules([str(pkg_dir)]):
            if mod_name not in ('base', 'schema'):
                importlib.import_module(f'.{mod_name}', package=__package__)

        return {
            sub.__name__.removesuffix('Enricher').lower(): sub
            for sub in cls.__subclasses__()
        }

    @classmethod
    def create(cls, enricher_type: str) -> "BaseEnricher":
        """Instantiate the named enricher, raising ValueError if its required settings key is absent."""
        from django.conf import settings

        registry = cls._get_registry()
        if enricher_type not in registry:
            raise ValueError(
                f"Unknown enricher {enricher_type!r}. "
                f"Choose one of: {', '.join(sorted(registry))}"
            )

        required_key = cls._REQUIRED_SETTING.get(enricher_type)
        if required_key and not getattr(settings, required_key, ''):
            raise ValueError(
                f"enricher {enricher_type!r} requires {required_key} to be set in settings"
            )

        obj = registry[enricher_type]()
        LOG.info(f"Enricher: {obj.__class__!r} [type={enricher_type!r}]")
        return obj
