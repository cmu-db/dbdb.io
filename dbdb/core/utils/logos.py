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


def load_image(path: str) -> Image.Image:
    """Open a logo (JPG, PNG, GIF, SVG, ...) as an RGB image.

    SVGs are rasterized with cairosvg; transparent areas are composited onto white.
    """
    if path.lower().endswith('.svg'):
        try:
            import cairosvg
        except ImportError:
            raise ImportError("cairosvg is required for SVG support. Install with: uv add cairosvg")
        try:
            png_data = cairosvg.svg2png(url=path)
        except ValueError:
            png_data = cairosvg.svg2png(url=path, output_width=200, output_height=200)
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
        tree = ET.parse(path)
        root = tree.getroot()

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

LOGO_DESCRIPTION_SCHEMA = {
    'type': 'object',
    'properties': {
        'description': {'type': 'string'},
        'mascot': {'type': 'string'},
    },
    'required': ['description', 'mascot'],
}

LOGO_DESCRIPTION_PROMPT = (
    "You are describing the logo of a database management system{name}.\n"
    "Describe what the logo looks like in one to three sentences: whether it is a "
    "wordmark, an icon/symbol, or both; the main shapes; the colors; and any text.\n"
    "Then identify the logo's mascot: the main object or figure pictured in the logo's "
    "icon/symbol, whatever it is. It may be an animal (e.g. an elephant, dolphin, seal, "
    "bird, or bee) or any other object (e.g. a feather, leaf, flame, cylinder, or key). "
    "Set 'mascot' to what it is as a short lower-case singular noun of one or two words, "
    "without colors or other adjectives (e.g. \"elephant\", \"feather\", \"leaf\", not "
    "\"blue feather\"). Name the specific kind of animal when it is one. Ignore letters "
    "and text, and generic shapes such as circles, squares, or abstract swirls. "
    "If the logo is only text or only generic shapes, set 'mascot' to an empty string.\n"
    "Respond only with JSON matching the requested schema."
)


def _image_png_bytes(path: str, max_size: int = 512) -> bytes:
    img = load_image(path)
    img.thumbnail((max_size, max_size))
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return buf.getvalue()


def describe_logo(path: str, *, model: str, name: str = '', temperature: float = 0.2) -> dict:
    """
    Use a local vision-capable Ollama model to describe a logo image.

    Args:
        path: Path to the logo file (SVGs are rasterized first).
        model: Ollama model name; must accept images.
        name: Optional system/organization name to give the model context.

    Returns:
        {'description': str, 'mascot': str} where mascot is the main pictured
        object as a lower-case noun (e.g. 'elephant', 'feather', 'leaf'), or ''
        when the logo is only text or generic shapes.
    """
    prompt = LOGO_DESCRIPTION_PROMPT.format(name=f" called '{name}'" if name else '')
    resp = chat(
        model,
        messages=[{'role': 'user', 'content': prompt, 'images': [_image_png_bytes(path)]}],
        format=LOGO_DESCRIPTION_SCHEMA,
        options={'temperature': temperature},
    )
    content = resp.message.content or ''
    # Remove <think> blocks that some models (e.g. qwen) emit
    content = re.sub(r'<think>.*?</think>', '', content, flags=re.DOTALL).strip()
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        raise ValueError(f"Unexpected logo description response from {model!r}: {content!r}")

    description = str(data.get('description') or '').strip()
    mascot = ' '.join(str(data.get('mascot') or '').lower().split()).strip('.')
    if mascot in ('none', 'no', 'n/a', 'null', 'false', 'text', 'wordmark'):
        mascot = ''
    LOG.debug("describe_logo(%s) -> mascot=%r description=%r", path, mascot, description)
    return {'description': description, 'mascot': mascot}
