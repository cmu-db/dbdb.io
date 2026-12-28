"""
Short labels and icons for URLs shown in the system/organization factbox
(see the citation_factbox_link template tag).
"""
import re
from urllib.parse import unquote, urlsplit

WEBSITE = 'website'
SOURCE = 'source'
DOCS = 'docs'
BLOG = 'blog'
TWITTER = 'twitter'
LINKEDIN = 'linkedin'
CRUNCHBASE = 'crunchbase'
WIKIPEDIA = 'wikipedia'

ICONS = {
    WEBSITE: 'fa-solid fa-globe',
    SOURCE: 'fa-solid fa-code',
    DOCS: 'fa-solid fa-book',
    BLOG: 'fa-solid fa-blog',
    TWITTER: 'fa-brands fa-twitter',
    LINKEDIN: 'fa-brands fa-linkedin',
    CRUNCHBASE: 'fa-solid fa-sack-dollar',
    WIKIPEDIA: 'fa-brands fa-wikipedia-w',
}

# Source code hosts with a brand icon; the label drops the host since the icon shows it
SOURCE_HOSTS = {
    'github.com': 'fa-brands fa-github',
    'gitlab.com': 'fa-brands fa-gitlab',
    'bitbucket.org': 'fa-brands fa-bitbucket',
}

_SCHEME_RE = re.compile(r'^[a-z][a-z0-9+.-]*://', re.I)
_WIKIPEDIA_RE = re.compile(r'^(?:www\.)?([a-z-]+)\.(?:m\.)?wikipedia\.org$', re.I)


def strip_scheme(url: str) -> str:
    """'https://www.example.com/docs/' -> 'www.example.com/docs'"""
    return _SCHEME_RE.sub('', unquote(url)).rstrip('/')


def _host(url: str) -> str:
    host = (urlsplit(url).hostname or '').lower()
    return host[4:] if host.startswith('www.') else host


def _path(url: str) -> str:
    """Decoded path without a trailing slash, e.g. '/organization/clickhouse'."""
    return unquote(urlsplit(url).path).rstrip('/')


def _wikipedia_label(url: str) -> str | None:
    """
    'https://en.wikipedia.org/wiki/Apache_CouchDB#PouchDB' -> 'Apache CouchDB § PouchDB'
    Other languages get an interwiki-style prefix: 'fr:Titre'.
    """
    parts = urlsplit(url)
    m = _WIKIPEDIA_RE.match(parts.hostname or '')
    if not m or not parts.path.startswith('/wiki/'):
        return None
    title = unquote(parts.path[len('/wiki/'):]).replace('_', ' ').strip()
    if not title:
        return None
    if parts.fragment:
        title += ' § ' + unquote(parts.fragment).replace('_', ' ')
    lang = m.group(1).lower()
    return title if lang == 'en' else f'{lang}:{title}'


def factbox_url(url: str, kind: str = WEBSITE) -> tuple[str, str]:
    """
    Returns (label, icon) for a URL of the given `kind` in the factbox.
    Falls back to the URL without its scheme whenever a shorter form doesn't apply.
    """
    label = None
    icon = ICONS.get(kind, ICONS[WEBSITE])
    host = _host(url)

    if kind == SOURCE and host in SOURCE_HOSTS:
        icon = SOURCE_HOSTS[host]
        label = _path(url) or None
    elif kind == CRUNCHBASE and host == 'crunchbase.com':
        label = _path(url) or None
    elif kind == LINKEDIN and host.endswith('linkedin.com'):
        label = _path(url) or None
    elif kind == TWITTER and host in ('twitter.com', 'x.com'):
        m = re.match(r'^/@?(\w+)', urlsplit(url).path)
        label = f'@{m.group(1)}' if m else None
    elif kind == WIKIPEDIA:
        label = _wikipedia_label(url)

    return (label or strip_scheme(url)), icon
