import io
import json
import logging
import posixpath
import re
import time
from datetime import datetime
from email.utils import parsedate_to_datetime
from subprocess import TimeoutExpired
from typing import Any
from urllib.parse import (
    parse_qsl,
    quote,
    unquote,
    urlencode,
    urljoin,
    urlsplit,
    urlunsplit,
)

import requests
from bs4 import BeautifulSoup
from django.conf import settings
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from pptx import Presentation
from PyPDF2 import PdfReader
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright
from requests import ConnectTimeout
from requests.exceptions import ConnectionError, InvalidURL, ReadTimeout
from tldextract import tldextract
from urllib3.exceptions import NewConnectionError, ReadTimeoutError

from dbdb.core.models import (
    Acquisition, CitationUrl, CitationUrlContent, Organization,
    RepositoryInfo, System, SystemFeature, SystemVersion,
)
from dbdb.core.utils import spam
from dbdb.core.utils.repository import get_collector
from dbdb.core.utils.spam import UnexpectedResponseError

LOG = logging.getLogger(__name__)

# --- Configuration ---

MAX_DOWNLOAD_BYTES = 60 * 1024 * 1024
REQUEST_TIMEOUT = 15 # seconds

SKIP_DOMAINS = {
    "//www.crunchbase.com/", # Recaptcha blocks
    "//twitter.com",
    "//x.com",
    "//www.bloomberg.com/",
    "//dl.acm.org/",
    "//dbdb.io/",
    # "//www.linkedin.com/",
    "//docs.4d.com/",
    "//doc.4d.com/",
    '//git-wip-us.apache.org',
    '//angel.co/',
    '//www.cnet.com/', # HTML never renders?
}

SPAM_IGNORE_DOMAINS = {
    # "apache.org",
    "//en.wikipedia.org/",
    "//www.postgresql.org/",
    "//www.slideshare.net/", # LLM spam checker can't handle it?
    "//news.ycombinator.com/",
    "//books.google.com/",
    "//github.com/"
    "//www.businesswire.com/",
    "nytimes.com"
}

IGNORE_TITLES = map(str.lower, [
    "Redirecting to Google Groups",
    "PowerPoint Presentation",
    "PowerPoint 演示文稿",
    "Just a moment...",
    "File not found · GitHub",
    "Redirecting…",
])

REMOVE_TEXT = [
    "There was an error while loading. Please reload this page", # github
    " Uh oh! \n",  # github
]

# --- Exceptions ---

class UnsupportedContentTypeError(RuntimeError):
    pass


# --- Helpers ---

def _get_fragment(url: str) -> str:
    parts = urlsplit(url)
    return parts.fragment

def _url_has_path(url: str) -> bool:
    """Return True if the URL has a meaningful path beyond the root."""
    return bool(urlsplit(url).path.strip('/'))

def _extract_pdf_metadata(url:str, data: bytes, system: System | None = None) -> tuple[str | None, datetime | None]:
    """
    Extract title and oldest date (CreationDate or ModDate) from PDF metadata.

    Returns:
        tuple: (title, oldest_date) where title is a string or None,
               and oldest_date is a timezone-aware datetime or None
    """
    reader = PdfReader(io.BytesIO(data))
    meta = reader.metadata
    LOG.debug(f"meta: {meta}")

    # Extract title
    title = None
    if meta and meta.title:
        title = meta.title.strip() or None

    # Extract dates
    creation_date = None
    mod_date = None
    if meta:
        # Bad meta-data throws errors. We can just ignore it
        try:
            creation_date = meta.creation_date
        except:
            pass
        try:
            mod_date = meta.modification_date
        except:
            pass

    # Find the oldest date
    oldest_date = None
    if creation_date and mod_date:
        oldest_date = min(creation_date, mod_date)
    elif creation_date:
        oldest_date = creation_date
    elif mod_date:
        oldest_date = mod_date

    return title, oldest_date

def _extract_ppt_title(url:str, data: bytes, system: System | None = None) -> str | None:
    prs = Presentation(io.BytesIO(data))
    core = prs.core_properties
    title = None
    if core.title:
        title = core.title.strip()
    return title


def _parse_cache_control(header: str | None) -> dict[str, str | bool]:
    """
    Parse Cache-Control header into a structured dict.
    """
    if not header:
        return {}

    directives = {}
    for part in header.split(","):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            directives[k.lower()] = v.strip('"')
        else:
            directives[part.lower()] = True
    return directives

def _extract_html_title(
        url: str,
        data: bytes,
        encoding: str | None = None,
        system: System | None = None,
        skip_spamcheck: bool = False,
        request_timeout: int | None = None,
    ) -> tuple[str | None, CitationUrl.Status | None]:

    if any(d in url for d in SPAM_IGNORE_DOMAINS):
        skip_spamcheck = True

    title = None
    html = _get_html_page(url, request_timeout=request_timeout)
    soup = BeautifulSoup(html, "html.parser")

    if html and (
        re.search(r'Visit\s+(?:<a[^>]*>)?cloudflare\.com(?:</a>)?\s+for more information', html, re.IGNORECASE)
        or "challenges.cloudflare.com" in html
    ):
        LOG.debug(f"Cloudflare challenge page detected for {url}")
        return None, CitationUrl.Status.IGNORE

    if not skip_spamcheck:
        # <noscript> content is hidden by browsers when JS is enabled; strip it
        # so the LLM doesn't see "You need to enable JavaScript to run this app."
        for tag in soup.find_all("noscript"):
            tag.decompose()

        # Extract the text from the HTML and clean up the newlines and spaces
        # This is wasted space in our prompt context
        text_words = soup.get_text(" ")
        text_words = re.sub(r"(?:\t){1,}", " ", text_words, flags=re.DOTALL)
        text_words = re.sub(r"(?: ){2,}", " ", text_words, flags=re.DOTALL)
        text_words = re.sub(r"(?: \n){2,}", " \n", text_words, flags=re.DOTALL)
        text_words = re.sub(r"(?:\n \n)", " \n", text_words, flags=re.DOTALL)

        for s in REMOVE_TEXT:
            text_words = text_words.replace(s, "")

        # Make sure there is at least something for us to look
        # at when we use the spam checker
        if len(text_words) > 0:
            attempts = 3
            temperature = 0.0
            model = settings.CRAWLER_SPAM_CHECKER_MODEL
            is_spam = None
            while attempts > 0:
                attempts -= 1
                try:
                    is_spam = spam.is_spam(text_words, system,
                                           timeout=request_timeout,
                                           temperature=temperature,
                                           model=model
                    )
                    break
                except UnexpectedResponseError as e:
                    # Ignore if we get a weird LLM response
                    LOG.error(e)
                    if attempts == 0: raise e
                    pass
                model = settings.CRAWLER_SPAM_CHECKER_FALLBACK_MODEL_A if attempts % 2 == 0 else settings.CRAWLER_SPAM_CHECKER_FALLBACK_MODEL_B
                temperature = max(temperature - 0.1, 0.0)
            if is_spam is not None and is_spam:
                return None, CitationUrl.Status.SPAM

    if soup.title and soup.title.string:
        title = soup.title.string.strip()

    return title, None

def _get_html_page(
        url,
        render_wait: float = 10,
        request_timeout: int | None = None) -> str | None:
    timeout_ms = int((request_timeout or render_wait) * 1000)

    html_source = None
    with sync_playwright() as pw:
        browser = pw.firefox.launch(headless=True)
        try:
            context = browser.new_context(
                user_agent=settings.CRAWLER_USER_AGENT,
                # Mask automation signals: JS property and HTTP header
                java_script_enabled=True,
            )
            # Hide navigator.webdriver before any page script runs
            context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )
            page = context.new_page()
            try:
                # wait_until='networkidle' blocks until there are no more than
                # 0 in-flight network requests for 500 ms — ideal for SPAs.
                page.goto(url, wait_until="networkidle", timeout=timeout_ms)
                LOG.debug(f"Page loaded (networkidle): {page.title()!r}")
                html_source = page.content()
            except PlaywrightTimeoutError:
                LOG.debug(f"Timed out waiting for networkidle on {url}; capturing partial page source")
                try:
                    html_source = page.content()
                except Exception:
                    pass
            finally:
                page.close()
        finally:
            browser.close()

    return html_source

# --- Main API ---

def _extract_wikipedia_metadata(
    data: bytes,
    encoding: str | None = None,
) -> tuple[str | None, datetime | None]:
    """Extract title and last_modified from a Wikipedia page without JS rendering.

    Title comes from <meta property="og:title">; last_modified comes from the
    dateModified field in the embedded application/ld+json script block.
    """
    html = data.decode(encoding or 'utf-8', errors='replace')
    soup = BeautifulSoup(html, 'html.parser')

    title = None
    og_title = soup.find('meta', attrs={'property': 'og:title'})
    if og_title and og_title.get('content'):
        title = og_title['content'].strip() or None

    last_modified = None
    for script in soup.find_all('script', attrs={'type': 'application/ld+json'}):
        try:
            ld = json.loads(script.string or '')
            date_str = ld.get('dateModified')
            if date_str:
                last_modified = datetime.fromisoformat(date_str)
                break
        except (json.JSONDecodeError, ValueError, AttributeError):
            pass

    return title, last_modified


TEXT_CONTENT_MAX_CHARS = 8_000


def _check_if_exists(c: CitationUrl, url: str) -> CitationUrl | None:
    """Return an existing CitationUrl that matches *url* or its slash-toggled variant, excluding *c* itself."""
    alt_url = url[:-1] if url.endswith('/') else url + '/'
    return (CitationUrl.objects
            .filter(Q(url=url) | Q(url=alt_url))
            .exclude(pk=c.pk)
            .first())


def fetch_url_metadata(
    url: str,
    *,
    system: System | None = None,
    skip_spamcheck: bool = False,
    request_timeout: int | None = None,
    if_none_match: str | None = None,
    if_modified_since: datetime | None = None,
    allow_redirects: bool = False,
    redirect_ctr: int = 0,
) -> dict[str, Any]:
    """
    Fetch *url* and return its metadata, raw content, and cleaned text.

    With allow_redirects=False (the default), 3xx responses are followed by
    calling this function recursively, and the returned "url" is the redirect
    target. With allow_redirects=True, requests follows redirects internally
    and the returned "url" is always *url*. See process_citation_url() for how
    each mode affects the stored CitationUrl.
    """

    headers = {"User-Agent": settings.CRAWLER_USER_AGENT}
    if if_none_match:
        headers["If-None-Match"] = if_none_match
    if if_modified_since:
        headers["If-Modified-Since"] = if_modified_since.strftime(
            "%a, %d %b %Y %H:%M:%S GMT"
        )

    if not request_timeout:
        request_timeout = REQUEST_TIMEOUT

    # Special Case: Busted Domains
    if any(s in url for s in SKIP_DOMAINS):
        LOG.debug(f"Skipping '{url}' because it is from a domain to ignore")
        return {
            "url": url,
            "status-code": None,
            "content-type": None,
            "content-length": None,
            "status": CitationUrl.Status.IGNORE,
            "title": None,
            "etag": None,
            "last-modified": None,
            "cache-control": None,
            "revalidate": None
        }

    # Special Case: Github Commit
    m = re.match(
        r"https://github\.com/(?P<owner>[^/]+)/(?P<repo>[^/.]+)/commit/(?P<commit>[^/.]+)/?$",
        url,
    )
    if m and "#diff-" not in url:
        owner = m.group("owner")
        repo = m.group("repo")
        commit_id = m.group("commit")
        repo_url = f"https://github.com/{owner}/{repo}.git"
        try:
            # If the Github repo is no longer available, then this will time out
            # So we'll just treat it like a regular page and record the 404 status-code
            collector = get_collector(CitationUrl(url=repo_url))
            collector.clone_url(repo_url, commit=commit_id)
            title, last_modified = collector.get_commit_metadata(commit_id)
            return {
                "url": url,
                "status-code": 200,
                "content-type": None,
                "content-length": None,
                "status": CitationUrl.Status.VALID,
                "title": None, # just use the commit url instead of commit info
                "etag": None,
                "last-modified": last_modified,
                "cache-control": None,
                "revalidate": None
            }
        except TimeoutExpired as e:
            LOG.debug(f"Timeout: {e}")
            pass

    title = None
    status: CitationUrl.Status = CitationUrl.Status.UNKNOWN
    raw_content = ''
    clean_text = ''
    _html_encoding = 'utf-8'

    LOG.debug(f"Fetching '{url}'\n -> Headers: {headers}" )
    with requests.get(
        url,
        stream=True,
        timeout=REQUEST_TIMEOUT,
        headers=headers,
        allow_redirects=True if redirect_ctr > 8 else allow_redirects,
    ) as resp:
        status_code = resp.status_code
        LOG.debug(f"{url}\nstatus_code={status_code}")

        # If we get redirected, then recursively call ourselves
        # with allowing the redirect so that we can get the new URL
        if status_code in (301, 302, 307, 308):
            new_url = resp.headers['Location']
            if not new_url.startswith("http"):
                orig_extracted = tldextract.extract(url)
                new_url = "https://" + orig_extracted.fqdn + new_url
            # Don't normalize because we may get stuck in an infinite loop
            # if the server-side adds back the trailing slash
            normalized_url = normalize_url(new_url)
            if normalized_url + '/' != new_url: new_url = normalized_url

            # Add back the fragment after normalize the redirect
            fragment = _get_fragment(url)
            if fragment: new_url += f"#{fragment}"

            # If the original URL had a meaningful path but the redirect drops
            # it entirely (e.g. redirects to the domain root), the content is
            # gone — keep the original URL and mark it dead.
            if _url_has_path(url) and not _url_has_path(new_url):
                LOG.debug(f"Redirect drops path: {url} -> {new_url}, marking dead")
                return {
                    "url": url,
                    "status": CitationUrl.Status.DEAD,
                    "status-code": status_code,
                    "content-type": None,
                    "content-length": None,
                    "title": None,
                    "etag": None,
                    "last-modified": None,
                    "cache-control": None,
                    "revalidate": None,
                    "raw": '',
                    "text": '',
                }

            LOG.debug(f"Redirect: {new_url}")
            result = fetch_url_metadata(
                new_url,
                system=system,
                skip_spamcheck=skip_spamcheck,
                request_timeout=request_timeout,
                if_none_match=if_none_match,
                if_modified_since=if_modified_since,
                allow_redirects=False,
                redirect_ctr=redirect_ctr+1,
            )
            if not result: return None
            if result["status"] != CitationUrl.Status.SPAM:
                # Only update the URL redirect if the domains are the same.
                # Otherwise they will redirect to a spam cite and we lose the original URL
                orig_extracted = tldextract.extract(url)
                new_extracted = tldextract.extract(new_url)
                if orig_extracted.domain == new_extracted.domain and \
                    orig_extracted.suffix == new_extracted.suffix:
                    LOG.debug(f"Updating URL: status={result['status']} / {new_url}")
                    result["url"] = new_url
            else:
                result["url"] = url
            return result

        content_type = (
            resp.headers.get("Content-Type", "").split(";")[0].lower() or None
        )
        content_length = resp.headers.get("Content-Length", None)
        etag = resp.headers.get("ETag")
        _html_encoding = resp.encoding or 'utf-8'

        last_modified_hdr = resp.headers.get("Last-Modified")
        try:
            last_modified = (
                parsedate_to_datetime(last_modified_hdr)
                if last_modified_hdr
                else None
            )
        except (TypeError, ValueError):
            last_modified = None

        cache_control = _parse_cache_control(
            resp.headers.get("Cache-Control")
        )

        # --- Short-circuit on 304 ---
        if status_code == 304:
            return {
                "url": url,
                "status": CitationUrl.Status.VALID,
                "status-code": status_code,
                "content-type": content_type,
                "content-length": content_length,
                "title": None,
                "etag": etag,
                "last-modified": last_modified,
                "cache-control": cache_control,
                "revalidate": {
                    "if-none-match": etag or if_none_match,
                    "if-modified-since": last_modified or if_modified_since,
                },
            }

        # --- Download body ---
        data = bytearray()
        for chunk in resp.iter_content(chunk_size=8192):
            data.extend(chunk)
            if len(data) > MAX_DOWNLOAD_BYTES:
                raise RuntimeError(f"Download exceeds size limit [#bytes={len(data)}]")
        data = bytes(data)
        if status_code != 404 and len(data) == 0:
            LOG.error(f"Unexpected empty contents for '{url}'")
            status = CitationUrl.Status.IGNORE

    if status == CitationUrl.Status.UNKNOWN:
        status = CitationUrl.Status.DEAD
        if (200 <= status_code < 300) or status_code == 307:
            status = CitationUrl.Status.VALID

    # --- Content-Type dispatch ---

    if status_code != 404 and status != CitationUrl.Status.IGNORE:
        # PDF
        if content_type == "application/pdf":
            title, pdf_last_modified = _extract_pdf_metadata(url, data)
            if pdf_last_modified: last_modified = pdf_last_modified
            try:
                reader = PdfReader(io.BytesIO(data))
                raw_content = '\n'.join(page.extract_text() or '' for page in reader.pages)
                clean_text = raw_content[:TEXT_CONTENT_MAX_CHARS]
            except Exception:
                pass

        # PPTX
        elif content_type in {
            "application/vnd.ms-powerpoint",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        }:
            title = _extract_ppt_title(url, data)

        # HTML — Wikipedia: parse raw bytes directly, skip JS rendering
        elif content_type in {"text/html", "application/xhtml+xml"} and "wikipedia.org" in url:
            wiki_title, wiki_last_modified = _extract_wikipedia_metadata(data, _html_encoding)
            if wiki_title:
                title = wiki_title
            if wiki_last_modified:
                last_modified = wiki_last_modified
            raw_content = data.decode(_html_encoding, errors='replace')
            try:
                soup = BeautifulSoup(data, 'html.parser')
                clean_text = re.sub(r'\s+', ' ', soup.get_text(' ')).strip()[:TEXT_CONTENT_MAX_CHARS]
            except Exception:
                pass

        # HTML
        elif content_type in {"text/html", "application/xhtml+xml"}:
            title, page_status = _extract_html_title(url, data,
                                                     encoding=_html_encoding,
                                                     skip_spamcheck=skip_spamcheck,
                                                     system=system,
                                                     request_timeout=request_timeout)
            if page_status is not None:
                status = page_status
            raw_content = data.decode(_html_encoding, errors='replace')
            try:
                soup = BeautifulSoup(data, 'html.parser')
                for tag in soup.find_all(['script', 'style', 'noscript']):
                    tag.decompose()
                clean_text = re.sub(r'\s+', ' ', soup.get_text(' ')).strip()[:TEXT_CONTENT_MAX_CHARS]
            except Exception:
                pass

    # Postgres text fields cannot store NUL (0x00) characters (common in PDF text)
    if title: title = title.replace("\x00", "")
    if raw_content: raw_content = raw_content.replace("\x00", "")
    if clean_text: clean_text = clean_text.replace("\x00", "")

    # Minor cleaning...
    if title is not None and title:
        title = title.replace("\n", " ")
        title = re.sub(r' {2,}', ' ', title)
        if title and title.strip() == url: title = None
        if title and title.startswith("https://"): title = None
        if title and title.lower() in IGNORE_TITLES: title = None
        if title and status_code in [403, 404]: title = None

    return {
        "url": url,
        "status": status,
        "status-code": status_code,
        "content-type": content_type,
        "content-length": content_length,
        "title": title,
        "etag": etag,
        "last-modified": last_modified,
        "cache-control": cache_control,
        "revalidate": {
            "if-none-match": etag,
            "if-modified-since": last_modified,
        },
        "raw": raw_content,
        "text": clean_text,
    }

def merge_citations(merge_to: CitationUrl, merge_from: list[CitationUrl]) -> CitationUrl:
    """
    Merge all references to each CitationUrl in *merge_from* into *merge_to*,
    then delete the now-unreferenced merge_from rows.

    Handles:
      - M2M through-tables (SystemFeature.citations, SystemVersion citation M2Ms)
      - FK fields on Organization (url, linkedin_url)
      - FK field on Acquisition (citation)
      - FK fields on SystemVersion (system_url, docs_url, sourcerepo_url, wikipedia_url)
      - OneToOne field on RepositoryInfo (sourcerepo_url) — if merge_to already has
        a RepositoryInfo, the duplicate is deleted; otherwise it is reassigned.
    """
    LOG.info(f"Merging {len(merge_from)} citation(s) into {merge_to}" + ("\n->".join(map(str, merge_from))))

    # M2M through-tables: (table, owner_column)
    m2m_tables = [
        ("core_systemfeature_citations",             "systemfeature_id"),
        ("core_systemversion_description_citations", "systemversion_id"),
        ("core_systemversion_end_year_citations",    "systemversion_id"),
        ("core_systemversion_history_citations",     "systemversion_id"),
        ("core_systemversion_start_year_citations",  "systemversion_id"),
        ("core_feature_citations",                   "feature_id"),
        ("core_featureoption_citations",             "featureoption_id"),
        ("core_attribute_citations",                 "attribute_id"),
        ("core_attributeoption_citations",           "attributeoption_id"),
        ("core_docpage_citations",                   "docpage_id"),
    ]

    from_ids = [c.id for c in merge_from]
    all_ids  = from_ids + [merge_to.id]

    with transaction.atomic():
        # ── Promote better crawl data from a VALID merge_from ────────────
        # Among merge_from citations that have status=VALID, find the one
        # with the most recent last_checked.
        best: CitationUrl | None = None
        for c in merge_from:
            if c.status != CitationUrl.Status.VALID or c.last_checked is None:
                continue
            if best is None or c.last_checked > best.last_checked:
                best = c

        if best is not None and (
            merge_to.last_checked is None or best.last_checked > merge_to.last_checked
        ):
            LOG.debug(
                "Promoting crawl data from #%d (checked %s, VALID) "
                "into merge_to #%d (checked %s, status=%s)",
                best.pk, best.last_checked,
                merge_to.pk, merge_to.last_checked, merge_to.get_status_display(),
            )
            merge_to.status            = best.status
            merge_to.last_checked      = best.last_checked
            merge_to.last_modified     = best.last_modified
            merge_to.last_title        = best.last_title
            merge_to.last_contenttype  = best.last_contenttype
            merge_to.last_contentsize  = best.last_contentsize
            merge_to.last_etag         = best.last_etag
            merge_to.last_cachecontrol = best.last_cachecontrol
            merge_to.last_statuscode   = best.last_statuscode
            merge_to.save()

            try:
                src = best.content
                CitationUrlContent.objects.update_or_create(
                    citation=merge_to,
                    defaults={'raw': src.raw, 'text': src.text},
                )
                LOG.debug("  Copied CitationUrlContent from #%d to merge_to #%d", best.pk, merge_to.pk)
            except CitationUrlContent.DoesNotExist:
                pass

        # ── M2M tables ────────────────────────────────────────────────────
        for table, owner_col in m2m_tables:
            with connection.cursor() as cursor:
                placeholders = ', '.join(['%s'] * len(all_ids))
                cursor.execute(
                    f"SELECT id, {owner_col}, citationurl_id "
                    f"FROM {table} WHERE citationurl_id IN ({placeholders})",
                    all_ids,
                )
                rows = cursor.fetchall()

                # Pairs (owner_id, citationurl_id) already pointing at merge_to
                keep_pairs: set[tuple[int, int]] = {
                    (row[1], row[2]) for row in rows if row[2] == merge_to.id
                }
                to_update: list[tuple[int, int]] = []
                to_delete: list[tuple[int, int]] = []

                for _row_id, owner_id, cit_id in rows:
                    if cit_id == merge_to.id:
                        continue
                    if (owner_id, merge_to.id) in keep_pairs:
                        to_delete.append((owner_id, cit_id))
                    else:
                        to_update.append((owner_id, cit_id))
                        keep_pairs.add((owner_id, merge_to.id))

                for owner_id, cit_id in to_update:
                    cursor.execute(
                        f"UPDATE {table} SET citationurl_id = %s "
                        f"WHERE citationurl_id = %s AND {owner_col} = %s",
                        [merge_to.id, cit_id, owner_id],
                    )
                    LOG.info("Updated %d row(s) in %s", cursor.rowcount, table)

                for owner_id, cit_id in to_delete:
                    cursor.execute(
                        f"DELETE FROM {table} "
                        f"WHERE citationurl_id = %s AND {owner_col} = %s",
                        [cit_id, owner_id],
                    )
                    LOG.info("Deleted %d row(s) in %s", cursor.rowcount, table)

        # ── FK fields ─────────────────────────────────────────────────────
        for citation in merge_from:
            orgs = Organization.objects.filter(url=citation)
            for obj in orgs:
                LOG.debug("  Organization #%d .url", obj.pk)
            orgs.update(url=merge_to)

            orgs = Organization.objects.filter(linkedin_url=citation)
            for obj in orgs:
                LOG.debug("  Organization #%d .linkedin_url", obj.pk)
            orgs.update(linkedin_url=merge_to)

            acqs = Acquisition.objects.filter(citation=citation)
            for obj in acqs:
                LOG.debug("  Acquisition #%d .citation", obj.pk)
            acqs.update(citation=merge_to)

            svs = SystemVersion.objects.filter(system_url=citation)
            for obj in svs:
                LOG.debug("  SystemVersion #%d .system_url", obj.pk)
            svs.update(system_url=merge_to)

            svs = SystemVersion.objects.filter(docs_url=citation)
            for obj in svs:
                LOG.debug("  SystemVersion #%d .docs_url", obj.pk)
            svs.update(docs_url=merge_to)

            svs = SystemVersion.objects.filter(sourcerepo_url=citation)
            for obj in svs:
                LOG.debug("  SystemVersion #%d .sourcerepo_url", obj.pk)
            svs.update(sourcerepo_url=merge_to)

            svs = SystemVersion.objects.filter(wikipedia_url=citation)
            for obj in svs:
                LOG.debug("  SystemVersion #%d .wikipedia_url", obj.pk)
            svs.update(wikipedia_url=merge_to)

            svs = SystemVersion.objects.filter(twitter_url=citation)
            for obj in svs:
                LOG.debug("  SystemVersion #%d .twitter_url", obj.pk)
            svs.update(twitter_url=merge_to)

            # RepositoryInfo is OneToOne with CASCADE — reassign or drop duplicate
            try:
                ri = RepositoryInfo.objects.get(sourcerepo_url=citation)
                if RepositoryInfo.objects.filter(sourcerepo_url=merge_to).exists():
                    ri.delete()
                    LOG.info("Deleted duplicate RepositoryInfo for %s", citation.url)
                else:
                    ri.sourcerepo_url = merge_to
                    ri.save()
                    LOG.info("Reassigned RepositoryInfo from %s to %s", citation.url, merge_to.url)
            except RepositoryInfo.DoesNotExist:
                pass

        # ── Delete the now-unreferenced source citations ───────────────────
        deleted, _ = CitationUrl.objects.filter(id__in=from_ids).delete()
        LOG.info("Deleted %d CitationUrl(s): %s", deleted, from_ids)

    return merge_to


def process_citation_url(
        citation_url: CitationUrl,
    *,
        system: System | None = None,
        skip_spamcheck: bool = False,
        request_timeout: int | None = None,
        allow_redirects: bool = False,
        normalize: bool = False,
        dry_run: bool = False,
        skip_redirects: bool = False,
) -> tuple[CitationUrl, dict[str, Any] | None]:
    """
    Clean, fetch, and update one CitationUrl in-place.

    Returns:
        (surviving, None)    — citation_url was merged into *surviving* and deleted;
                               caller should skip further processing.
        (citation_url, info) — normal path; metadata fields updated (not saved);
                               CitationUrlContent saved if content was fetched;
                               caller should apply info["title"] and then save.

    With dry_run=True, nothing is written to the database: merges and content
    are only logged, and the in-memory citation_url is updated but not saved.

    Redirect handling (allow_redirects vs. skip_redirects):

        allow_redirects=False (default)
            fetch_url_metadata() follows 3xx responses itself so it can apply
            its own rules: a redirect that drops the URL's path is marked DEAD,
            and a SPAM target keeps the original URL. info["url"] holds the
            redirect target, and citation_url.url is rewritten to it, or merged
            into an existing CitationUrl that already has that URL.

        allow_redirects=True
            requests follows redirects internally, so fetch_url_metadata() only
            sees the final response. None of the rules above apply (a dead page
            that redirects to a homepage is VALID), and info["url"] stays the
            original URL, so citation_url.url is never rewritten or merged.

        skip_redirects=True
            Redirects are handled exactly as with allow_redirects=False, so the
            DEAD/SPAM rules still apply and the status, title, and content come
            from the redirect target. But citation_url.url is never rewritten
            or merged into the target. Use this for URLs that must keep their
            value even when the site is down and redirects elsewhere, such as
            SystemVersion.system_url.
    """
    info = None
    merged = False

    # URL cleanup — fix common malformed URL patterns
    if not citation_url.url.lower().startswith("http"):
        parts = citation_url.url.split(" ")
        if parts[0].isdigit() and len(parts) > 1: citation_url.url = parts[1].strip()
        if parts[0].startswith("ttp:"): citation_url.url = 'h' + parts[0]
    match = re.match(r"(http(.*?))[\s]+Section.*", citation_url.url, re.IGNORECASE)
    if match:
        citation_url.url = match.group(0)

    if normalize:
        orig_url = citation_url.url
        citation_url.url = normalize_url(orig_url)
        if orig_url != citation_url.url:
            LOG.info(f"NORMALIZE: {orig_url} -> {citation_url.url}")

    # Pre-fetch duplicate check
    other = _check_if_exists(citation_url, citation_url.url)
    if other is not None:
        if dry_run:
            LOG.info(f"[dry-run] Would merge #{citation_url.id} into #{other.id}")
        else:
            merge_citations(other, [citation_url])
        return other, info

    try:
        info = fetch_url_metadata(
            citation_url.url,
            system=system,
            skip_spamcheck=skip_spamcheck,
            request_timeout=request_timeout,
            allow_redirects=allow_redirects,
        )

        # Post-redirect duplicate check
        if skip_redirects and "url" in info and citation_url.url != info["url"]:
            LOG.info(f"[skip-redirects] Keeping {citation_url.url} (redirected to {info['url']})")
        elif "url" in info and citation_url.url != info["url"]:
            new_url = info["url"]
            other = _check_if_exists(citation_url, new_url)
            if other is not None:
                if dry_run:
                    LOG.info(f"[dry-run] Would merge #{citation_url.id} into #{other.id}")
                else:
                    merge_citations(other, [citation_url])
                merged = True
                return other, info
            citation_url.url = new_url

        # Update metadata fields (status and last_title are set below, after the try block)
        citation_url.last_statuscode = info["status-code"]
        citation_url.last_contenttype = info["content-type"]
        citation_url.last_contentsize = info["content-length"]
        citation_url.last_cachecontrol = info["cache-control"]
        citation_url.last_etag = info["etag"]
        citation_url.last_modified = info["last-modified"]
        citation_url.status = info["status"]

        # Response headers can be longer than their columns (e.g., Shopify ETags)
        for field in ('last_contenttype', 'last_etag'):
            value = getattr(citation_url, field)
            max_length = CitationUrl._meta.get_field(field).max_length
            if value and len(value) > max_length:
                setattr(citation_url, field, value[:max_length])

        # Save content if fetched
        raw_content = info.get("raw") or ''
        clean_text = info.get("text") or ''
        if dry_run and (raw_content or clean_text):
            LOG.info(f"[dry-run] Would save content: raw={len(raw_content):,} chars, text={len(clean_text):,} chars")
        elif raw_content or clean_text:
            CitationUrlContent.objects.update_or_create(
                citation=citation_url,
                defaults={'raw': raw_content, 'text': clean_text},
            )

        max_title = CitationUrl._meta.get_field('last_title').max_length
        if not (citation_url.status == CitationUrl.Status.DEAD and citation_url.last_title):
            citation_url.last_title = info["title"]
            if citation_url.last_title and len(citation_url.last_title) > max_title:
                citation_url.last_title = citation_url.last_title[:max_title]

    except (TimeoutError, ReadTimeoutError, ConnectTimeout, ReadTimeout, ConnectionError, NewConnectionError) as e:
        LOG.warning(f"Connection failed for {citation_url}: {e}")
        info = {"status": CitationUrl.Status.DEAD, "title": None}

    except InvalidURL as e:
        LOG.warning(f"Invalid URL {citation_url}: {e}")
        info = {"status": CitationUrl.Status.IGNORE, "title": None}

    except:
        if info is None:
            info = {"status": CitationUrl.Status.DEAD, "title": None}
        else:
            info["status"] = CitationUrl.Status.DEAD
        raise

    finally:
        # A merged citation_url has been deleted, so saving it would re-insert it
        if not merged:
            if info is not None:
                citation_url.status = info["status"]
            citation_url.last_checked = timezone.now()
            if not dry_run:
                citation_url.save()

    return citation_url, info


def crawl_citation_url(
    citation: CitationUrl,
    *,
    system: "System | None" = None,
    recrawl_cutoff,
    skip_spamcheck: bool = False,
) -> str | None:
    """Fetch text for one CitationUrl, using cached content when fresh enough.

    Returns the page text, or None if the URL should be skipped / has no text.
    See crawl_citation() for *recrawl_cutoff*.
    """
    _, content = crawl_citation(citation, system=system, recrawl_cutoff=recrawl_cutoff,
                                skip_spamcheck=skip_spamcheck)
    return (content.text or None) if content else None


def crawl_citation(
    citation: CitationUrl,
    *,
    system: "System | None" = None,
    recrawl_cutoff,
    skip_spamcheck: bool = False,
) -> tuple[CitationUrl, CitationUrlContent | None]:
    """Fetch the content of one CitationUrl, using cached content when fresh enough.

    Returns (surviving citation, content). The surviving citation differs from
    *citation*, which is then deleted, if the URL redirects to one that already
    has a CitationUrl. The content is None if the URL should be skipped or has
    no text. *recrawl_cutoff* is a timezone-aware datetime; URLs last checked at
    or after that cutoff reuse cached content instead of making a new HTTP request.
    """
    if citation.last_checked and citation.last_checked >= recrawl_cutoff:
        if citation.status in (
            CitationUrl.Status.SPAM,
            CitationUrl.Status.DEAD,
            CitationUrl.Status.IGNORE,
        ):
            LOG.warning(f"{citation} status is {citation.status}. Skipping...")
            return citation, None
        try:
            content = citation.content
            if content.text or content.raw:
                LOG.info(f"  Using cached content for {citation.url}")
                return citation, content
        except CitationUrlContent.DoesNotExist:
            pass

    LOG.info(f"  Crawling {citation.url} [skip_spamcheck={skip_spamcheck}]")
    citation_id = citation.pk
    survivor, result = process_citation_url(citation, system=system, skip_spamcheck=skip_spamcheck)
    if survivor.pk != citation_id:
        # Merged into an existing CitationUrl, which may have its own cached content
        return crawl_citation(survivor, system=system, recrawl_cutoff=recrawl_cutoff,
                              skip_spamcheck=skip_spamcheck)
    if survivor.status == CitationUrl.Status.VALID and (result.get('raw') or result.get('text')):
        return survivor, CitationUrlContent.objects.get(citation=survivor)
    return survivor, None


# Sites that host many projects, where only the project's own pages are its documentation
CODE_HOSTS = {'github.com', 'gitlab.com', 'bitbucket.org', 'codeberg.org'}
# Linked files that cannot be read as documentation pages
SKIP_LINK_EXTENSIONS = ('.png', '.jpg', '.jpeg', '.gif', '.svg', '.webp', '.ico', '.css', '.js', '.json',
                        '.xml', '.zip', '.gz', '.tgz', '.bz2', '.xz', '.exe', '.dmg', '.jar', '.mp4')
# A page with less text (or fewer links) than this is probably rendered by JavaScript
MIN_PAGE_TEXT_CHARS = 200
MIN_PAGE_LINKS = 5


def _site_key(url: str) -> tuple[str, ...]:
    """What the pages of one documentation site have in common: the registered
    domain (rza.github.io and gza.github.io differ), or the repository on a code host."""
    parts = urlsplit(url)
    host = (parts.hostname or '').removeprefix('www.')
    if host in CODE_HOSTS:
        return (host, *[p.lower() for p in parts.path.split('/') if p][:2])
    ext = tldextract.extract(url, include_psl_private_domains=True)
    # No suffix: an IP address or an unknown top-level domain
    return (ext.domain, ext.suffix) if ext.suffix else (host,)


def collect_page_links(html: str, base_url: str) -> list[tuple[str, str]]:
    """The distinct (normalized URL, link text) links in *html* to pages of the same site, without fragments."""
    soup = BeautifulSoup(html, 'html.parser')
    base = soup.find('base', href=True)
    if base:
        base_url = urljoin(base_url, base['href'])
    site = _site_key(base_url)
    links: dict[str, str] = {}
    for a in soup.find_all('a', href=True):
        try:
            url = urljoin(base_url, a['href'].strip())
            if not url.startswith(('http://', 'https://')) or _site_key(url) != site:
                continue
            url = normalize_url(url.split('#', 1)[0])
        except ValueError:
            continue  # malformed link
        if urlsplit(url).path.lower().endswith(SKIP_LINK_EXTENSIONS):
            continue
        text = re.sub(r'\s+', ' ', a.get_text(' ')).strip()
        # Keep the first link that has a text (e.g. not an icon)
        if not links.get(url):
            links[url] = text
    return list(links.items())


def get_citation_links(citation: CitationUrl, content: CitationUrlContent) -> list[tuple[str, str]]:
    """collect_page_links() of a crawled page, rendering it if its stored HTML has almost no links."""
    links = collect_page_links(content.raw, citation.url)
    if len(links) < MIN_PAGE_LINKS and _is_html(citation):
        rendered = collect_page_links(_get_html_page(citation.url) or '', citation.url)
        if len(rendered) > len(links):
            return rendered
    return links


def _is_html(citation: CitationUrl) -> bool:
    return citation.last_contenttype in (None, 'text/html', 'application/xhtml+xml')


def _extract_main_text(html: str) -> str:
    """The text of the main content of *html*, without menus, sidebars, and footers."""
    soup = BeautifulSoup(html, 'html.parser')
    for tag in soup.find_all(['script', 'style', 'noscript', 'nav', 'aside', 'footer']):
        tag.decompose()

    def text_of(tag) -> str:
        return re.sub(r'\s+', ' ', tag.get_text(' ')).strip()

    main = max((text_of(t) for t in soup.select('main, article, [role=main]')), key=len, default='')
    return main if len(main) >= MIN_PAGE_TEXT_CHARS else text_of(soup)


def get_citation_main_text(citation: CitationUrl, content: CitationUrlContent, max_chars: int) -> str:
    """
    The main text of a crawled page, up to *max_chars*. Unlike content.text it is
    not cut at TEXT_CONTENT_MAX_CHARS and leaves out the navigation. A page whose
    stored HTML has almost no text is rendered.
    """
    if not _is_html(citation):
        return (content.raw or content.text)[:max_chars]
    text = _extract_main_text(content.raw) if content.raw else content.text
    if len(text) < MIN_PAGE_TEXT_CHARS:
        text = max(text, _extract_main_text(_get_html_page(citation.url) or ''), key=len)
    return text[:max_chars]


def get_systems(c: CitationUrl,
                current_only: bool | None = False) -> list[System]:
    """
    Return the list of systems that reference this CitationURL
    :param citation:
    :return:
    """

    # Check the SystemFeatures first
    # features = SystemFeature.objects.filter(citations__in=[c])
    features = SystemFeature.objects.filter(citations__in=[c])
    if current_only:
        features = features.filter(version__is_current=True)
    systems = set([sf.version.system for sf in features])

    # Then check all CitationUrl fields on SystemVersions
    versions = SystemVersion.objects.filter(
        # M2M citation fields
        Q(description_citations__in=[c]) |
        Q(start_year_citations__in=[c]) |
        Q(end_year_citations__in=[c]) |
        Q(history_citations__in=[c]) |
        # FK URL fields
        Q(system_url=c) |
        Q(docs_url=c) |
        Q(sourcerepo_url=c) |
        Q(wikipedia_url=c) |
        Q(twitter_url=c) |
        # Developer org URLs
        Q(developer_orgs__url=c) |
        Q(developer_orgs__linkedin_url=c) |
        # Acquisition citation
        Q(acquisitions__citation=c)
    ).distinct()
    if current_only:
        versions = versions.filter(is_current=True)
    systems.update(v.system for v in versions)

    return list(systems)



def normalize_url(url: str) -> str:
    """
    Normalize a URL for comparison/deduplication while preserving fragments.
    """

    # HACK: Remove any URLs that already link to archive.org
    m = re.match(r"https://web\.archive\.org/web/.*?/(?P<url>http[s]?:/[/]?.*?)$", url, re.IGNORECASE)
    if m:
        url = m.group('url').strip()
        LOG.debug(f"Removed archive.org prefix: {url}")

    parts = urlsplit(url)

    # 1. Lowercase scheme and hostname
    scheme = parts.scheme.lower()
    hostname = parts.hostname.lower() if parts.hostname else ""

    # 2. Remove default ports
    try:
        port = parts.port
    except ValueError:
        port = 443 if scheme == "https" else 80
    except:
        raise
    if port and not (
        (scheme == "http" and port == 80)
        or (scheme == "https" and port == 443)
    ):
        netloc = f"{hostname}:{port}"
    else:
        netloc = hostname

    # Preserve userinfo if present
    if parts.username:
        userinfo = parts.username
        if parts.password:
            userinfo += f":{parts.password}"
        netloc = f"{userinfo}@{netloc}"
    # HACK: We sometimes got two dots at the end of a netloc?
    if netloc.endswith(".."):
        netloc = netloc[:-2]

    # 3. Normalize path
    path = unquote(parts.path)
    path = posixpath.normpath(path)

    # If there is no path, then this will add a dot. Remove that if we only have a dot
    if path in {".", "/"}: path = ""
    # If there is a path and it doesn't start with '/', then add the slash
    # We will purposely exclude a path for root domain URLs
    if path and not path.startswith("/"):
        path = "/" + path
    if path != "/" and path.endswith("/"):
        path = path[:-1]

    # Re-encode path
    path = quote(path, safe="/~:@")

    # 4. Normalize query (sorted, utm_source stripped)
    query_params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                    if k.lower() != 'utm_source']
    query = urlencode(sorted(query_params), doseq=True)

    # 5. Preserve fragment
    fragment = parts.fragment

    LOG.debug(f"Normalize: {url}\n+ scheme: {scheme}\n+ netloc: {netloc}\n+ path: {path}\n+ query: {query}\n+ fragment: {fragment}")
    return urlunsplit((scheme, netloc, path, query, fragment))
