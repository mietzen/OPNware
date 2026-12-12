{#
 # Copyright (C) 2026 Nils Stein
 # All rights reserved.
 #
 # OPNware os-speedtest — Monitor (graph + table)
 #}
<script src="{{ cache_safe('/ui/js/moment-with-locales.min.js') }}"></script>
<script src="{{ cache_safe('/ui/js/chart.umd.min.js') }}"></script>
<script src="{{ cache_safe('/ui/js/chartjs-adapter-moment.min.js') }}"></script>
<style>
    .st-toolbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: flex-end; margin-bottom: 12px; }
    .st-field { display: flex; flex-direction: column; gap: 3px; min-width: 130px; }
    .st-field label { font-size: 11px; font-weight: 600; margin: 0; opacity: 0.8; text-transform: uppercase; }
    .st-status { margin-left: auto; font-size: 12px; opacity: 0.85; align-self: center; }
    .st-chart-wrap { position: relative; height: 420px; }
    .st-table-wrap { overflow-x: auto; border: 1px solid var(--bs-border-color, #ddd); border-radius: 3px; }
    #st-table { margin-bottom: 0; table-layout: fixed; width: 100%; font-family: monospace; font-size: 12px; }
    #st-table th { position: relative; user-select: none; white-space: nowrap; cursor: pointer; }
    #st-table th:hover { background: rgba(100, 150, 255, 0.12); }
    #st-table td { vertical-align: top; word-break: break-word; padding: 5px 7px; }
    .st-col-resizer { position: absolute; top: 0; right: 0; width: 5px; height: 100%; cursor: col-resize; }
    .st-col-resizer:hover { background: rgba(100, 150, 255, 0.45); }
    .st-toolbar .form-control,
    .st-toolbar .btn { height: 28px; padding: 3px 8px; font-size: 12px; line-height: 1.4; }
    select.form-control { height: 28px !important; padding: 0 24px 0 8px !important; font-size: 12px !important; line-height: 26px !important; }
</style>

<script>
    $(document).ready(function () {
        const POLL_MS = 60000;
        const RANGE_SECS = { '1h': 3600, '6h': 21600, '24h': 86400, '7d': 604800, '30d': 2592000, 'all': 0 };

        let chart = null;
        let lastRows = [];
        let sortKey = 'ts';
        let sortDir = -1; // -1 desc, +1 asc
        let pollTimer = null;

        const COLUMNS = [
            { key: 'ts_iso',          label: '{{ lang._("Time") }}',          width: '170px', num: false },
            { key: 'download_mbps',   label: '{{ lang._("Download Mbps") }}', width: '110px', num: true },
            { key: 'upload_mbps',     label: '{{ lang._("Upload Mbps") }}',   width: '100px', num: true },
            { key: 'latency_ms',      label: '{{ lang._("Latency ms") }}',    width: '90px',  num: true },
            { key: 'jitter_ms',       label: '{{ lang._("Jitter ms") }}',     width: '90px',  num: true },
            { key: 'packet_loss_pct', label: '{{ lang._("Pkt loss %") }}',   width: '90px',  num: true },
            { key: 'ping_avg_ms',     label: '{{ lang._("Ping ms") }}',       width: '80px',  num: true },
            { key: 'ping_loss_pct',   label: '{{ lang._("Ping loss %") }}',   width: '90px',  num: true },
            { key: 'server_name',     label: '{{ lang._("Server") }}',        width: '160px', num: false },
            { key: 'isp',             label: '{{ lang._("ISP") }}',           width: '140px', num: false },
            { key: 'duration_ms',     label: '{{ lang._("Duration s") }}',    width: '90px',  num: true, div: 1000 }
        ];

        function escHtml(val) {
            return $('<div>').text(val === null || val === undefined ? '' : String(val)).html();
        }

        function fmt(val, digits) {
            if (val === null || val === undefined || isNaN(val)) {
                return '–';
            }
            return Number(val).toFixed(digits === undefined ? 2 : digits);
        }

        function rangeBounds() {
            const preset = $('#st-range').val() || '24h';
            const secs = RANGE_SECS[preset];
            const now = Math.floor(Date.now() / 1000);
            if (!secs) {
                return { since: 0, until: 0 };
            }
            return { since: now - secs, until: 0 };
        }

        function updateChart(rows) {
            const pts = rows.map(function (r) {
                return { x: (r.ts || 0) * 1000, y: r };
            });
            const mk = function (key) {
                return pts.map(function (p) { return { x: p.x, y: p.y[key] }; });
            };
            const data = {
                datasets: [
                    { label: '{{ lang._("Download (Mbps)") }}', data: mk('download_mbps'), borderColor: '#3b9e4d', backgroundColor: 'rgba(59,158,77,0.15)', yAxisID: 'y', tension: 0.25, pointRadius: 2, borderWidth: 2 },
                    { label: '{{ lang._("Upload (Mbps)") }}',   data: mk('upload_mbps'),   borderColor: '#3b82c4', backgroundColor: 'rgba(59,130,196,0.15)', yAxisID: 'y', tension: 0.25, pointRadius: 2, borderWidth: 2 },
                    { label: '{{ lang._("Latency (ms)") }}',    data: mk('latency_ms'),    borderColor: '#e08e0b', backgroundColor: 'rgba(224,142,11,0.12)', yAxisID: 'y1', tension: 0.25, pointRadius: 2, borderWidth: 2 },
                    { label: '{{ lang._("Ping avg (ms)") }}',   data: mk('ping_avg_ms'),   borderColor: '#b48ae0', backgroundColor: 'rgba(180,138,224,0.10)', yAxisID: 'y1', tension: 0.25, pointRadius: 2, borderWidth: 1.5, borderDash: [6, 4] },
                    { label: '{{ lang._("Packet loss (%)") }}', data: mk('packet_loss_pct'), borderColor: '#d9534f', backgroundColor: 'rgba(217,83,79,0.12)', yAxisID: 'y2', tension: 0.25, pointRadius: 2, borderWidth: 2 },
                    { label: '{{ lang._("Ping loss (%)") }}',   data: mk('ping_loss_pct'), borderColor: '#e06c9f', backgroundColor: 'rgba(224,108,159,0.10)', yAxisID: 'y2', tension: 0.25, pointRadius: 2, borderWidth: 1.5, borderDash: [6, 4] }
                ]
            };
            const options = {
                responsive: true,
                maintainAspectRatio: false,
                interaction: { mode: 'index', intersect: false },
                plugins: {
                    legend: { display: true, position: 'top' },
                    tooltip: {
                        callbacks: {
                            title: function (items) {
                                return items.length ? moment(items[0].parsed.x).format('YYYY-MM-DD HH:mm:ss') : '';
                            },
                            label: function (item) {
                                const v = item.parsed.y;
                                return item.dataset.label + ': ' + (v === null || v === undefined ? '–' : Number(v).toFixed(2));
                            }
                        }
                    }
                },
                scales: {
                    x: {
                        type: 'time',
                        time: { tooltipFormat: 'YYYY-MM-DD HH:mm:ss' }
                    },
                    y: {
                        type: 'linear',
                        position: 'left',
                        title: { display: true, text: '{{ lang._("Mbps") }}' }
                    },
                    y1: {
                        type: 'linear',
                        position: 'right',
                        title: { display: true, text: '{{ lang._("ms") }}' },
                        grid: { drawOnChartArea: false }
                    },
                    y2: {
                        type: 'linear',
                        position: 'right',
                        offset: true,
                        title: { display: true, text: '{{ lang._("% loss") }}' },
                        grid: { drawOnChartArea: false }
                    }
                }
            };
            if (chart) {
                chart.data = data;
                chart.options = options;
                chart.update();
            } else {
                chart = new Chart($('#speed-chart').get(0).getContext('2d'), { type: 'line', data: data, options: options });
            }
        }

        function sortedRows() {
            const rows = lastRows.slice();
            rows.sort(function (a, b) {
                let va = a[sortKey];
                let vb = b[sortKey];
                if (sortKey === 'duration_ms') { va = (va || 0) / 1000; vb = (vb || 0) / 1000; }
                if (va === null || va === undefined) { va = sortDir > 0 ? Infinity : -Infinity; }
                if (vb === null || vb === undefined) { vb = sortDir > 0 ? Infinity : -Infinity; }
                if (typeof va === 'string') { return sortDir * va.localeCompare(vb); }
                return sortDir * (va - vb);
            });
            return rows;
        }

        function renderTable() {
            const rows = sortedRows();
            $('#st-table th').each(function () {
                const key = $(this).data('key');
                const icon = $(this).find('.st-sort-icon');
                if (icon.length) {
                    icon.attr('class', 'fa st-sort-icon ' + (key === sortKey ? (sortDir > 0 ? 'fa-sort-amount-asc' : 'fa-sort-amount-desc') : 'fa-sort'));
                }
            });
            if (!rows.length) {
                $('#st-tbody').html('<tr><td colspan="' + COLUMNS.length + '" class="text-center text-muted" style="padding: 18px;">{{ lang._("No measurements yet. Run a test now or wait for the next scheduled run.") }}</td></tr>');
                return;
            }
            let html = '';
            for (let i = 0; i < rows.length; i++) {
                const r = rows[i];
                html += '<tr>';
                for (let c = 0; c < COLUMNS.length; c++) {
                    const col = COLUMNS[c];
                    let v = r[col.key];
                    if (col.key === 'server_name') {
                        v = (r.server_name || '?') + (r.server_id ? ' (' + r.server_id + ')' : '');
                        html += '<td>' + escHtml(v) + '</td>';
                    } else if (col.num) {
                        v = (v === null || v === undefined) ? null : v / (col.div || 1);
                        html += '<td style="text-align:right;">' + escHtml(fmt(v)) + '</td>';
                    } else {
                        html += '<td>' + escHtml(v) + '</td>';
                    }
                }
                html += '</tr>';
            }
            $('#st-tbody').html(html);
        }

        function loadMetrics() {
            const bounds = rangeBounds();
            $.getJSON('/api/speedtest/metrics/query', {
                since: bounds.since,
                until: bounds.until,
                limit: 5000,
                offset: 0,
                order: 'asc'
            }, function (data) {
                if (!data || data.status !== 'ok') {
                    $('#st-status').text((data && data.message) || '{{ lang._("Query failed") }}');
                    return;
                }
                lastRows = data.rows || [];
                updateChart(lastRows);
                renderTable();
                $('#st-status').text(lastRows.length + ' / ' + (data.total || 0) + ' {{ lang._("measurements") }}');
            }).fail(function () {
                $('#st-status').text('{{ lang._("Query request failed") }}');
            });
        }

        function updateServiceStatus() {
            $.getJSON('/api/speedtest/service/status', function (svc) {
                if (!svc) { return; }
                const running = svc.status === 'running';
                const badge = running
                    ? '<span class="label label-success">{{ lang._("running") }}</span>'
                    : '<span class="label label-default">{{ lang._("stopped") }}</span>';
                $('#st-service-badge').html(badge);
            });
            $.getJSON('/api/speedtest/metrics/stats', function (st) {
                if (!st || st.status !== 'ok') { return; }
                const b = st.binary;
                if (b && b.kind) {
                    $('#st-binary').text(b.kind + (b.version ? ' ' + b.version : '') + ' (' + (b.path || '') + ')');
                } else {
                    $('#st-binary').text('{{ lang._("binary not detected") }}');
                }
                $('#st-schedule').text('cron: ' + (st.schedule || '?'));
            });
        }

        // Build the table head (sortable + resizable)
        (function buildHead() {
            let html = '<tr>';
            for (let c = 0; c < COLUMNS.length; c++) {
                const col = COLUMNS[c];
                html += '<th data-key="' + col.key + '" style="width:' + col.width + ';">' + escHtml(col.label) + ' <i class="fa fa-sort st-sort-icon"></i></th>';
            }
            html += '</tr>';
            $('#st-thead-row').html(html);
        })();

        $('#st-thead-row').on('click', 'th', function (e) {
            if ($(e.target).hasClass('st-col-resizer')) { return; }
            const key = $(this).data('key');
            if (!key) { return; }
            if (sortKey === key) {
                sortDir = -sortDir;
            } else {
                sortKey = key;
                sortDir = (key === 'ts' || key === 'ts_iso') ? -1 : 1;
            }
            renderTable();
        });

        function initResizers() {
            $('#st-table th').each(function () {
                const $th = $(this);
                const $resizer = $('<div class="st-col-resizer"></div>');
                $th.append($resizer);
                $resizer.on('mousedown', function (e) {
                    e.preventDefault();
                    e.stopPropagation();
                    const startX = e.pageX;
                    const startW = $th.width();
                    $(document).on('mousemove.stresize', function (ev) {
                        $th.width(Math.max(55, startW + (ev.pageX - startX)));
                    });
                    $(document).on('mouseup.stresize', function () {
                        $(document).off('.stresize');
                    });
                });
            });
        }

        $('#st-range').on('change', loadMetrics);
        $('#st-refresh-btn').on('click', function () {
            loadMetrics();
            updateServiceStatus();
        });

        $('#st-test-btn').on('click', function () {
            const $btn = $(this).prop('disabled', true);
            $('#st-test-msg').text('{{ lang._("Running speedtest...") }}').removeClass('text-success text-danger');
            $.post('/api/speedtest/service/test', {}, function (res) {
                $btn.prop('disabled', false);
                if (res && res.status === 'ok') {
                    $('#st-test-msg').addClass('text-success').text(res.message || '{{ lang._("Test completed") }}');
                } else {
                    $('#st-test-msg').addClass('text-danger').text((res && res.message) || '{{ lang._("Test failed") }}');
                }
                loadMetrics();
                updateServiceStatus();
            }).fail(function () {
                $btn.prop('disabled', false);
                $('#st-test-msg').addClass('text-danger').text('{{ lang._("Request failed") }}');
            });
        });

        initResizers();
        loadMetrics();
        updateServiceStatus();
        pollTimer = setInterval(function () {
            loadMetrics();
            updateServiceStatus();
        }, POLL_MS);
    });
</script>

<div class="content-box">
    <div class="st-toolbar">
        <div class="st-field">
            <label for="st-range">{{ lang._('Time Range') }}</label>
            <select id="st-range" class="form-control selectpicker">
                <option value="1h">1 {{ lang._('hour') }}</option>
                <option value="6h">6 {{ lang._('hours') }}</option>
                <option value="24h" selected>24 {{ lang._('hours') }}</option>
                <option value="7d">7 {{ lang._('days') }}</option>
                <option value="30d">30 {{ lang._('days') }}</option>
                <option value="all">{{ lang._('All') }}</option>
            </select>
        </div>
        <button type="button" class="btn btn-default" id="st-refresh-btn"><i class="fa fa-refresh"></i> {{ lang._('Refresh') }}</button>
        <button type="button" class="btn btn-primary" id="st-test-btn"><i class="fa fa-play"></i> {{ lang._('Run test now') }}</button>
        <span id="st-test-msg" style="font-weight: bold;"></span>
        <div class="st-status">
            <span id="st-service-badge"><i class="fa fa-spinner fa-pulse"></i></span>
            <span id="st-status"></span>
            <span id="st-schedule" class="text-muted"></span>
            <span id="st-binary" class="text-muted"></span>
        </div>
    </div>
    <div class="st-chart-wrap">
        <canvas id="speed-chart"></canvas>
    </div>
</div>

<div class="content-box">
    <div class="st-table-wrap">
        <table class="table table-striped table-condensed" id="st-table">
            <thead id="st-thead-row"></thead>
            <tbody id="st-tbody"></tbody>
        </table>
    </div>
</div>
