/*
 * Site-wide chart theme and helpers for Chart.js.
 *
 * Every chart on dbdb.io is drawn here so they all look the same. Colors come
 * only from the --chart-* CSS variables in static/core/css/style.css, which
 * point at the site palette (--accent, --ink-soft, --ok, --warn, ...), and are
 * re-read when the light/dark theme toggles. Pages never pass colors: a series
 * names a palette slot (1-4) and this file decides what that slot looks like.
 *
 * Charts are declared in HTML by templates/components/_chart.html:
 *   <canvas data-dbdb-chart="ID"> + <script type="application/json" id="ID">
 * built by dbdb.core.utils.charts.build_chart(). They render on page load.
 * Helpers for drawing from other scripts: window.dbdbCharts.bar / line / horizontalBar.
 * Every chart carries a faint dbdb.io logo watermark behind its data.
 */
(function () {
    'use strict';

    if (typeof Chart === 'undefined') {
        return;
    }

    var charts = [];
    var root = document.documentElement;
    var numberFormat = new Intl.NumberFormat();
    var monthFormat = new Intl.DateTimeFormat(undefined, { month: 'short', timeZone: 'UTC' });
    var DAY_MS = 24 * 60 * 60 * 1000;
    var dayFormat = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' });

    function cssVar(name) {
        return getComputedStyle(root).getPropertyValue(name).trim();
    }

    function palette() {
        return {
            slots: [1, 2, 3, 4, 5].map(function (i) { return cssVar('--chart-' + i); }),
            grid: cssVar('--chart-grid'),
            divider: cssVar('--chart-divider'),
            axis: cssVar('--chart-axis'),
            text: cssVar('--chart-text'),
            surface: cssVar('--chart-surface'),
            border: cssVar('--rule'),
            sans: cssVar('--sans'),
            mono: cssVar('--mono')
        };
    }

    function parseDate(label) {
        // 'YYYY-MM-DD' (or a full ISO timestamp) as UTC
        var d = new Date(label.length === 10 ? label + 'T00:00:00Z' : label);
        return isNaN(d) ? null : d;
    }

    // Month axis for week/date charts: each month is labeled once, at its first
    // point, with a gridline marking where it starts. A week belongs to the month
    // holding its Wednesday (most of its days), so weeks that straddle two
    // months land sensibly. How many labels fit depends on the chart's width
    // (recomputed on resize), so narrow screens thin out to every 3rd/6th month
    // and then to years.
    var LABEL_PX = 64;                        // room for one label, e.g. "Jan 2026"
    var MONTH_STEPS = [1, 3, 6, 12, 24, 60];  // months between labels

    function monthAxis(labels, xFormat, plotWidth) {
        var months = labels.map(function (label) {
            var d = parseDate(label);
            if (!d) {
                return null;
            }
            if (xFormat === 'week') {
                d = new Date(d.getTime() + 3 * DAY_MS);
            }
            return d;
        });
        var starts = [];
        months.forEach(function (d, i) {
            var prev = i ? months[i - 1] : null;
            if (d && (!prev || d.getUTCMonth() !== prev.getUTCMonth() || d.getUTCFullYear() !== prev.getUTCFullYear())) {
                starts.push(i);
            }
        });
        var maxLabels = Math.max(1, Math.floor(plotWidth / LABEL_PX));
        var pxPerPoint = plotWidth / Math.max(1, labels.length);
        var shown = [];
        var step = 1;
        for (var s = 0; s < MONTH_STEPS.length; s++) {
            step = MONTH_STEPS[s];
            shown = starts.filter(function (i) {
                var d = months[i];
                return step < 12 ? d.getUTCMonth() % step === 0
                                 : d.getUTCMonth() === 0 && d.getUTCFullYear() % (step / 12) === 0;
            });
            // A partial first month (e.g. one week of December) has no room for
            // its label before the next one, so leave it unlabeled
            if (shown.length > 1 && (shown[1] - shown[0]) * pxPerPoint < LABEL_PX) {
                shown.shift();
            }
            if (shown.length <= maxLabels) {
                break;
            }
        }
        var text = {};
        var lines = {};
        shown.forEach(function (i, n) {
            var d = months[i];
            var m = d.getUTCMonth();
            lines[i] = true;
            if (step >= 12) {
                text[i] = String(d.getUTCFullYear());
            } else {
                // The year goes on January and on the first label
                text[i] = monthFormat.format(d) + (m === 0 || n === 0 ? ' ' + d.getUTCFullYear() : '');
            }
        });
        return { text: text, lines: lines };
    }

    function formatLabel(label, xFormat, long) {
        if (xFormat === 'week' || xFormat === 'date') {
            var d = parseDate(label);
            if (d) {
                if (!long) {
                    return monthFormat.format(d);
                }
                return (xFormat === 'week' ? 'Week of ' : '') + dayFormat.format(d);
            }
        }
        return label;
    }

    function formatNumber(value) {
        return value === null || value === undefined ? '' : numberFormat.format(value);
    }

    // Value-axis ticks: once the axis reaches 10,000, abbreviate every tick
    // with K/M/B (52,800 → 52.8K), using just enough decimals to tell the
    // ticks apart. Tooltips keep the full number.
    var ABBREVIATE_FROM = 10000;
    var UNITS = [[1e9, 'B'], [1e6, 'M'], [1e3, 'K']];

    function formatTick(value, index, ticks) {
        var top = Math.max.apply(null, ticks.map(function (t) { return Math.abs(t.value); }));
        if (top < ABBREVIATE_FROM) {
            return formatNumber(value);
        }
        var unit = UNITS.filter(function (u) { return top >= u[0]; })[0];
        var stepSize = ticks.length > 1 ? Math.abs(ticks[1].value - ticks[0].value) : unit[0];
        var digits = Math.min(3, Math.max(0, Math.ceil(Math.log10(unit[0] / stepSize) - 1e-9)));
        var format = new Intl.NumberFormat(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits });
        return value === 0 ? '0' : format.format(value / unit[0]) + unit[1];
    }

    // Recompute a chart's month labels for its current width (on every update,
    // including resizes). Bound to the spec because the first update runs
    // inside the Chart constructor.
    function monthLabels(spec) {
        return {
            id: 'dbdbMonthLabels',
            beforeUpdate: function (chart) {
                if (spec.$dated) {
                    // The value axes take some of the width; 85% is a close enough guess
                    spec.$months = monthAxis(spec.labels, spec.xFormat, chart.width * 0.85);
                }
            }
        };
    }

    // Watermark: the dbdb.io logo (static/core/images/watermark.svg, passed in by
    // _chart_scripts.html as data-watermark) drawn as a faint single-color
    // silhouette in --chart-text, so it follows the light/dark theme. It sits
    // centered in the plot area behind the data, so it never covers anything.
    // Falls back to the text "dbdb.io" until (or if) the image can't be loaded.
    var WATERMARK_ALPHA = 0.08;
    var watermarkUrl = document.currentScript && document.currentScript.dataset.watermark;
    var logo = null;
    var tinted = {};  // 'color|w|h' → offscreen canvas

    if (watermarkUrl) {
        logo = new Image();
        logo.onload = function () {
            charts.forEach(function (chart) { chart.draw(); });
        };
        logo.src = watermarkUrl;
    }

    function tintedLogo(color, w, h) {
        var key = color + '|' + w + '|' + h;
        if (!tinted[key]) {
            var canvas = document.createElement('canvas');
            canvas.width = w;
            canvas.height = h;
            var c = canvas.getContext('2d');
            c.drawImage(logo, 0, 0, w, h);
            c.globalCompositeOperation = 'source-in';  // keep the logo's shape, replace its colors
            c.fillStyle = color;
            c.fillRect(0, 0, w, h);
            tinted[key] = canvas;
        }
        return tinted[key];
    }

    var watermark = {
        id: 'dbdbWatermark',
        beforeDatasetsDraw: function (chart) {
            var area = chart.chartArea;
            var ctx = chart.ctx;
            var color = cssVar('--chart-text');
            var cx = (area.left + area.right) / 2;
            var cy = (area.top + area.bottom) / 2;
            ctx.save();
            ctx.globalAlpha = WATERMARK_ALPHA;
            if (logo && logo.complete && logo.naturalWidth) {
                // 70% of the plot height, but never wider than 40% of it
                var aspect = logo.naturalWidth / logo.naturalHeight;
                var h = area.height * 0.7;
                var w = Math.min(h * aspect, area.width * 0.4);
                h = w / aspect;
                var ratio = window.devicePixelRatio || 1;
                var image = tintedLogo(color, Math.round(w * ratio), Math.round(h * ratio));
                ctx.drawImage(image, cx - w / 2, cy - h / 2, w, h);
            } else {
                var size = Math.max(14, Math.min(area.height * 0.22, area.width * 0.12));
                ctx.fillStyle = color;
                ctx.font = '600 ' + size + 'px ' + cssVar('--serif');
                ctx.textAlign = 'center';
                ctx.textBaseline = 'middle';
                ctx.fillText('dbdb.io', cx, cy);
            }
            ctx.restore();
        }
    };

    function datasetStyle(series, p) {
        var color = p.slots[(series.slot - 1) % p.slots.length];
        if (series.kind === 'line') {
            return {
                borderColor: color, backgroundColor: color,
                borderWidth: 2, pointRadius: 0, pointHoverRadius: 3, tension: 0, fill: false
            };
        }
        return { backgroundColor: color, borderColor: color, borderWidth: 0, borderRadius: 0 };
    }

    function applyTheme(chart) {
        var p = palette();
        var spec = chart.$dbdb;
        var o = chart.options;
        chart.data.datasets.forEach(function (ds, i) {
            Object.assign(ds, datasetStyle(spec.series[i], p));
        });
        o.plugins.legend.labels.color = p.text;
        o.plugins.legend.labels.font = { family: p.sans, size: 14 };
        Object.assign(o.plugins.tooltip, {
            backgroundColor: p.surface, borderColor: p.border, borderWidth: 1,
            titleColor: p.text, bodyColor: p.text, cornerRadius: 0,
            titleFont: { family: p.sans, weight: '600' }, bodyFont: { family: p.mono },
            footerColor: p.text, footerFont: { family: p.mono, weight: '600' }
        });
        Object.keys(o.scales).forEach(function (key) {
            var scale = o.scales[key];
            scale.grid.color = p.grid;
            if (spec.$months && key === (spec.kind === 'hbar' ? 'y' : 'x')) {
                // Only at month starts (not the first point, which sits on the axis edge)
                scale.grid.color = function (ctx) {
                    return ctx.index > 0 && spec.$months.lines[ctx.index] ? p.divider : 'transparent';
                };
            }
            scale.border = { display: false };
            scale.ticks.color = p.axis;
            scale.ticks.font = { family: p.mono, size: 11 };
            if (scale.title) {
                scale.title.color = p.axis;
                scale.title.font = { family: p.sans };
            }
        });
    }

    function buildConfig(spec) {
        var horizontal = spec.kind === 'hbar';
        var hasY2 = spec.series.some(function (s) { return s.axis === 'y2'; });
        var valueAxis = horizontal ? 'x' : 'y';
        var labelAxis = horizontal ? 'y' : 'x';
        var scales = {};

        var dated = spec.xFormat === 'week' || spec.xFormat === 'date';
        spec.$dated = dated;
        // Placeholder until the monthLabels plugin knows the chart's width
        spec.$months = dated ? { text: {}, lines: {} } : null;
        scales[labelAxis] = {
            stacked: spec.stacked,
            // Dated axes draw one gridline per month start (colored in applyTheme)
            grid: { display: dated, drawTicks: dated, tickLength: 6 },
            ticks: dated ? {
                autoSkip: false, maxRotation: 0,
                callback: function (value, index) { return spec.$months.text[index] || ''; }
            } : {
                autoSkip: true, maxRotation: 0, autoSkipPadding: 16
            }
        };
        // Bars must start at zero; lines (e.g. star counts) zoom in on their range
        var fromZero = spec.kind !== 'line';
        scales[valueAxis] = {
            stacked: spec.stacked, beginAtZero: fromZero, grid: {},
            ticks: { precision: 0, callback: formatTick },
            title: { display: !!spec.yLabel, text: spec.yLabel }
        };
        if (hasY2) {
            scales.y2 = {
                position: 'right', beginAtZero: fromZero, grid: { display: false },
                ticks: { precision: 0, callback: formatTick },
                title: { display: !!spec.y2Label, text: spec.y2Label }
            };
        }

        return {
            type: horizontal ? 'bar' : spec.kind,
            plugins: [watermark, monthLabels(spec)],
            data: {
                labels: spec.labels,
                datasets: spec.series.map(function (s, i) {
                    return {
                        type: s.kind, label: s.label, data: s.data,
                        yAxisID: horizontal ? undefined : s.axis,
                        // In stacked charts only the bars stack; each line keeps its own values
                        stack: s.kind === 'line' ? 'line-' + i : 'bars',
                        // lines draw over bars
                        order: s.kind === 'line' ? 0 : 1
                    };
                })
            },
            options: {
                indexAxis: horizontal ? 'y' : 'x',
                responsive: true,
                maintainAspectRatio: false,
                animation: false,
                interaction: { mode: 'index', intersect: false },
                scales: scales,
                plugins: {
                    // Never fall back to Chart.js's own palette
                    colors: { enabled: false },
                    legend: {
                        display: spec.series.length >= 2, position: 'bottom',
                        labels: {
                            boxWidth: 12, boxHeight: 12,
                            // Series order, not draw order (which puts lines first)
                            sort: function (a, b) { return a.datasetIndex - b.datasetIndex; }
                        }
                    },
                    tooltip: {
                        callbacks: {
                            title: function (items) {
                                return items.length ? formatLabel(items[0].label, spec.xFormat, true) : '';
                            },
                            label: function (item) {
                                return ' ' + item.dataset.label + ': ' + formatNumber(item.raw);
                            },
                            // Stacked bars: their sum (lines are not part of it)
                            footer: function (items) {
                                if (!spec.stacked) {
                                    return '';
                                }
                                var bars = items.filter(function (item) { return spec.series[item.datasetIndex].kind !== 'line'; });
                                if (bars.length < 2) {
                                    return '';
                                }
                                return 'Total: ' + formatNumber(bars.reduce(function (sum, item) { return sum + (item.raw || 0); }, 0));
                            }
                        }
                    }
                }
            }
        };
    }

    function render(canvas, spec) {
        // Colors go in before the chart is created: Chart.js caches resolved
        // element options, so styling an existing chart needs a full update()
        var chart = { data: null, options: null, $dbdb: spec };
        var config = buildConfig(spec);
        chart.data = config.data;
        chart.options = config.options;
        applyTheme(chart);
        var created = new Chart(canvas, config);
        created.$dbdb = spec;
        charts.push(created);
        return created;
    }

    function helper(kind) {
        return function (canvas, spec) {
            return render(canvas, Object.assign({ xFormat: 'text', stacked: false }, spec, { kind: kind }));
        };
    }

    function renderAll() {
        document.querySelectorAll('canvas[data-dbdb-chart]').forEach(function (canvas) {
            var data = document.getElementById(canvas.dataset.dbdbChart);
            if (data) {
                render(canvas, JSON.parse(data.textContent));
            }
        });
    }

    // Recolor every chart when the light/dark toggle flips data-bs-theme
    new MutationObserver(function () {
        charts.forEach(function (chart) {
            applyTheme(chart);
            chart.update();
        });
    }).observe(root, { attributes: true, attributeFilter: ['data-bs-theme'] });

    window.dbdbCharts = {
        bar: helper('bar'),
        line: helper('line'),
        horizontalBar: helper('hbar'),
        render: render
    };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', renderAll);
    } else {
        renderAll();
    }
})();
