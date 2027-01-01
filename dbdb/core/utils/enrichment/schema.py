"""
Tool schemas for each enrichable entity type, plus the shared system prompt.
Each schema is passed directly to the LLM backend as the structured output spec.
"""

_SYSTEM_PROMPT_COMMON = (
    "You are an expert database researcher. "
    "Only include information you are confident about. "
    "For every claim, provide a citation URL in the citations list. "
    "Use only neutral, factual language. "
    "Do not include marketing copy, superlatives, or subjective assessments — "
    "for example, do not describe a system as high-performance, industry-leading, "
    "or as handling large volumes of data, and do not describe an organization as "
    "a leading vendor, innovative, or as thriving or struggling."
)

_SYSTEM_PROMPTS: dict[str, str] = {
    "save_enrichment": (
        _SYSTEM_PROMPT_COMMON
        + " Your task is to fill in missing information about {db_desc}, "
        "or to improve existing information when asked to, "
        "based on the page content provided and your training knowledge. "
        "All feature option slugs and attribute option slugs MUST exactly match the "
        "taxonomy provided - do not invent new slugs."
    ),
    "save_org_enrichment": (
        _SYSTEM_PROMPT_COMMON
        + " Your task is to fill in missing information about an organization / company / person / vendor involved in database development "
        "based on the page content provided and your training knowledge."
    ),
    "save_doc_enrichment": (
        _SYSTEM_PROMPT_COMMON
        + " Your task is to write documentation for a database feature or attribute "
        "based on the page content provided and your training knowledge."
    ),
    "save_docs_contents": (
        "You are an expert database researcher. Your task is to extract the table of contents "
        "of the documentation of {db_desc} from the links found on its documentation page. "
        "Only use the numbered links provided."
    ),
    "select_docs_page": (
        "You are an expert database researcher. Your task is to choose the documentation page "
        "of {db_desc} that is most likely to explain a given feature. "
        "Only choose from the numbered pages provided."
    ),
}


def get_system_prompt(tool_name: str, name: str = '', organization: str = '') -> str:
    template = _SYSTEM_PROMPTS.get(tool_name, _SYSTEM_PROMPTS["save_enrichment"])
    if name:
        db_desc = f"the {name} database management system"
        if organization:
            db_desc += f" from {organization}"
    else:
        db_desc = "a database management system"
    return template.replace('{db_desc}', db_desc)

# ---------------------------------------------------------------------------
# System enrichment schema
# ---------------------------------------------------------------------------

_SYSTEM_FIELD_SCHEMAS: dict[str, dict] = {
    "description": {
        "type": "string",
        "description": (
            "Prose summary of what the system is and the workloads it targets. "
            "Do not mention version numbers, the latest release, or whether the "
            "system is under active development."
        ),
    },
    "history": {
        "type": "string",
        "description": (
            "Narrative of the system's origins, milestones, and lineage: when and where it "
            "was created and by whom, its first public release, license changes, moves to "
            "a foundation or another organization, acquisitions, forks, and major "
            "architectural changes. Do not list individual releases or their dates unless "
            "the release was a major milestone, never state which release is the latest, "
            "and do not say that the system is under active development."
        ),
    },
    "start_year": {
        "type": "integer",
        "description": "Year the project was first released or publicly announced.",
    },
    "end_year": {
        "type": ["integer", "null"],
        "description": "Year active development ceased, or null if still active.",
    },
    "system_url": {
        "type": "string",
        "description": "Official homepage URL.",
    },
    "docs_url": {
        "type": "string",
        "description": "Official technical documentation URL.",
    },
    "blog_url": {
        "type": "string",
        "description": "Engineering blog URL for the database system.",
    },
    "sourcerepo_url": {
        "type": "string",
        "description": "Source code repository URL (e.g. GitHub).",
    },
    "wikipedia_url": {
        "type": "string",
        "description": "Wikipedia article URL.",
    },
    "twitter_url": {
        "type": "string",
        "description": "Full Twitter or X.com profile URL (e.g. https://twitter.com/handle).",
    },
}

_SYSTEM_CITATIONS_SCHEMA = {
    "type": "array",
    "description": "URLs that support the provided information.",
    "items": {
        "type": "object",
        "required": ["url", "fields"],
        "properties": {
            "url": {"type": "string"},
            "fields": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Field names this URL supports (e.g. ['description', 'start_year']).",
            },
        },
    },
}


def feature_key(feature) -> str:
    """The save_enrichment property name of a Feature."""
    return f"feature_{feature.get_sanitized_label()}"


def _feature_schema(feature, citations: bool = True) -> dict:
    """Property for one Feature: the selected options, how the system implements them, and
    (with *citations*) sources."""
    slugs = [opt.slug for opt in feature.options.all()]
    if feature.multivalued:
        options = {"type": "array", "items": {"type": "string", "enum": slugs}}
    else:
        options = {"type": "string", "enum": slugs}
    options["description"] = feature.description or feature.label
    schema = {
        "type": "object",
        "required": ["evidence", "covered", "options"],
        "description": f"The system's {feature.label}. Omit it if the sources do not cover it.",
        "properties": {
            # First, so that the LLM looks for support before it selects options
            "evidence": {
                "type": "string",
                "description": (
                    "The sentence of the sources, copied word for word, that states which options "
                    "this system itself uses. Empty if there is none."
                ),
            },
            "covered": {
                "type": "boolean",
                "description": (
                    "True only if the evidence directly states the selected options. False if they "
                    "would be a guess, or if the evidence is about another system or feature."
                ),
            },
            "options": options,
            "description": {
                "type": "string",
                "description": (
                    "One to three sentences explaining how the system implements the selected "
                    "options, naming the system and specific mechanisms (e.g. \"MySQL's InnoDB "
                    "uses B+Tree indexes; it also supports R-Tree spatial indexes.\"). "
                    "Do not repeat the option names alone or define the feature in general."
                ),
            },
            "citations": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "URLs of pages that document the selected options for this system, preferably "
                    "specific pages of the official documentation, not its homepage."
                ),
            },
        },
    }
    if not citations:
        del schema["properties"]["citations"]
    return schema


def build_system_enrichment_tool(
    missing_fields: list[str],
    missing_features: list,
    attributes: list,
    citations: bool = True,
) -> dict:
    """Return a save_enrichment tool schema scoped to missing fields and features.

    missing_features: list[Feature] with options prefetched
    attributes:       list[Attribute] with options prefetched
    citations:        whether to ask for the URLs that support the answer
    """
    properties: dict = {}

    # Static scalar / URL fields
    for field in missing_fields:
        if field in _SYSTEM_FIELD_SCHEMAS:
            properties[field] = _SYSTEM_FIELD_SCHEMAS[field]

    # M2M attribute fields — descriptions and option enums from the DB
    attr_by_sv_field = {attr.sv_field: attr for attr in attributes}
    for field in missing_fields:
        attr = attr_by_sv_field.get(field)
        if attr is None:
            continue
        slugs = [opt.slug for opt in attr.options.all()]
        properties[field] = {
            "type": "array",
            "items": {"type": "string", "enum": slugs},
            "description": attr.description or f"Select {attr.name} options.",
        }

    # Individual feature properties — flat keys, descriptions and option enums from the DB
    for feature in missing_features:
        properties[feature_key(feature)] = _feature_schema(feature, citations)

    if citations:
        properties["citations"] = _SYSTEM_CITATIONS_SCHEMA

    return {
        "name": "save_enrichment",
        "description": (
            "Save extracted information about a database system. "
            "Only include fields you are confident about. "
            "All option slugs must match exactly the provided taxonomy."
        ),
        "input_schema": {"type": "object", "properties": properties},
    }

# ---------------------------------------------------------------------------
# Organization enrichment schema
# ---------------------------------------------------------------------------

# Per-field property definitions for the org enrichment tool.
# build_org_enrichment_tool() selects only the fields that are missing.
_ORG_FIELD_SCHEMAS: dict[str, dict] = {
    "description": {
        "type": "string",
        "description": "One sentence description of the organization. It should be about a company or individual. It should not be about the database system that the company/individual is building. It should only be about the organization.",
    },
    "url": {
        "type": "string",
        "description": "Organization's official website URL.",
    },
    "linkedin_url": {
        "type": "string",
        "description": "Organization's LinkedIn page URL.",
    },
    "crunchbase_url": {
        "type": "string",
        "description": "Organization's Crunchbase page URL.",
    },
    "wikipedia_url": {
        "type": "string",
        "description": "Organization's Wikipedia page URL.",
    },
    "org_type": {
        "type": "string",
        "description": "Type of organization. If the organization's name sounds like a person (e.g., it has a first name + last name), then choose 'Individual'.",
    },
    "stock_symbol": {
        "type": "string",
        "description": "Stock ticker symbol (e.g. ORCL, MSFT). Only set if this organization is a company and it is publicly traded.",
    },
    "stock_exchange": {
        "type": "string",
        "description": "Stock exchange where the organization is listed. Only set if publicly traded.",
    },
    "countries": {
        "type": "array",
        "items": {"type": "string"},
        "description": "ISO 3166-1 alpha-2 country codes for countries where this organization originally was started/founded (e.g. [\"US\", \"DE\"]).",
    },
    "former_names": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Previous names this organization was known by.",
    },
}

_ORG_CITATIONS_SCHEMA = {
    "type": "array",
    "description": "URLs that support the provided information.",
    "items": {
        "type": "object",
        "required": ["url", "fields"],
        "properties": {
            "url": {"type": "string"},
            "fields": {
                "type": "array",
                "items": {"type": "string"},
            },
        },
    },
}


def build_org_enrichment_tool(missing_fields: list[str]) -> dict:
    """Return a save_org_enrichment tool schema limited to *missing_fields*."""
    from dbdb.core.models import AttributeOption, OrgType

    _enums = {
        "org_type":       [label for _, label in OrgType.choices],
        "stock_exchange": list(AttributeOption.objects.filter(attribute__slug='stock-exchange').values_list('name', flat=True)),
    }

    properties = {}
    for field in missing_fields:
        if field not in _ORG_FIELD_SCHEMAS:
            continue
        schema = dict(_ORG_FIELD_SCHEMAS[field])
        if field in _enums:
            schema["enum"] = _enums[field]
        properties[field] = schema

    properties["citations"] = _ORG_CITATIONS_SCHEMA
    return {
        "name": "save_org_enrichment",
        "description": (
            "Save extracted information about a database organization or vendor. "
            "Only include fields you are confident about."
        ),
        "input_schema": {
            "type": "object",
            "properties": properties,
        },
    }

# ---------------------------------------------------------------------------
# Homepage URL extraction schema
# ---------------------------------------------------------------------------

# Per-field LLM property definitions for System homepage URL extraction.
# Per-field LLM property definitions for System homepage URL extraction.
_SYSTEM_URL_EXTRACTION_FIELDS: dict[str, dict] = {
    "docs_url": {
        "type": "string",
        "description": "URL of the official documentation site, if linked from this page.",
    },
    "blog_url": {
        "type": "string",
        "description": "URL of the engineering blog for the database system, if linked from this page.",
    },
    "twitter_url": {
        "type": "string",
        "description": (
            "Full Twitter or X.com profile URL found on the page "
            "(e.g. https://twitter.com/handle). Return the full URL, not just the handle."
        ),
    },
}

# Per-field LLM property definitions for Organization homepage URL extraction.
_ORG_URL_EXTRACTION_FIELDS: dict[str, dict] = {
    "linkedin_url": {
        "type": "string",
        "description": (
            "LinkedIn company, school, or personal page URL "
            "(e.g. https://www.linkedin.com/company/handle)."
        ),
    },
    "crunchbase_url": {
        "type": "string",
        "description": (
            "Crunchbase organization page URL "
            "(e.g. https://www.crunchbase.com/organization/handle)."
        ),
    },
}


def build_url_extraction_tool(
    entity: "System | Organization",
    missing_fields: list[str],
) -> dict:
    """
    Build the LLM tool schema for homepage URL extraction.

    Dispatches on the concrete model type so callers pass the entity instance
    directly rather than a magic string, giving Python's type checker something
    to verify.  An unsupported type raises TypeError immediately rather than
    silently returning an empty tool.
    """
    from dbdb.core.models import System, Organization
    if isinstance(entity, System):
        props = {
            f: _SYSTEM_URL_EXTRACTION_FIELDS[f]
            for f in missing_fields if f in _SYSTEM_URL_EXTRACTION_FIELDS
        }
    elif isinstance(entity, Organization):
        props = {
            f: _ORG_URL_EXTRACTION_FIELDS[f]
            for f in missing_fields if f in _ORG_URL_EXTRACTION_FIELDS
        }
    else:
        raise TypeError(
            f"build_url_extraction_tool: unsupported entity type {type(entity)!r}"
        )
    return {
        "name": "save_url_extraction",
        "description": "Save URLs found on the entity's homepage.",
        "input_schema": {"type": "object", "properties": props},
    }


# ---------------------------------------------------------------------------
# Documentation page selection schemas (enrich_system --per-feature)
# ---------------------------------------------------------------------------

# Links and pages are identified by number so that the LLM cannot invent URLs
# and its answer stays short.
DOCS_CONTENTS_TOOL = {
    "name": "save_docs_contents",
    "description": "Save the table of contents of a database system's documentation.",
    "input_schema": {
        "type": "object",
        "required": ["pages"],
        "properties": {
            "pages": {
                "type": "array",
                "description": "The links that are documentation pages, most useful first.",
                "items": {
                    "type": "object",
                    "required": ["link", "title"],
                    "properties": {
                        "link": {"type": "integer", "description": "Number of the link."},
                        "title": {"type": "string", "description": "Title of the page."},
                    },
                },
            },
        },
    },
}

DOCS_PAGE_SELECTION_TOOL = {
    "name": "select_docs_page",
    "description": "Select the documentation page that best covers a feature.",
    "input_schema": {
        "type": "object",
        "required": ["page"],
        "properties": {
            "page": {
                "type": "integer",
                "description": "Number of the best page, or 0 if none is likely to cover the feature.",
            },
        },
    },
}

# ---------------------------------------------------------------------------
# Documentation enrichment schema (Feature / Attribute descriptions)
# ---------------------------------------------------------------------------

DOC_ENRICHMENT_TOOL = {
    "name": "save_doc_enrichment",
    "description": (
        "Save extracted documentation for a database feature or attribute. "
        "Only include information you are confident about."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "description": {
                "type": "string",
                "description": "Clear explanation of the feature or attribute for a technical audience.",
            },
            "citations": {
                "type": "array",
                "description": "URLs that support the description.",
                "items": {
                    "type": "object",
                    "required": ["url", "fields"],
                    "properties": {
                        "url": {"type": "string"},
                        "fields": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                    },
                },
            },
        },
    },
}
