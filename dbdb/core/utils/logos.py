import hashlib
import io
import json
import logging
import math
import re
import xml.etree.ElementTree as ET
from collections import Counter

from ollama import chat
from PIL import Image

LOG = logging.getLogger(__name__)

# Minimum Euclidean RGB distance between the extracted logo colors, so that
# anti-aliased shades of the same color are not reported as separate colors.
MIN_COLOR_DISTANCE = 60

# Number of most-common colors considered as candidates for the secondary colors.
SECONDARY_COLOR_POOL = 200


def file_hash(fileobj) -> str:
    """Return the SHA-256 hex digest of a file object's contents (reads from the start)."""
    digest = hashlib.sha256()
    if hasattr(fileobj, 'seek'):
        fileobj.seek(0)
    if hasattr(fileobj, 'chunks'):
        chunks = fileobj.chunks()
    else:
        chunks = iter(lambda: fileobj.read(1024 * 1024), b'')
    for chunk in chunks:
        digest.update(chunk)
    if hasattr(fileobj, 'seek'):
        fileobj.seek(0)
    return digest.hexdigest()


# A DOCTYPE, with an optional internal subset ([...]) of declarations
_SVG_DOCTYPE_RE = re.compile(rb'<!DOCTYPE[^\[>]*(?:\[(.*?)\])?\s*>', re.DOTALL | re.IGNORECASE)
# An internal general entity with a literal value: <!ENTITY name "value">
_SVG_ENTITY_RE = re.compile(rb'<!ENTITY\s+([A-Za-z_][\w.-]*)\s+(["\'])([^"\'<&%]*)\2\s*>')
_SVG_ENTITY_REF_RE = re.compile(rb'&([A-Za-z_][\w.-]*);')
# Attributes whose value is a literal "null" (e.g. stroke-opacity="null"), which cairosvg cannot parse
_SVG_NULL_ATTR_RE = re.compile(rb' [\w:-]+="null"')
# A self-closing <use/> without an href: it references nothing (browsers draw nothing), but
# cairosvg treats it as a reference to the whole document and recurses until it crashes
_SVG_EMPTY_USE_RE = re.compile(rb'<use\b(?![^>]*\bhref\s*=)[^>]*/>')


def read_svg(path: str) -> bytes:
    """
    Read an SVG logo file and clean it up so cairosvg can render it safely.

    SECURITY: logo SVGs are uploaded by users, so they must never be rendered
    with cairosvg's unsafe=True. Unsafe mode expands XML entities and fetches
    external resources, so a crafted SVG could embed local files from the
    server (e.g. <!ENTITY x SYSTEM "file:///etc/passwd"> or
    <image href="file:///...">) in a generated image, or make the server
    request arbitrary URLs. Always render logo SVGs through svg_to_png(),
    which uses this function and keeps cairosvg in its default safe mode.

    Safe mode rejects any DOCTYPE entity declaration, but Adobe Illustrator
    exports declare their namespace URLs as entities
    (<!ENTITY ns_ai "http://ns.adobe.com/...">). So that these logos still
    render, entities with plain-text values are substituted once (not
    recursively) and the DOCTYPE is removed. External, parameter, and nested
    entities are not expanded; a file using them still fails to parse.

    Two kinds of broken markup that cairosvg cannot handle are also removed:
    attributes with a literal "null" value (e.g. stroke-opacity="null") and
    <use/> elements without an href.
    """
    with open(path, 'rb') as fh:
        data = _SVG_NULL_ATTR_RE.sub(b'', fh.read())
    data = _SVG_EMPTY_USE_RE.sub(b'', data)
    doctype = _SVG_DOCTYPE_RE.search(data)
    if not doctype:
        return data
    entities = {
        name: value.replace(b'"', b'&quot;')
        for name, _, value in _SVG_ENTITY_RE.findall(doctype.group(1) or b'')
    }
    data = data[:doctype.start()] + data[doctype.end():]
    if entities:
        data = _SVG_ENTITY_REF_RE.sub(lambda m: entities.get(m.group(1), m.group(0)), data)
    return data


def svg_to_png(path: str, **kwargs) -> bytes:
    """
    Rasterize an SVG logo to PNG bytes in cairosvg's safe mode (see read_svg()).

    kwargs are passed to cairosvg.svg2png (e.g. output_width, output_height).
    The file path is deliberately not passed as the base URL: in safe mode,
    cairosvg would then treat internal references such as a gradient's
    href="#A" as fetching the file itself and drop them.
    """
    try:
        import cairosvg
    except ImportError:
        raise ImportError("cairosvg is required for SVG support. Install with: uv add cairosvg")
    if kwargs.get('unsafe'):
        raise ValueError("Logo SVGs are user uploads and must not be rendered with unsafe=True")
    return cairosvg.svg2png(bytestring=read_svg(path), **kwargs)


def load_image(path: str) -> Image.Image:
    """Open a logo (JPG, PNG, GIF, SVG, ...) as an RGB image.

    SVGs are rasterized with cairosvg; transparent areas are composited onto white.
    """
    if path.lower().endswith('.svg'):
        try:
            png_data = svg_to_png(path)
        except ValueError:
            png_data = svg_to_png(path, output_width=200, output_height=200)
        img = Image.open(io.BytesIO(png_data))
    else:
        img = Image.open(path)

    if img.mode != 'RGB':
        if img.mode == 'RGBA':
            background = Image.new('RGB', img.size, (255, 255, 255))
            background.paste(img, mask=img.split()[3])
            img = background
        else:
            img = img.convert('RGB')
    return img


def extract_dimensions(path: str) -> tuple[int, int]:
    """
    Return (width, height) of an image.
    Supports JPG, PNG, GIF, and SVG.
    """

    # --- SVG ---
    if path.lower().endswith(".svg"):
        root = ET.fromstring(read_svg(path))

        # SVG width/height may include units (like "100px")
        def parse_dim(value):
            if value is None:
                return None
            value = value.strip()
            # strip "px" or other units
            num = "".join(c for c in value if (c.isdigit() or c == "."))
            return float(num) if num else None

        w = parse_dim(root.get("width"))
        h = parse_dim(root.get("height"))

        # If width/height not explicitly set, check viewBox
        if (w is None or h is None) and root.get("viewBox"):
            _, _, vb_w, vb_h = map(float, root.get("viewBox").split())
            w = w or vb_w
            h = h or vb_h

        if w is None or h is None:
            raise ValueError("Unable to determine SVG dimensions.")

        return int(w), int(h)

    # --- Raster (JPG/PNG/GIF/etc.) ---
    with Image.open(path) as img:
        return img.width, img.height

def _saturation(color) -> float:
    r, g, b = color
    max_val = max(r, g, b)
    min_val = min(r, g, b)
    return 0 if max_val == 0 else (max_val - min_val) / max_val


def _color_distance(c1, c2) -> float:
    return math.dist(c1, c2)


def extract_colors(image_path: str, count: int = 3, exclude_dark: bool = True,
                   min_saturation: int = 20, top_n: int = 10) -> list[tuple[int, int, int]]:
    """
    Extract up to *count* prominent, visually distinct colors from an image (logo).

    The first color is the most prominent color (same algorithm as before the
    logo refactor, so existing logo_color values stay consistent). Each further
    color is the next best-scoring candidate that is at least MIN_COLOR_DISTANCE
    away from every color already chosen. Fewer than *count* colors are returned
    when the logo does not have that many distinct colors.

    Args:
        image_path: Path to the image file (JPG, PNG, SVG, etc.)
        count: Maximum number of colors to return
        exclude_dark: If True, excludes very dark colors (like black text)
        min_saturation: Minimum saturation threshold (0-255) to filter out grays/blacks
        top_n: Number of top colors to consider for the primary color

    Returns:
        List of (R, G, B) tuples, most prominent first
    """
    img = load_image(image_path)

    # Resize for faster processing (maintain aspect ratio)
    img.thumbnail((200, 200))
    pixels = list(img.getdata())

    # Filter out colors based on criteria
    filtered_pixels = []
    for r, g, b in pixels:
        # Skip white and near-white pixels (common backgrounds)
        if r > 240 and g > 240 and b > 240:
            continue

        if exclude_dark:
            # Exclude very dark colors (likely text)
            brightness = (r + g + b) / 3
            if brightness < 50:
                continue
            # Exclude low saturation colors (grays, blacks)
            if _saturation((r, g, b)) * 255 < min_saturation:
                continue

        filtered_pixels.append((r, g, b))

    # If we filtered everything out, fall back to original pixels (excluding white)
    if not filtered_pixels:
        filtered_pixels = [(r, g, b) for r, g, b in pixels
                           if not (r > 240 and g > 240 and b > 240)]

    # If still empty, return a default color
    if not filtered_pixels:
        return [(100, 100, 100)]

    color_counts = Counter(filtered_pixels)

    def score(item):
        color, n = item
        # Score based on both frequency and saturation, to favor vibrant brand colors
        return n * (1 + _saturation(color))

    # Primary color: best score among the top_n most common colors
    top_colors = color_counts.most_common(top_n)
    chosen = [max(top_colors, key=score)[0]]

    # Secondary colors: best-scoring distinct candidates from a wider pool
    candidates = sorted(color_counts.most_common(SECONDARY_COLOR_POOL), key=score, reverse=True)
    for color, _ in candidates:
        if len(chosen) >= count:
            break
        if all(_color_distance(color, c) >= MIN_COLOR_DISTANCE for c in chosen):
            chosen.append(color)

    return chosen[:count]


def extract_color(image_path: str, exclude_dark: bool = True,
                  min_saturation: int = 20, top_n: int = 10) -> tuple[int, int, int]:
    """Return the single most prominent color of an image (see extract_colors)."""
    return extract_colors(image_path, count=1, exclude_dark=exclude_dark,
                          min_saturation=min_saturation, top_n=top_n)[0]


def color_to_hex(rgb: tuple[int, int, int]) -> str:
    """Convert RGB tuple to hex color string."""
    return '#{:02x}{:02x}{:02x}'.format(*rgb)


# ==============================================
# Logo descriptions (Ollama)
# ==============================================

# The logo categories (the iconography of a logo: broad categories of Logo.mascot,
# so that e.g. 'goshawk', 'crane', and 'hummingbird' can all be found as birds,
# plus 'wordmark' for logos that are only text) are the AttributeOptions of this
# Attribute. Each option's description lists examples given to the model.
MASCOT_ATTRIBUTE_SLUG = 'logo-mascot'

# Mascot and category of a logo that is only text, with no separate symbol
MASCOT_WORDMARK = 'wordmark'

# Category of a logo whose symbol is a stylized letter or monogram (its mascot is the letter)
MASCOT_LETTER = 'letter'

# Categories whose mascot is never displayed alongside the category name: the
# category already says everything (e.g. the mascot 'S' of a Letter logo)
MASCOT_HIDDEN_CATEGORIES = frozenset({MASCOT_WORDMARK, MASCOT_LETTER})


def display_mascot(mascot: str, category_slug: str = '', category_name: str = '') -> str:
    """The mascot to show next to its category, or '' when it would only repeat the
    category (e.g. 'bird' in Bird) or the category hides its mascot (wordmark, letter)."""
    if not mascot or category_slug in MASCOT_HIDDEN_CATEGORIES:
        return ''
    if category_name and mascot.casefold() == category_name.casefold():
        return ''
    return mascot


def load_mascot_categories() -> list[tuple[str, str]]:
    """[(slug, examples)] of the configured mascot categories, ordered by name."""
    from dbdb.core.models import AttributeOption  # models imports this module
    return [
        (slug, description.strip() or name)
        for slug, name, description in AttributeOption.objects
        .filter(attribute__slug=MASCOT_ATTRIBUTE_SLUG)
        .order_by('name')
        .values_list('slug', 'name', 'description')
    ]


# Mascot names the model returns that we store under a different name
MASCOT_ALIASES = {
    'cylinder': 'database',
    'database cylinder': 'database',
    'text': MASCOT_WORDMARK,
    'text only': MASCOT_WORDMARK,
    'logotype': MASCOT_WORDMARK,
}

_NO_MASCOT = ('none', 'no', 'n/a', 'null', 'false')


def logo_description_schema(slugs) -> dict:
    """JSON schema for describe_logo(); the category is limited to the given slugs."""
    return {
        'type': 'object',
        'properties': {
            'description': {'type': 'string'},
            'mascot': {'type': 'string'},
            'mascot_category': {'type': 'string', 'enum': list(slugs) + ['']},
        },
        'required': ['description', 'mascot', 'mascot_category'],
    }

LOGO_DESCRIPTION_PROMPT = (
    "You are describing the logo of a database management system{name}.\n"
    "Describe what the logo looks like in one to three sentences: whether it is a "
    "wordmark, an icon/symbol, or both; the main shapes; the colors; and any text.\n"
    "Then identify the logo's mascot: the main object or figure pictured in the logo's "
    "icon/symbol, whatever it is. It may be an animal (e.g. an elephant, dolphin, seal, "
    "bird, or bee) or any other object (e.g. a feather, leaf, flame, or key). "
    "Set 'mascot' to what it is as a short lower-case singular noun of one or two words, "
    "without colors or other adjectives (e.g. \"elephant\", \"feather\", \"leaf\", not "
    "\"blue feather\"). Name the specific kind of animal when it is one. "
    "If the symbol is a cylinder, or a stack of disks, set 'mascot' to \"database\". "
    "If the symbol is only a geometric shape or a stylized letter, set 'mascot' to that "
    "shape or letter (e.g. \"hexagon\", \"q\"). "
    "If the logo is only text (a wordmark) with no separate symbol, icon, or picture, "
    "set 'mascot' to \"wordmark\".\n"
    "{category_instructions}"
    "Respond only with JSON matching the requested schema."
)



def _category_instructions(categories, judging_from: str = 'the logo itself') -> str:
    guide = '\n'.join(f"- {slug}: {examples}" for slug, examples in categories)
    return (
        "Set 'mascot_category' to the one category below that fits the mascot best, "
        f"judging from {judging_from} (e.g. a crane drawn as a bird is 'bird', a crane "
        "drawn as a machine is 'object'), or to an empty string when 'mascot' is empty:\n"
        f"{guide}\n"
    )


def normalize_mascot(mascot) -> str:
    """Lower-case, single-spaced mascot name with aliases applied ('' for no mascot)."""
    mascot = ' '.join(str(mascot or '').lower().split()).strip('.')
    if mascot in _NO_MASCOT:
        return ''
    return MASCOT_ALIASES.get(mascot, mascot)


def normalize_mascot_category(category, mascot: str, slugs) -> str:
    """A slug from `slugs`, or '' when unknown or when there is no mascot."""
    if mascot == MASCOT_WORDMARK:
        # A text-only logo is always in the wordmark category, whatever the model picked
        return MASCOT_WORDMARK if MASCOT_WORDMARK in slugs else ''
    category = str(category or '').strip().lower().replace(' ', '-')
    if not mascot or category not in slugs:
        return ''
    return category


def _parse_json_response(resp, model: str) -> dict:
    content = resp.message.content or ''
    # Remove <think> blocks that some models (e.g. qwen) emit
    content = re.sub(r'<think>.*?</think>', '', content, flags=re.DOTALL).strip()
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        raise ValueError(f"Unexpected logo description response from {model!r}: {content!r}")


def _image_png_bytes(path: str, max_size: int = 512) -> bytes:
    img = load_image(path)
    img.thumbnail((max_size, max_size))
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return buf.getvalue()


def describe_logo(path: str, *, model: str, name: str = '', categories=None,
                  temperature: float = 0.2) -> dict:
    """
    Use a local vision-capable Ollama model to describe a logo image.

    Args:
        path: Path to the logo file (SVGs are rasterized first).
        model: Ollama model name; must accept images.
        name: Optional system/organization name to give the model context.
        categories: [(slug, examples)] of mascot categories
            (default: load_mascot_categories()).

    Returns:
        {'description': str, 'mascot': str, 'mascot_category': str} where
        mascot is the main pictured object as a lower-case noun (e.g.
        'elephant', 'feather', 'database'), or 'wordmark' when the logo is
        only text, and mascot_category is a category slug (or '').
    """
    if categories is None:
        categories = load_mascot_categories()
    slugs = [slug for slug, _ in categories]
    prompt = LOGO_DESCRIPTION_PROMPT.format(
        name=f" called '{name}'" if name else '',
        category_instructions=_category_instructions(categories) if categories else '',
    )
    resp = chat(
        model,
        messages=[{'role': 'user', 'content': prompt, 'images': [_image_png_bytes(path)]}],
        format=logo_description_schema(slugs),
        options={'temperature': temperature},
    )
    data = _parse_json_response(resp, model)

    description = str(data.get('description') or '').strip()
    mascot = normalize_mascot(data.get('mascot'))
    category = normalize_mascot_category(data.get('mascot_category'), mascot, slugs)
    LOG.debug("describe_logo(%s) -> mascot=%r category=%r description=%r",
              path, mascot, category, description)
    return {'description': description, 'mascot': mascot, 'mascot_category': category}


def categorize_mascot(mascot: str, description: str = '', *, model: str, categories=None,
                      temperature: float = 0.0) -> str:
    """
    Classify an already-extracted mascot into one of the mascot categories
    (default: load_mascot_categories()) using a text-only Ollama call (no
    image), for backfilling existing logos. The logo description is included
    so ambiguous names (e.g. 'crane', 'kiwi', 'cloud') are resolved from context.
    """
    mascot = normalize_mascot(mascot)
    if categories is None:
        categories = load_mascot_categories()
    if not mascot or not categories:
        return ''
    slugs = [slug for slug, _ in categories]
    if mascot == MASCOT_WORDMARK:
        # No need to ask the model: a text-only logo is always in the wordmark category
        return normalize_mascot_category('', mascot, slugs)
    prompt = (
        f"A database system's logo has this mascot (the main object pictured): \"{mascot}\".\n"
        + (f"The logo is described as: {description.strip()}\n" if description and description.strip() else '')
        + _category_instructions(categories, judging_from='the description')
        + "Respond only with JSON matching the requested schema."
    )
    resp = chat(
        model,
        messages=[{'role': 'user', 'content': prompt}],
        format={
            'type': 'object',
            'properties': {'mascot_category': {'type': 'string', 'enum': slugs}},
            'required': ['mascot_category'],
        },
        options={'temperature': temperature},
    )
    data = _parse_json_response(resp, model)
    category = normalize_mascot_category(data.get('mascot_category'), mascot, slugs)
    LOG.debug("categorize_mascot(%r) -> %r", mascot, category)
    return category

