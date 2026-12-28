from django import template
from django.template.loader import render_to_string
from django.utils.safestring import mark_safe

from dbdb.core.models import CitationUrl
from dbdb.core.utils import urls as url_utils

register = template.Library()

@register.inclusion_tag("components/_citation_footnote.html")
def citation_footnote(number: int):
    """
    Renders a citation footnote <a> tag given a citation number
    """
    return {"number": number}

@register.inclusion_tag("components/_citation_link.html")
def citation_link(citation: CitationUrl, archive: bool = True):
    """
    Renders the full entry for a CitationUrl: title (or URL), domain, a DEAD/SPAM
    status box, and Modified/Accessed dates. The status box links to archive.org
    ("Check Archive") unless archive=False.

    Used in the "Citations" list at the bottom of entry pages
    (components/_citations_list.html, included by system_view.html and
    organization_view.html). For URLs in a factbox use citation_factbox_link.
    """
    return {"c": citation, "Status": CitationUrl.Status, "archive": archive}


@register.inclusion_tag("components/_citation_factbox_link.html")
def citation_factbox_link(citation: CitationUrl, kind: str = url_utils.WEBSITE,
                          label: str = '', icon: str = '', target: str = ''):
    """
    Renders a CitationUrl as a compact link with a leading icon. `kind` (website,
    source, docs, blog, twitter, linkedin, crunchbase, wikipedia) picks the
    shortened label and icon via dbdb.core.utils.urls.factbox_url; `label` and
    `icon` override them. The full URL is in the link's title. A SPAM URL is
    crossed out instead of linked; a DEAD/SPAM URL is followed by its status box
    (no archive link). Put the citation footnote after this tag so it follows
    the status box.

    Used for the URL facts (Website, Source Code, Docs, Blog, Twitter, LinkedIn,
    Crunchbase, Wikipedia) in the sidebar factbox of system_view.html and
    organization_view.html. For the Citations list use citation_link.
    """
    short_label, short_icon = url_utils.factbox_url(citation.url, kind)
    return {"c": citation, "Status": CitationUrl.Status, "label": label or short_label,
            "icon": icon or short_icon, "target": target or f"_cite{citation.id}"}


@register.simple_tag
def markdownify_with_cites(text: str, citations: list[int]) -> str:
    """
    Render *text* through markdownify and inject citation footnotes before
    the closing </p> of the last paragraph so they sit inline with the prose.
    """
    from markdownify.templatetags.markdownify import markdownify as md_filter
    html = md_filter(text)
    if not citations:
        return html
    links = ''.join(render_to_string("components/_citation_footnote.html", {"number": n}) for n in citations)
    cites_html = f'<span class="cites">{links}</span>'
    last_p = html.rfind('</p>')
    if last_p != -1:
        html = html[:last_p] + cites_html + html[last_p:]
    else:
        html = html + cites_html
    return mark_safe(html)
