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
    var monthFormat = new Intl.DateTimeFormat(undefined, { month: 'short', year: 'numeric', timeZone: 'UTC' });
    var dayFormat = new Intl.DateTimeFormat(undefined, { weekday: 'short', month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' });

    function cssVar(name) {
        return getComputedStyle(root).getPropertyValue(name).trim();
    }

    function palette() {
        return {
            slots: [1, 2, 3, 4].map(function (i) { return cssVar('--chart-' + i); }),
            grid: cssVar('--chart-grid'),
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
        o.plugins.legend.labels.font = { family: p.sans };
        Object.assign(o.plugins.tooltip, {
            backgroundColor: p.surface, borderColor: p.border, borderWidth: 1,
            titleColor: p.text, bodyColor: p.text, cornerRadius: 0,
            titleFont: { family: p.sans, weight: '600' }, bodyFont: { family: p.mono }
        });
        Object.keys(o.scales).forEach(function (key) {
            var scale = o.scales[key];
            scale.grid.color = p.grid;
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

        scales[labelAxis] = {
            stacked: spec.stacked,
            grid: { display: false },
            ticks: {
                autoSkip: true, maxRotation: 0, autoSkipPadding: 16,
                callback: function (value) { return formatLabel(this.getLabelForValue(value), spec.xFormat, false); }
            }
        };
        // Bars must start at zero; lines (e.g. star counts) zoom in on their range
        var fromZero = spec.kind !== 'line';
        scales[valueAxis] = {
            stacked: spec.stacked, beginAtZero: fromZero, grid: {},
            ticks: { precision: 0, callback: formatNumber },
            title: { display: !!spec.yLabel, text: spec.yLabel }
        };
        if (hasY2) {
            scales.y2 = {
                position: 'right', beginAtZero: fromZero, grid: { display: false },
                ticks: { precision: 0, callback: formatNumber },
                title: { display: !!spec.y2Label, text: spec.y2Label }
            };
        }

        return {
            type: horizontal ? 'bar' : spec.kind,
            plugins: [watermark],
            data: {
                labels: spec.labels,
                datasets: spec.series.map(function (s) {
                    return {
                        type: s.kind, label: s.label, data: s.data,
                        yAxisID: horizontal ? undefined : s.axis,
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
                    legend: { display: spec.series.length >= 2, position: 'bottom', labels: { boxWidth: 12, boxHeight: 12 } },
                    tooltip: {
                        callbacks: {
                            title: function (items) {
                                return items.length ? formatLabel(items[0].label, spec.xFormat, true) : '';
                            },
                            label: function (item) {
                                return ' ' + item.dataset.label + ': ' + formatNumber(item.raw);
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
