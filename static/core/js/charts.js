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
