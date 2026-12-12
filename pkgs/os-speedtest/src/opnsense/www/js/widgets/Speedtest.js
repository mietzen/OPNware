/*
 * Copyright (C) 2026 Nils Stein
 * All rights reserved.
 */

export default class Speedtest extends BaseTableWidget {
    constructor(config) {
        super(config);
    }

    getGridOptions() {
        return { sizeToContent: 480 };
    }

    getMarkup() {
        const $table = this.createTable('speedtestWidgetTable', {
            headerPosition: 'left'
        });
        // fixed layout + wrapping so the widget never overflows at any grid size
        const $c = $('<div id="speedtest-widget-container"></div>').append($table);
        $c.append(`<style>
            #speedtest-widget-container table { width: 100%; table-layout: fixed; }
            #speedtest-widget-container td { overflow-wrap: anywhere; }
            #speedtest-widget-container .st-row { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 6px; width: 100%; }
            #speedtest-widget-container .st-badges { display: inline-flex; flex-wrap: wrap; gap: 4px; }
            #speedtest-widget-container .label { white-space: nowrap; font-size: 11px; }
        </style>`);
        return $c;
    }

    esc(str) {
        if (!str && str !== 0) {
            return '';
        }
        return String(str)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;');
    }

    fmtNum(v, digits) {
        if (v === null || v === undefined || isNaN(v)) {
            return '–';
        }
        return Number(v).toFixed(digits === undefined ? 1 : digits);
    }

    async onWidgetTick() {
        const svc = await this.ajaxCall('/api/speedtest/service/status');
        const st = await this.ajaxCall('/api/speedtest/metrics/stats');
        if (!st || st.status !== 'ok') {
            return;
        }

        const sig = JSON.stringify([svc && svc.status, st]);
        if (!this.dataChanged('speedtest-widget-state', sig)) {
            return;
        }

        $('#speedtestWidgetTable').empty();
        const running = svc && svc.status === 'running';
        const statusBadge = running
            ? `<span class="label label-success">${this.translations.running || 'Running'}</span>`
            : `<span class="label label-default">${this.translations.stopped || 'Stopped'}</span>`;

        const title = this.translations.title || 'Speedtest';
        const summaryHeader = `
            <div class="st-row" style="justify-content:space-between;">
                <a href="/ui/speedtest/monitor" style="font-weight:bold;"><i class="fa fa-tachometer"></i> ${this.esc(title)}</a>
                ${statusBadge}
            </div>
        `;

        // Last measurement row
        const last = st.last || null;
        let lastRow;
        if (last) {
            const when = last.ts ? new Date(last.ts * 1000).toLocaleString() : (last.ts_iso || '--');
            lastRow = `
                <div class="st-row" style="font-size:12px; justify-content:space-between;">
                    <span>
                        <a href="/ui/speedtest/monitor"><i class="fa fa-clock-o"></i> ${this.esc(when)}</a>
                        <span class="text-muted">${this.esc(last.server_name || '')}${last.server_id ? ' (' + this.esc(last.server_id) + ')' : ''}</span>
                    </span>
                    <span class="st-badges">
                        <span class="label label-success" title="Download">▼ ${this.fmtNum(last.download_mbps)} Mbps</span>
                        <span class="label label-info" title="Upload">▲ ${this.fmtNum(last.upload_mbps)} Mbps</span>
                        <span class="label label-warning" title="Latency">${this.fmtNum(last.latency_ms)} ms</span>
                        <span class="label label-default" title="ICMP ping avg">ping ${this.fmtNum(last.ping_avg_ms)} ms</span>
                        <span class="label label-danger" title="Packet loss (ICMP ping)">loss ${this.fmtNum(last.ping_loss_pct, 1)}%</span>
                    </span>
                </div>
            `;
        } else {
            lastRow = `
                <div style="width:100%; font-size:12px;" class="text-muted">
                    <a href="/ui/speedtest/monitor"><i class="fa fa-clock-o"></i> No measurements yet</a>
                </div>
            `;
        }
        super.updateTable('speedtestWidgetTable', [[summaryHeader, lastRow]], 'summary');

        // 24h avg/max row from stats aggregates
        const aggRow = `
            <div class="st-row" style="font-size:12px; justify-content:space-between;">
                <span class="text-muted"><i class="fa fa-bar-chart"></i> 24h avg / max</span>
                <span class="st-badges">
                    <span title="Download avg / max (24h)">▼ ${this.fmtNum(st.avg_download_mbps_24h)} / ${this.fmtNum(st.max_download_mbps_24h)} Mbps</span>
                    &nbsp;
                    <span title="Upload avg / max (24h)">▲ ${this.fmtNum(st.avg_upload_mbps_24h)} / ${this.fmtNum(st.max_upload_mbps_24h)} Mbps</span>
                    &nbsp;
                    <span title="Latency avg / max (24h)">${this.fmtNum(st.avg_latency_ms_24h)} / ${this.fmtNum(st.max_latency_ms_24h)} ms</span>
                </span>
            </div>
        `;
        super.updateTable('speedtestWidgetTable', [[aggRow]], 'agg-24h');

        // Footer: schedule + binary
        const b = st.binary || {};
        const footerRow = `
            <div class="st-row text-muted" style="font-size:11px; justify-content:space-between;">
                <span><i class="fa fa-calendar"></i> cron: ${this.esc(st.schedule || '?')}</span>
                <span title="${this.esc((b.kind || '?') + (b.version ? ' ' + b.version : '') + (b.path ? ' (' + b.path + ')' : ''))}"><i class="fa fa-cog"></i> ${this.esc(b.kind || '?')}</span>
            </div>
        `;
        super.updateTable('speedtestWidgetTable', [[footerRow]], 'footer');
    }
}
