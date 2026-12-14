from django import template

from dbdb.core.models import Logo

register = template.Library()


def _logo_file(logo):
    """Accept a Logo, a ThumbnailerFieldFile, or a raw path string; return the file/path."""
    if isinstance(logo, Logo):
        return logo.image
    return logo


@register.inclusion_tag("components/_system_logo.html")
def system_logo(version, system):
    """
    Renders the factbox logo block for a SystemVersion.

    When a logo exists: wraps it in a link to the logos page and shows a
    "Logo Versions" link below, sizing the image with logo-tall/logo-normal
    based on aspect ratio.
    When no logo: falls back to the mono-tile initials box.
    """
    logo_obj = version.logo
    logo = logo_obj.image if logo_obj else None
    logo_url = None
    is_svg = False
    is_tall = False
    if logo:
        logo_url = logo.url
        is_svg = logo_url.lower().endswith('.svg')
        h = logo_obj.height or 0
        w = logo_obj.width or 0
        is_tall = h > w
    return {
        'logo': logo,
        'logo_url': logo_url,
        'is_svg': is_svg,
        'is_tall': is_tall,
        'system': system,
        'version': version,
    }


@register.inclusion_tag("components/_mono_tile.html")
def mono_tile(logo, name:str, alias:str='thumb', extra_classes:str='', lazy:bool=True):
    """
    Renders a mono-tile box containing either a system logo image or the
    system's initial letter as a fallback.

    logo         – Logo, ThumbnailerFieldFile, or raw string path (from .values())
    name         – Display name; first letter used as fallback initial
    alias        – easy-thumbnails alias for resizing (default: 'thumb')
    extra_classes – Additional CSS classes appended to the outer <span>
    lazy         – Whether to add loading="lazy" to the <img> tag
    """
    logo = _logo_file(logo)
    logo_url = None
    is_svg = False
    if logo:
        try:
            logo_url = logo.url                 # ThumbnailerFieldFile
        except AttributeError:
            logo_url = f'/media/{logo}'         # raw string from .values()
        is_svg = logo_url.lower().endswith('.svg')
    return {
        'logo': logo,
        'logo_url': logo_url,
        'is_svg': is_svg,
        'name': name,
        'alias': alias,
        'extra_classes': extra_classes,
        'lazy': lazy,
    }
