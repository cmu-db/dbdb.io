from bs4 import BeautifulSoup
from django import template
from markdownify.templatetags.markdownify import markdownify

register = template.Library()


@register.filter
def strip_markdown(text: str) -> str:
    """
    Return Markdown *text* as plain text on one line, for excerpts that are not
    rendered as Markdown. Use it before truncatechars, so that the formatting is
    not cut in the middle. The result is not marked safe, so templates escape it.
    """
    if not text:
        return ''
    return ' '.join(BeautifulSoup(markdownify(text), 'html.parser').get_text().split())
