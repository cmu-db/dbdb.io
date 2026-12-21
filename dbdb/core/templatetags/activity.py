"""Template tags for git activity: the level label, the factbox sparkline, and ordinals."""
from django import template

from dbdb.core.utils.repositories import activity as activity_utils

register = template.Library()

# Sparkline geometry (SVG user units = px): one bar per week
SPARK_BAR = 2
SPARK_GAP = 1
SPARK_HEIGHT = 16


@register.filter
def ordinal(value):
    """84 → '84th', 1 → '1st', 12 → '12th'. Non-numbers pass through unchanged."""
    try:
        return activity_utils.ordinal(int(value))
    except (TypeError, ValueError):
        return value


@register.inclusion_tag('components/_activity_level.html')
def activity_level(repo_info, title='', url=''):
    """Colored High/Medium/Low/Inactive label with *title* as its tooltip, linked to *url* if given.

    Used in the system factbox, the activity page summary, and the browse column.
    Renders nothing for an unclassified repo.
    """
    level = getattr(repo_info, 'activity_level', None) if repo_info else None
    if level is None:
        return {'level': None}
    Level = repo_info.ActivityLevel
    return {
        'level': Level(level).label,
        'slug': Level(level).name.lower(),
        'title': title,
        'url': url,
    }


@register.inclusion_tag('components/_activity_sparkline.html')
def activity_sparkline(weeks, url=''):
    """Inline SVG bar sparkline of [(week, commits), …], oldest first; no JS needed.

    Bars are scaled to the busiest week; any week with commits gets at least a
    1px bar so sparse activity is still visible.
    """
    weeks = list(weeks or [])
    peak = max((c for _, c in weeks), default=0)
    step = SPARK_BAR + SPARK_GAP
    bars = []
    for i, (week, commits) in enumerate(weeks):
        height = max(1, round(commits / peak * SPARK_HEIGHT)) if commits and peak else 0
        bars.append({
            'x': i * step,
            'y': SPARK_HEIGHT - height,
            'height': height,
            'week': week,
            'commits': commits,
        })
    total = sum(c for _, c in weeks)
    return {
        'bars': bars,
        'width': max(0, len(weeks) * step - SPARK_GAP),
        'height': SPARK_HEIGHT,
        'bar_width': SPARK_BAR,
        'weeks': len(weeks),
        'total': total,
        'url': url,
    }
