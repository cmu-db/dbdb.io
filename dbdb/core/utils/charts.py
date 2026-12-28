"""Chart specs for templates/components/_chart.html and static/core/js/charts.js.

Every chart on the site goes through build_chart() so it looks the same:
Python decides the data and which palette slot each series uses, while
charts.js owns all colors, fonts and styling (taken from the site's CSS
variables). Pages never pass colors.

    chart = build_chart('commits', 'bar', 'Commits per week', weeks,
                        [Series('Commits', commits), Series('Authors', authors, kind='line')],
                        x_format='week')
    {% include "components/_chart.html" with chart=chart %}

A page that renders charts must also include components/_chart_scripts.html
in its {% block charts %} so Chart.js is only loaded where it is used.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

KINDS = ('bar', 'line', 'hbar')          # hbar = horizontal bars (leaderboards)
X_FORMATS = ('week', 'date', 'text')     # how charts.js labels the x axis and tooltips
PALETTE_SLOTS = 5                        # --chart-1 … --chart-5 in style.css


@dataclass
class Series:
    label: str
    data: list
    kind: str | None = None   # overrides the chart kind for this series (e.g. a line over bars)
    slot: int | None = None   # palette slot 1-5; defaults to the series' position
    axis: str = 'y'           # 'y' or 'y2' (a second axis on the right)


def _label(value) -> str:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def _number(value):
    if value is None:
        return None
    return round(value, 2) if isinstance(value, float) else value


def build_chart(chart_id: str, kind: str, title: str, labels, series: list[Series], *,
                x_format: str = 'text', x_label: str = '', y_label: str = '', y2_label: str = '',
                stacked: bool = False) -> dict:
    """Context for components/_chart.html: the JSON config plus rows for the hidden table."""
    if kind not in KINDS:
        raise ValueError(f"Unknown chart kind {kind!r}; expected one of {KINDS}")
    if x_format not in X_FORMATS:
        raise ValueError(f"Unknown x_format {x_format!r}; expected one of {X_FORMATS}")
    labels = [_label(v) for v in labels]
    config_series = []
    for i, s in enumerate(series):
        if len(s.data) != len(labels):
            raise ValueError(f"Series {s.label!r} has {len(s.data)} values for {len(labels)} labels")
        config_series.append({
            'label': s.label,
            'data': [_number(v) for v in s.data],
            'kind': s.kind or ('bar' if kind == 'hbar' else kind),
            'slot': s.slot or (i % PALETTE_SLOTS) + 1,
            'axis': s.axis,
        })
    return {
        'id': chart_id,
        'data_id': f'chart-{chart_id}-data',
        'title': title,
        # Nothing to draw (no points, or only zeros/blanks): pages show "No Activity" instead
        'empty': not any(v for series in config_series for v in series['data']),
        'x_label': x_label or title,
        'series': config_series,
        'rows': [(label, [s['data'][i] for s in config_series]) for i, label in enumerate(labels)],
        'config': {
            'kind': kind,
            'title': title,
            'labels': labels,
            'series': config_series,
            'xFormat': x_format,
            'yLabel': y_label,
            'y2Label': y2_label,
            'stacked': stacked,
        },
    }
