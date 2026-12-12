{#
 # Copyright (C) 2026 Nils Stein
 # All rights reserved.
 #
 # OPNware os-speedtest — Settings
 #}
<script src="{{ cache_safe('/ui/js/moment-with-locales.min.js') }}"></script>
<script>
    $(document).ready(function () {
        window.scrollTo(0, 0);

        function updateStatus() {
            $.getJSON('/api/speedtest/service/status', function (svc) {
                const running = svc && svc.status === 'running';
                const badge = running
                    ? '<span class="label label-success">{{ lang._("running") }}</span>'
                    : '<span class="label label-default">{{ lang._("stopped") }}</span>';
                $('#st-status-running').html(badge);
            });
            $.getJSON('/api/speedtest/metrics/stats', function (st) {
                if (st && st.status === 'ok') {
                    $('#st-status-db').text((st.total || 0) + ' {{ lang._("rows") }} (' + ((st.db_size_bytes || 0) / (1024 * 1024)).toFixed(2) + ' MB)');
                    $('#st-status-last').text(st.last_ts ? moment.unix(st.last_ts).format('YYYY-MM-DD HH:mm:ss') : '--');
                }
            });
        }

        mapDataToFormUI({'frm_general': '/api/speedtest/general/get'}).done(function () {
            updateServiceControlUI('speedtest');
            updateStatus();
            window.scrollTo(0, 0);
        });

        $('#btn_save').attr({
            'data-label': "{{ lang._('Apply') }}",
            'data-endpoint': '/api/speedtest/service/reconfigure',
            'data-service-widget': 'speedtest'
        }).SimpleActionButton({
            onPreAction: function () {
                const dfObj = new $.Deferred();
                saveFormToEndpoint(
                    '/api/speedtest/general/set',
                    'frm_general-settings',
                    function () {
                        dfObj.resolve();
                        setTimeout(updateStatus, 600);
                    },
                    true,
                    function () {
                        dfObj.reject();
                    }
                );
                return dfObj.promise();
            }
        });
    });
</script>

<!-- Live Status Card -->
<div class="content-box" style="margin-bottom: 20px;">
    <div class="table-responsive">
        <table class="table table-striped table-condensed">
            <thead>
                <tr><th colspan="2"><b>{{ lang._('Speedtest Service Status') }}</b></th></tr>
            </thead>
            <tbody>
                <tr><td style="width: 250px;">{{ lang._('Service Status') }}</td><td id="st-status-running"><i class="fa fa-spinner fa-pulse"></i></td></tr>
                <tr><td>{{ lang._('SQLite Database') }}</td><td id="st-status-db">--</td></tr>
                <tr><td>{{ lang._('Last Measurement') }}</td><td id="st-status-last">--</td></tr>
            </tbody>
        </table>
    </div>
</div>

<div class="content-box">
    {{ partial("layout_partials/base_form", ['fields': generalForm, 'id': 'frm_general-settings']) }}
    <div class="col-md-12">
        <hr/>
        <button class="btn btn-primary" id="btn_save" type="button"><b>{{ lang._('Apply') }}</b></button>
        <br/><br/>
    </div>
</div>
