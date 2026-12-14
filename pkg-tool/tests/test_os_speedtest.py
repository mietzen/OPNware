"""Unit and seam tests for os-speedtest plugin and backend core."""

import importlib.util
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

ROOT_DIR = Path(__file__).resolve().parents[2]
PKG_DIR = ROOT_DIR / "pkgs" / "os-speedtest"
SRC_DIR = PKG_DIR / "src"
SCRIPTS_DIR = SRC_DIR / "opnsense" / "scripts" / "OPNsense" / "Speedtest"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import speedtest_core as core  # noqa: E402


def _load_module(unique_name, path):
    """Load a script as a uniquely named module.

    test_os_logwatch.py imports its own bare `manage` module, so a plain
    `import manage` here would return the cached logwatch module when the full
    suite runs. Loading by file path under a unique name avoids the collision;
    manage.py's internal `import speedtest_core` still resolves to the same
    speedtest_core module object imported above, so monkeypatching core works.
    """
    spec = importlib.util.spec_from_file_location(unique_name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


st_manage = _load_module("os_speedtest_manage", SCRIPTS_DIR / "manage.py")  # noqa: E402

SAMPLE_V183 = json.dumps({
    "timestamp": "2026-07-14 10:15:30.123",
    "user_info": {
        "IP": "203.0.113.7",
        "Lat": 52.52,
        "Lon": 13.405,
        "Isp": "Example ISP",
        "Country": "DE",
    },
    "servers": [
        {
            "id": 1234,
            "name": "Berlin",
            "sponsor": "Example Hosting",
            "host": "speed.example.com:8080",
            "country": "Germany",
            "distance": 12.34,
            "latency": 23456789,
            "max_latency": 40000000,
            "min_latency": 20000000,
            "jitter": 1234567,
            "dl_speed": 125000000.0,
            "ul_speed": 25000000.0,
            "test_duration": {
                "ping": 23456789,
                "download": 10000000000,
                "upload": 10000000000,
                "total": 20123456789,
            },
            "cc": "DE",
            "packet_loss": {"sent": 20, "dup": 1, "max": 19},
        }
    ],
})

SAMPLE_NO_LOSS = json.dumps({
    "timestamp": "2026-07-14 11:00:00.000",
    "user_info": {"IP": "203.0.113.7", "Isp": "Example ISP"},
    "servers": [
        {
            "id": 99,
            "name": "Hamburg",
            "sponsor": "Other",
            "host": "h.example.com:8080",
            "distance": 250.0,
            "latency": 30000000,
            "max_latency": 30000000,
            "min_latency": 30000000,
            "jitter": 0,
            "dl_speed": 62500000.0,
            "ul_speed": 12500000.0,
            "test_duration": {"ping": 30000000, "download": 8000000000, "upload": 8000000000, "total": 16030000000},
            "packet_loss": {"sent": 0, "dup": 0, "max": 0},
        }
    ],
})


def test_package_structure_and_xml_valid():
    cfg = yaml.safe_load((PKG_DIR / "config.yml").read_text())
    assert cfg["build_config"]["include"] == {}
    assert cfg["plugin"]["opnsense_version"] == "26.7"
    assert cfg["pkg_manifest"]["name"] == "speedtest"
    assert cfg["pkg_manifest"]["origin"] == "opnware/os-speedtest"
    assert cfg["pkg_manifest"]["version"] == "0.2.8"
    deps = cfg["pkg_manifest"]["deps"]
    assert deps["speedtest-go"]["origin"] == "opnware/speedtest-go"
    assert deps["speedtest-go"]["version"] == ">=1.8.3"

    assert (PKG_DIR / "build.sh").stat().st_mode & 0o111
    assert (SRC_DIR / "usr" / "local" / "etc" / "rc.d" / "speedtest").stat().st_mode & 0o111

    xml_files = [
        SRC_DIR / "opnsense" / "mvc" / "app" / "models" / "OPNsense" / "Speedtest" / "Speedtest.xml",
        SRC_DIR / "opnsense" / "mvc" / "app" / "models" / "OPNsense" / "Speedtest" / "Menu" / "Menu.xml",
        SRC_DIR / "opnsense" / "mvc" / "app" / "models" / "OPNsense" / "Speedtest" / "ACL" / "ACL.xml",
        SRC_DIR / "opnsense" / "mvc" / "app" / "controllers" / "OPNsense" / "Speedtest" / "forms" / "general.xml",
    ]
    for xf in xml_files:
        assert xf.exists(), f"Missing {xf}"
        ET.parse(xf)

    model = ET.parse(xml_files[0]).getroot()
    assert model.findtext("mount") == "//OPNsense/speedtest"
    assert model.findtext("version") == "1.1.0"
    gen = model.find("items/general")
    for field in ("enabled", "schedule", "retention_days", "binary", "binary_format", "server_id",
                  "timeout_seconds", "ping_enabled", "ping_target", "ping_count"):
        assert gen.find(field) is not None, f"missing general.{field}"
    # Feature A: interval_minutes replaced by a masked cron schedule field
    assert gen.find("interval_minutes") is None, "interval_minutes must be gone (replaced by schedule)"
    assert gen.find("schedule").findtext("default") == "0 * * * *"
    # OPNsense feeds <Mask> straight into Phalcon's Regex validator, which needs
    # PCRE delimiters — an undelimited mask makes preg_match fail, so EVERY value
    # is rejected (the */15 * * * * bug). Masks must be delimited and match samples.
    import re as _re
    mask_expect = {
        "schedule": ("/^[0-9*\\/,\\- ]+$/", ["*/15 * * * *", "0 3 * * *", "0,30 9-17 * * 1-5"], ["*/15 * * *; x", "a b c d e f g"]),
        "ping_target": ("/^[A-Za-z0-9._-]+$/", ["1.1.1.1", "gw.example.com"], ["1.1.1.1;id", "a b"]),
        "binary": ("/^\\/[A-Za-z0-9._\\/-]+$/", ["/usr/local/bin/speedtest-go"], ["usr/bin/x", "../etc/passwd"]),
    }
    for field, (mask, goods, bads) in mask_expect.items():
        actual = gen.find(field).findtext("Mask")
        assert actual == mask, f"{field} mask {actual!r} != {mask!r}"
        assert actual.startswith("/") and actual.endswith("/"), "mask must be PCRE-delimited"
        inner = actual[1:-1]
        for g in goods:
            assert _re.match(inner, g), (field, g)
        for b in bads:
            assert not _re.match(inner, b), (field, b)
    assert gen.find("schedule").findtext("ValidationMessage")
    assert gen.find("ping_target").findtext("default") == "1.1.1.1"
    assert gen.find("ping_count").findtext("MinimumValue") == "1"
    assert gen.find("ping_count").findtext("MaximumValue") == "100"
    assert gen.find("binary").findtext("default") == "/usr/local/bin/speedtest-go"
    # A2: binary path is masked to absolute paths
    assert gen.find("binary").findtext("ValidationMessage")
    # B1: binary_format OptionField with default auto
    bfmt = gen.find("binary_format")
    assert bfmt.get("type") == "OptionField"
    assert bfmt.findtext("default") == "auto"
    assert {v.tag for v in bfmt.find("OptionValues")} == {"auto", "speedtest-go", "ookla"}

    # Form field ids must carry the dotted model path
    form = ET.parse(xml_files[3]).getroot()
    ids = [f.findtext("id") for f in form.findall("field") if f.findtext("id")]
    for field in ("enabled", "schedule", "retention_days", "binary", "binary_format", "server_id",
                  "timeout_seconds", "ping_enabled", "ping_target", "ping_count"):
        assert f"speedtest.general.{field}" in ids
    assert "speedtest.general.interval_minutes" not in ids

    # rc.d script wires the daemon and pidfile
    rc = (SRC_DIR / "usr" / "local" / "etc" / "rc.d" / "speedtest").read_text()
    assert "/var/run/os-speedtest/speedtest.pid" in rc
    assert "speedtest_daemon.py" in rc
    assert "/var/log/speedtest/daemon.log" in rc

    inc = (SRC_DIR / "etc" / "inc" / "plugins.inc.d" / "speedtest.inc").read_text()
    assert "/var/run/os-speedtest/speedtest.pid" in inc
    assert "function speedtest_services()" in inc
    assert "function speedtest_syslog()" in inc
    assert "OPNsense.speedtest" in inc


def test_no_index_controller_and_menu_links_resolve():
    """Regression guard for the PHP 8.5 fatal on bare plugin URLs.

    A controller named IndexController doing `use OPNsense\Base\IndexController;`
    fatals with "Cannot redeclare class ... (previously declared as local
    import)" when the bare /ui/speedtest URL is requested (same as os-logwatch).
    Like os-homer, this plugin must have NO IndexController and menu entries
    must link only to explicit sub-page routes backed by real controllers.
    """
    ctrl_dir = SRC_DIR / "opnsense" / "mvc" / "app" / "controllers" / "OPNsense" / "Speedtest"
    assert not (ctrl_dir / "IndexController.php").exists(), (
        "IndexController.php must not exist (fatals on bare /ui/speedtest on PHP 8.5)"
    )
    page_ctrls = {p.stem for p in ctrl_dir.glob("*.php")}
    assert "MonitorController" in page_ctrls
    assert "GeneralController" in page_ctrls

    menu = ET.parse(
        SRC_DIR / "opnsense" / "mvc" / "app" / "models" / "OPNsense" / "Speedtest" / "Menu" / "Menu.xml"
    ).getroot()
    urls = [item.get("url") for item in menu.iter() if item.get("url")]
    assert "/ui/speedtest" not in urls, "menu must not link the bare /ui/speedtest URL"
    for url in urls:
        if url.startswith("/ui/speedtest/"):
            route = url.rsplit("/", 1)[-1]
            assert f"{route.capitalize()}Controller" in page_ctrls, (
                f"menu url {url} has no matching controller ({route.capitalize()}Controller)"
            )
    assert "/ui/speedtest/monitor" in urls
    assert "/ui/speedtest/general" in urls

    # ACL wildcard covers the monitor route; api patterns unchanged
    acl = ET.parse(
        SRC_DIR / "opnsense" / "mvc" / "app" / "models" / "OPNsense" / "Speedtest" / "ACL" / "ACL.xml"
    ).getroot()
    patterns = [p.text for p in acl.iter("pattern")]
    assert "ui/speedtest/*" in patterns
    assert "api/speedtest/*" in patterns

    # the monitor controller picks the index view
    monitor_src = (ctrl_dir / "MonitorController.php").read_text()
    assert "class MonitorController extends IndexController" in monitor_src
    assert "OPNsense/Speedtest/index" in monitor_src


def test_actions_conf_has_no_parameters_at_all():
    """configd action templates support exactly ONE %s placeholder; passing
    more params raises TypeError('Parameter mismatch') and the command never
    runs (root cause of the stale-result UI bug). All payloads therefore
    travel via staged request_<cmd>.json files and every action here must be
    parameterless."""
    conf = (SRC_DIR / "opnsense" / "service" / "conf" / "actions.d" / "actions_speedtest.conf").read_text()
    assert "parameters:" not in conf, "no action may declare parameters: anymore (single-%s mismatch bug)"

    for cmd in ("start", "stop", "restart", "reload", "status", "query", "export", "stats", "prune", "test-now"):
        assert re.search(rf"(?m)^\[{cmd}\]$", conf), f"missing [{cmd}] action"
    assert "onestatus; exit 0" in conf
    assert "/usr/sbin/service speedtest" in conf


def test_parse_speedtest_json_v183_sample():
    row = core.parse_speedtest_json(SAMPLE_V183)

    # Conversions: Mbps = bytes/s / 125000, ms = ns / 1e6
    assert row["download_mbps"] == pytest.approx(125000000.0 / 125000.0)  # 1000 Mbps
    assert row["upload_mbps"] == pytest.approx(25000000.0 / 125000.0)     # 200 Mbps
    assert row["latency_ms"] == pytest.approx(23456789 / 1e6)                # 23.456789 ms
    assert row["jitter_ms"] == pytest.approx(1234567 / 1e6)
    assert row["min_ms"] == pytest.approx(20.0)
    assert row["max_ms"] == pytest.approx(40.0)

    # packet_loss_pct = (1 - (sent-dup)/(max+1)) * 100
    assert row["packet_loss_pct"] == pytest.approx((1.0 - (20 - 1) / (19 + 1)) * 100.0)  # 5.0 %

    assert row["duration_ms"] == int(20123456789 / 1e6)
    assert row["server_id"] == "1234"
    assert row["server_name"] == "Berlin"
    assert row["server_sponsor"] == "Example Hosting"
    assert row["server_host"] == "speed.example.com:8080"
    assert row["distance_km"] == pytest.approx(12.34)
    assert row["isp"] == "Example ISP"
    assert row["ip"] == "203.0.113.7"
    assert row["ts_iso"] == "2026-07-14 10:15:30"
    assert row["ts"] > 0
    assert "raw" in row and "dl_speed" in row["raw"]


def test_parse_speedtest_json_zero_sent_means_null_loss():
    row = core.parse_speedtest_json(SAMPLE_NO_LOSS)
    assert row["packet_loss_pct"] is None
    assert row["download_mbps"] == pytest.approx(62500000.0 / 125000.0)  # 500 Mbps
    assert row["latency_ms"] == pytest.approx(30.0)


def test_load_config_from_xml(tmp_path):
    xml_path = tmp_path / "config.xml"
    xml_path.write_text(
        """<opnsense>
  <OPNsense>
    <speedtest>
      <general>
        <enabled>0</enabled>
        <schedule>*/15 * * * *</schedule>
        <retention_days>90</retention_days>
        <binary>/opt/bin/speedtest-go</binary>
        <binary_format>ookla</binary_format>
        <server_id>4321</server_id>
        <timeout_seconds>120</timeout_seconds>
        <ping_enabled>0</ping_enabled>
        <ping_target>8.8.8.8</ping_target>
        <ping_count>25</ping_count>
      </general>
    </speedtest>
  </OPNsense>
</opnsense>"""
    )
    cfg = core.load_config(str(xml_path))
    assert cfg.enabled is False
    assert cfg.schedule == "*/15 * * * *"
    assert cfg.retention_days == 90
    assert cfg.binary == "/opt/bin/speedtest-go"
    assert cfg.binary_format == "ookla"
    assert cfg.server_id == "4321"
    assert cfg.timeout_seconds == 120
    assert cfg.ping_enabled is False
    assert cfg.ping_target == "8.8.8.8"
    assert cfg.ping_count == 25

    # Missing file / missing section -> defaults
    cfg_default = core.load_config(str(tmp_path / "nope.xml"))
    assert cfg_default.enabled is True
    assert cfg_default.schedule == core.DEFAULT_SCHEDULE == "0 * * * *"
    assert cfg_default.binary == core.DEFAULT_BINARY
    assert cfg_default.binary_format == "auto"
    assert cfg_default.server_id == ""
    assert cfg_default.ping_enabled is True
    assert cfg_default.ping_target == "1.1.1.1"
    assert cfg_default.ping_count == 10


def test_parse_uint_rejects_non_numeric():
    with pytest.raises(ValueError, match="since"):
        core.parse_uint("12x", "since", 0, 100)
    with pytest.raises(ValueError, match="limit"):
        core.parse_uint("-5", "limit", 1, 5000)
    with pytest.raises(ValueError, match="offset"):
        core.parse_uint("", "offset", 0, 10)
    with pytest.raises(ValueError, match="out of range"):
        core.parse_uint("6000", "limit", 1, 5000)
    assert core.parse_uint("10", "since", 0, 9999999999) == 10
    assert core.parse_uint("0", "until", 0, 9999999999) == 0


def test_manage_query_rejects_non_numeric_args(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(core, "DB_PATH", str(tmp_path / "metrics.db"))
    with pytest.raises(ValueError, match="since"):
        st_manage._cmd_query(["--since", "abc", "--until", "0", "--limit", "10", "--offset", "0", "--order", "asc"])
    with pytest.raises(ValueError, match="out of range"):
        st_manage._cmd_query(["--since", "0", "--until", "0", "--limit", "999999", "--offset", "0", "--order", "asc"])


def test_db_roundtrip_query_prune_stats(tmp_path):
    db_file = str(tmp_path / "metrics.db")
    conn = core.db_connect(db_file)
    now = int(time.time())

    rows = []
    for offset, sample in ((7200, SAMPLE_V183), (3600, SAMPLE_NO_LOSS), (100, SAMPLE_V183)):
        r = core.parse_speedtest_json(sample)
        r["ts"] = now - offset
        r["ts_iso"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["ts"]))
        rows.append(r)
        core.insert_row(conn, r)

    # Default order desc: newest first
    res = core.query(conn)
    assert res["total"] == 3
    assert [r["ts"] for r in res["rows"]] == [now - 100, now - 3600, now - 7200]
    assert "raw" not in res["rows"][0]  # raw blob stays out of API payloads

    # asc order
    res_asc = core.query(conn, order="asc")
    assert [r["ts"] for r in res_asc["rows"]] == [now - 7200, now - 3600, now - 100]

    # since / until filtering
    assert len(core.query(conn, since=now - 5000)["rows"]) == 2
    assert len(core.query(conn, until=now - 5000)["rows"]) == 1
    both = core.query(conn, since=now - 5000, until=now - 200)
    assert len(both["rows"]) == 1 and both["rows"][0]["ts"] == now - 3600

    # limit / offset
    page = core.query(conn, limit=2, offset=1, order="asc")
    assert len(page["rows"]) == 2
    assert page["rows"][0]["ts"] == now - 3600

    # limit is clamped to MAX_QUERY_LIMIT
    clamped = core.query(conn, limit=999999)
    assert len(clamped["rows"]) == 3

    # stats shape
    st = core.stats(conn)
    assert st["total"] == 3
    assert st["first_ts"] == now - 7200
    assert st["last_ts"] == now - 100
    assert st["avg_download_mbps"] == pytest.approx((1000.0 + 500.0 + 1000.0) / 3)
    assert st["max_latency_ms"] == pytest.approx(30.0)
    assert st["max_packet_loss_pct"] == pytest.approx(5.0)

    # prune: nothing old yet
    assert core.prune(conn, retention_days=30, now=now) == 0
    # prune with a 'now' 8 days in the future removes all rows (retention 1 day)
    deleted = core.prune(conn, retention_days=1, now=now + 8 * 86400)
    assert deleted == 3
    assert core.stats(conn)["total"] == 0

    conn.close()


def test_manage_query_writes_result_file_0600(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(core, "DB_PATH", str(tmp_path / "metrics.db"))

    conn = core.db_connect()
    now = int(time.time())
    for offset in (200, 100):
        r = core.parse_speedtest_json(SAMPLE_V183)
        r["ts"] = now - offset
        core.insert_row(conn, r)
    conn.close()

    st_manage._cmd_query(["--since", "0", "--until", "0", "--limit", "100", "--offset", "0", "--order", "asc"])

    res_file = tmp_path / "query_result.json"
    assert res_file.exists()
    assert oct(res_file.stat().st_mode & 0o777) == "0o600"
    data = json.loads(res_file.read_text())
    assert data["cmd"] == "query"
    assert data["status"] == "ok"
    assert data["total"] == 2
    assert [r["ts"] for r in data["rows"]] == [now - 200, now - 100]


def test_result_path_sanitizes_command():
    assert core.result_path("test-now").endswith("/test-now_result.json")
    with pytest.raises(ValueError):
        core.result_path("../evil")


def test_export_csv_full_log(tmp_path):
    import csv as csv_mod
    import io as io_mod

    db_file = str(tmp_path / "metrics.db")
    conn = core.db_connect(db_file)
    now = int(time.time())

    r1 = core.parse_speedtest_json(SAMPLE_V183)
    r1["ts"] = now - 7200
    r1["ts_iso"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r1["ts"]))
    r1["server_name"] = 'Bad, Oldesloe "HQ"'  # needs CSV quoting
    r1["ping_loss_pct"] = None  # NULL -> empty field
    core.insert_row(conn, r1)

    r2 = core.parse_speedtest_json(SAMPLE_NO_LOSS)
    r2["ts"] = now - 100
    r2["ts_iso"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r2["ts"]))
    core.insert_row(conn, r2)

    text, count = core.export_csv(conn)
    assert count == 2

    rows = list(csv_mod.reader(io_mod.StringIO(text)))
    header = rows[0]
    assert header[0] == "id"
    assert "raw" not in header  # raw JSON blob never exported
    assert "ping_loss_pct" in header and "download_mbps" in header
    assert len(rows) == 3  # header + 2 data rows

    # chronological order (ts ASC), oldest first
    ts_idx = header.index("ts")
    assert int(rows[1][ts_idx]) == now - 7200
    assert int(rows[2][ts_idx]) == now - 100

    # comma/quote in server name survived the round trip
    name_idx = header.index("server_name")
    assert rows[1][name_idx] == 'Bad, Oldesloe "HQ"'
    # NULL ping loss -> empty field, not the string "None"
    loss_idx = header.index("ping_loss_pct")
    assert rows[1][loss_idx] == ""

    # since/until filter
    text2, count2 = core.export_csv(conn, since=now - 5000)
    assert count2 == 1
    assert "Bad, Oldesloe" not in text2

    conn.close()


def test_manage_export_writes_csv_and_result(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(core, "DB_PATH", str(tmp_path / "metrics.db"))

    conn = core.db_connect()
    now = int(time.time())
    for offset in (200, 100):
        r = core.parse_speedtest_json(SAMPLE_V183)
        r["ts"] = now - offset
        core.insert_row(conn, r)
    conn.close()

    st_manage._cmd_export(["--since", "0", "--until", "0"])

    csv_file = tmp_path / "export.csv"
    assert csv_file.exists()
    assert oct(csv_file.stat().st_mode & 0o777) == "0o600"
    content = csv_file.read_text()
    assert content.splitlines()[0].startswith("id,ts,ts_iso,")
    assert len(content.splitlines()) == 3  # header + 2 rows

    res_file = tmp_path / "export_result.json"
    assert res_file.exists()
    assert oct(res_file.stat().st_mode & 0o777) == "0o600"
    data = json.loads(res_file.read_text())
    assert data["cmd"] == "export"
    assert data["status"] == "ok"
    assert data["rows"] == 2
    assert data["bytes"] == csv_file.stat().st_size
    assert data["path"] == str(csv_file)


def test_manage_export_rejects_bad_params(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(core, "DB_PATH", str(tmp_path / "metrics.db"))
    with pytest.raises(ValueError, match="since"):
        st_manage._cmd_export(["--since", "abc"])


def test_export_endpoint_seams():
    php = (SRC_DIR / "opnsense" / "mvc" / "app" / "controllers" / "OPNsense" / "Speedtest" / "Api" / "MetricsController.php").read_text()
    assert "function exportAction" in php
    assert "runAction('export')" in php
    assert "text/csv" in php
    assert "Content-Disposition" in php
    # path from the result payload must be validated before reading the file
    assert "STATE_DIR . '/export.csv'" in php

    volt = (SRC_DIR / "opnsense" / "mvc" / "app" / "views" / "OPNsense" / "Speedtest" / "index.volt").read_text()
    assert 'id="st-csv-btn"' in volt
    assert "/api/speedtest/metrics/export" in volt


# ---------------------------------------------------------------------------
# B: Ookla binary support + A2 binary validation + A3 nonce
# ---------------------------------------------------------------------------

OOKLA_SAMPLE = json.dumps({
    "type": "result",
    "timestamp": "2021-02-03T22:25:46Z",
    "ping": {"jitter": 2.8, "latency": 10.8, "low": 9.1, "high": 12.0},
    "download": {"bandwidth": 116953764, "bytes": 1253755144, "elapsed": 11306},
    "upload": {"bandwidth": 58476882, "bytes": 630000000, "elapsed": 10800},
    "packetLoss": 0.5,
    "isp": "Comcast",
    "interface": {"externalIp": "1.2.3.4", "internalIp": "192.168.1.5", "name": "igc0", "isVpn": False},
    "server": {
        "id": 1234,
        "name": "Comcast Berlin",
        "location": "Berlin",
        "country": "Germany",
        "host": "speed.ookla.example:8080",
        "port": 8080,
        "ip": "5.6.7.8",
    },
    "result": {"id": "abc123", "url": "https://www.speedtest.net/result/c/abc123"},
})


def test_parse_result_json_ookla_sample():
    from datetime import datetime, timezone

    row = core.parse_result_json(OOKLA_SAMPLE)

    # bandwidth bytes/s -> Mbps (same conversion as speedtest-go dl_speed)
    assert row["download_mbps"] == pytest.approx(116953764 / 125000)
    assert row["upload_mbps"] == pytest.approx(58476882 / 125000)
    # ping values are already ms floats -> passthrough
    assert row["latency_ms"] == pytest.approx(10.8)
    assert row["jitter_ms"] == pytest.approx(2.8)
    assert row["min_ms"] == pytest.approx(9.1)
    assert row["max_ms"] == pytest.approx(12.0)
    # packetLoss is already a percent -> passthrough
    assert row["packet_loss_pct"] == pytest.approx(0.5)
    assert row["duration_ms"] == 11306 + 10800
    # timestamp is UTC ISO8601
    expected_epoch = int(datetime(2021, 2, 3, 22, 25, 46, tzinfo=timezone.utc).timestamp())
    assert row["ts"] == expected_epoch
    assert row["ts_iso"] == "2021-02-03 22:25:46"

    assert row["server_id"] == "1234"
    assert row["server_name"] == "Comcast Berlin"
    assert row["server_sponsor"] == "Berlin, Germany"
    assert row["server_host"] == "speed.ookla.example:8080"
    assert row["distance_km"] is None
    assert row["isp"] == "Comcast"
    assert row["ip"] == "1.2.3.4"
    assert "bandwidth" in row["raw"]


def test_parse_result_json_dispatch_and_unknown_schema():
    # speedtest-go schema (servers list) still parses via the same entry point
    go_row = core.parse_result_json(SAMPLE_V183)
    assert go_row["server_name"] == "Berlin"
    assert go_row["download_mbps"] == pytest.approx(1000.0)

    ookla_row = core.parse_result_json(OOKLA_SAMPLE)
    assert ookla_row["latency_ms"] == pytest.approx(10.8)

    with pytest.raises(ValueError, match="Unrecognized"):
        core.parse_result_json('{"foo": 1}')


def test_parse_speedtest_json_users_fallback():
    sample = json.loads(SAMPLE_V183)
    sample["users"] = sample.pop("user_info")
    row = core.parse_speedtest_json(json.dumps(sample))
    assert row["isp"] == "Example ISP"
    assert row["ip"] == "203.0.113.7"


def test_build_cmd_both_kinds():
    assert core.build_cmd("/b", "speedtest-go") == ["/b", "--json"]
    assert core.build_cmd("/b", "speedtest-go", "42") == ["/b", "--json", "--server", "42"]

    assert core.build_cmd("/b", "ookla") == ["/b", "--format=json", "--progress=no"]
    assert core.build_cmd("/b", "ookla", "42", True) == [
        "/b", "--format=json", "--progress=no",
        "--accept-license", "--accept-gdpr",
        "--server-id", "42",
    ]
    # accept flags only when the binary's --help mentions them; no server flag when unset
    cmd = core.build_cmd("/b", "ookla", "", True)
    assert "--accept-license" in cmd and "--accept-gdpr" in cmd
    assert "--server-id" not in cmd


class _FakeProc:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def _fake_run_factory(version_out, help_out, probe_rc=1):
    """Fake subprocess.run for detect_binary.

    The accept-flags probe command [bin, --accept-license, --accept-gdpr,
    --version] contains "--version", so it must be matched FIRST and routed
    to probe_rc; plain --version/--help get the canned outputs.
    """
    def fake_run(cmd, capture_output=False, text=False, timeout=None, **kwargs):
        if "--accept-license" in cmd:
            return _FakeProc(stdout="", returncode=probe_rc)
        if "--version" in cmd:
            return _FakeProc(stdout=version_out)
        if "--help" in cmd:
            return _FakeProc(stdout=help_out)
        return _FakeProc()
    return fake_run


def _make_exec(path):
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return str(path)


def test_detect_binary_classification_and_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    bin_path = _make_exec(tmp_path / "speedtest")

    # Ookla: version mentions Ookla, --help mentions accept-license
    monkeypatch.setattr(
        core.subprocess, "run",
        _fake_run_factory("Speedtest by Ookla 1.2.0.84 (FreeBSD)\n", "--accept-license  Accept license\n--accept-gdpr"),
    )
    info = core.detect_binary(bin_path)
    assert info["kind"] == "ookla"
    assert info["accept_flags"] is True
    assert info["version"].startswith("Speedtest by Ookla")
    assert info["path"] == bin_path

    # cache file written 0600 and reused (no further subprocess calls)
    cache = tmp_path / "binary_info.json"
    assert cache.exists()
    assert oct(cache.stat().st_mode & 0o777) == "0o600"
    calls = {"n": 0}

    def counting_run(*a, **k):
        calls["n"] += 1
        return _FakeProc()

    monkeypatch.setattr(core.subprocess, "run", counting_run)
    assert core.detect_binary(bin_path) == info
    assert calls["n"] == 0

    # speedtest-go: version mentions speedtest-go / @showwin, help without accept-license
    bin2 = _make_exec(tmp_path / "speedtest-go")
    monkeypatch.setattr(core.subprocess, "run", _fake_run_factory("speedtest-go v1.8.3 @showwin\n", "--json ..."))
    info2 = core.detect_binary(bin2)
    assert info2["kind"] == "speedtest-go"
    assert info2["accept_flags"] is False

    # explicit binary_format overrides auto-detection
    monkeypatch.setattr(core.subprocess, "run", _fake_run_factory("speedtest-go v1.8.3\n", "--json"))
    cfg = core.PluginConfig(binary=bin2, binary_format="ookla")
    info3 = core.detect_binary(bin2, cfg, force=True)
    assert info3["kind"] == "ookla"


def test_detect_binary_accept_flags_probe(monkeypatch, tmp_path):
    """VM finding: Ookla 1.2.0.84 hides --accept-license from --help.

    accept_flags = ('accept-license' in help) OR (probe exits 0).
    """
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    bin_path = _make_exec(tmp_path / "speedtest")

    # 1. help mentions accept-license -> True, no probe needed (probe would fail)
    monkeypatch.setattr(
        core.subprocess, "run",
        _fake_run_factory("Speedtest by Ookla 1.2.0.84\n", "--accept-license  Accept the license", probe_rc=1),
    )
    assert core.detect_binary(bin_path, force=True)["accept_flags"] is True

    # 2. help hides the flag (hidden flag), probe [bin --accept-license
    #    --accept-gdpr --version] exits 0 -> True
    seen = []

    def recording_run(cmd, **kwargs):
        seen.append(list(cmd))
        return _fake_run_factory("Speedtest by Ookla 1.2.0.84\n", "--format=json --progress=no", probe_rc=0)(cmd, **kwargs)

    monkeypatch.setattr(core.subprocess, "run", recording_run)
    info = core.detect_binary(bin_path, force=True)
    assert info["accept_flags"] is True
    assert [bin_path, "--accept-license", "--accept-gdpr", "--version"] in seen

    # 3. help hides the flag AND probe exits non-zero -> False
    monkeypatch.setattr(
        core.subprocess, "run",
        _fake_run_factory("Speedtest by Ookla 1.2.0.84\n", "--format=json", probe_rc=1),
    )
    assert core.detect_binary(bin_path, force=True)["accept_flags"] is False

    # speedtest-go: probe fails (unknown flags) -> False
    bin_go = _make_exec(tmp_path / "speedtest-go")
    monkeypatch.setattr(
        core.subprocess, "run",
        _fake_run_factory("speedtest-go v1.8.3 @showwin\n", "--json --server", probe_rc=1),
    )
    assert core.detect_binary(bin_go, force=True)["accept_flags"] is False


def test_manage_test_now_error_result_carries_message_and_nonce(monkeypatch, tmp_path):
    """Point 4: a non-zero binary exit must surface in test-now_result.json."""
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(core, "DB_PATH", str(tmp_path / "metrics.db"))

    def boom(cfg, lock_path=None):
        raise RuntimeError("speedtest exited with code 1: You may only use this Speedtest software ... EULA ...")

    monkeypatch.setattr(core, "run_speedtest", boom)
    nonce = "123e4567-e89b-42d3-a456-426614174000"
    st_manage._cmd_test_now(["--req", nonce])

    data = json.loads((tmp_path / "test-now_result.json").read_text())
    assert data["cmd"] == "test-now"
    assert data["status"] == "error"
    assert data["request_id"] == nonce
    assert "exited with code 1" in data["message"]
    assert oct((tmp_path / "test-now_result.json").stat().st_mode & 0o777) == "0o600"


def test_validate_binary_rejects_bad_paths(tmp_path):
    with pytest.raises(RuntimeError, match="absolute path"):
        core.validate_binary("relative/bin")
    with pytest.raises(RuntimeError, match="not found"):
        core.validate_binary(str(tmp_path / "missing"))
    noexec = tmp_path / "noexec"
    noexec.write_text("x")
    noexec.chmod(0o644)
    with pytest.raises(RuntimeError, match="not executable"):
        core.validate_binary(str(noexec))
    ok = _make_exec(tmp_path / "ok")
    assert core.validate_binary(ok) == ok
    # detect_binary surfaces the same validation error
    with pytest.raises(RuntimeError, match="not found"):
        core.detect_binary(str(tmp_path / "missing"))


def test_nonce_regex_and_parse():
    nonce = "123e4567-e89b-42d3-a456-426614174000"
    assert core.RE_NONCE.match(nonce)
    assert core.parse_nonce(nonce.upper()) == nonce
    for bad in ("not-a-nonce", "123e4567e89b42d3a456426614174000", "", "g23e4567-e89b-42d3-a456-426614174000"):
        with pytest.raises(ValueError, match="nonce"):
            core.parse_nonce(bad)


def test_manage_query_writes_request_id(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(core, "DB_PATH", str(tmp_path / "metrics.db"))

    conn = core.db_connect()
    r = core.parse_speedtest_json(SAMPLE_V183)
    core.insert_row(conn, r)
    conn.close()

    nonce = "123e4567-e89b-42d3-a456-426614174000"
    st_manage._cmd_query(["--req", nonce, "--since", "0", "--until", "0", "--limit", "100", "--offset", "0", "--order", "asc"])
    res_file = tmp_path / "query_result.json"
    data = json.loads(res_file.read_text())
    assert data["cmd"] == "query"
    assert data["status"] == "ok"
    assert data["request_id"] == nonce
    assert data["total"] == 1

    # --req=<nonce> form also accepted
    st_manage._cmd_query([f"--req={nonce}", "--since", "0"])
    data2 = json.loads(res_file.read_text())
    assert data2["request_id"] == nonce

    # invalid nonce rejected
    with pytest.raises(ValueError, match="nonce"):
        st_manage._cmd_query(["--req", "bogus", "--since", "0"])


def _seed_db(tmp_path):
    monkeypatch_db = tmp_path / "metrics.db"
    conn = core.db_connect(str(monkeypatch_db))
    now = int(time.time())
    for offset in (200, 100):
        r = core.parse_speedtest_json(SAMPLE_V183)
        r["ts"] = now - offset
        core.insert_row(conn, r)
    conn.close()
    return now


def test_manage_query_staged_request_file_flow(monkeypatch, tmp_path):
    """configd flow: PHP stages request_query.json; manage.py runs with NO argv."""
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(core, "DB_PATH", str(tmp_path / "metrics.db"))
    now = _seed_db(tmp_path)

    nonce = "123e4567-e89b-42d3-a456-426614174000"
    req_file = tmp_path / "request_query.json"
    req_file.write_text(json.dumps({
        "cmd": "query",
        "request_id": nonce,
        "params": {"since": 0, "until": 0, "limit": 100, "offset": 0, "order": "asc"},
    }))
    os.chmod(req_file, 0o600)

    st_manage._cmd_query([])  # no argv -> staged mode

    res_file = tmp_path / "query_result.json"
    data = json.loads(res_file.read_text())
    assert data["cmd"] == "query"
    assert data["status"] == "ok"
    assert data["request_id"] == nonce
    assert data["total"] == 2
    assert [r["ts"] for r in data["rows"]] == [now - 200, now - 100]
    # staged request consumed exactly once
    assert not req_file.exists()

    # staged params are validated: bad limit -> error result with request_id, non-zero exit
    req_file.write_text(json.dumps({
        "cmd": "query",
        "request_id": nonce,
        "params": {"limit": 999999},
    }))
    with pytest.raises(SystemExit) as excinfo:
        st_manage._cmd_query([])
    assert excinfo.value.code == 1
    err = json.loads(res_file.read_text())
    assert err["status"] == "error"
    assert err["request_id"] == nonce
    assert "out of range" in err["message"]
    assert "rows" not in err


def test_manage_staged_empty_list_params_treated_as_object(monkeypatch, tmp_path):
    """PHP json_encode([]) arrives as [] — must be accepted as an empty object."""
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(core, "DB_PATH", str(tmp_path / "metrics.db"))
    _seed_db(tmp_path)
    nonce = "123e4567-e89b-42d3-a456-426614174000"
    (tmp_path / "request_stats.json").write_text(json.dumps({
        "cmd": "stats", "request_id": nonce, "params": [],
    }))
    st_manage._cmd_stats([])  # no argv -> staged mode
    data = json.loads((tmp_path / "stats_result.json").read_text())
    assert data["status"] == "ok"
    assert data["request_id"] == nonce
    assert data["cmd"] == "stats"


def test_manage_query_staged_bad_nonce_and_cmd_mismatch(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(core, "DB_PATH", str(tmp_path / "metrics.db"))
    _seed_db(tmp_path)
    res_file = tmp_path / "query_result.json"

    # bad nonce in staged file -> error result (raw id kept for attribution), exit 1
    req_file = tmp_path / "request_query.json"
    req_file.write_text(json.dumps({"cmd": "query", "request_id": "bogus", "params": {}}))
    with pytest.raises(SystemExit):
        st_manage._cmd_query([])
    err = json.loads(res_file.read_text())
    assert err["status"] == "error"
    assert err["request_id"] == "bogus"
    assert "nonce" in err["message"]
    assert "rows" not in err

    # cmd mismatch -> error result
    req_file.write_text(json.dumps({"cmd": "stats", "request_id": "123e4567-e89b-42d3-a456-426614174000", "params": {}}))
    with pytest.raises(SystemExit):
        st_manage._cmd_query([])
    err = json.loads(res_file.read_text())
    assert err["status"] == "error" and "mismatch" in err["message"]

    # no staged file and no argv -> defaults, still works (manual invocation)
    st_manage._cmd_query([])
    data = json.loads(res_file.read_text())
    assert data["status"] == "ok"
    assert data["total"] == 2
    assert "request_id" not in data


def test_manage_stats_staged_request(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(core, "DB_PATH", str(tmp_path / "metrics.db"))
    _seed_db(tmp_path)

    nonce = "123e4567-e89b-42d3-a456-426614174000"
    (tmp_path / "request_stats.json").write_text(json.dumps({
        "cmd": "stats", "request_id": nonce, "params": {},
    }))
    st_manage._cmd_stats([])
    data = json.loads((tmp_path / "stats_result.json").read_text())
    assert data["cmd"] == "stats"
    assert data["status"] == "ok"
    assert data["request_id"] == nonce
    assert data["total"] == 2
    assert not (tmp_path / "request_stats.json").exists()


def test_manage_stats_includes_binary_field(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(core, "DB_PATH", str(tmp_path / "metrics.db"))
    conn = core.db_connect()
    core.insert_row(conn, core.parse_result_json(OOKLA_SAMPLE))
    conn.close()

    nonce = "123e4567-e89b-42d3-a456-426614174000"
    st_manage._cmd_stats(["--req", nonce])
    data = json.loads((tmp_path / "stats_result.json").read_text())
    assert data["cmd"] == "stats"
    assert data["request_id"] == nonce
    assert data["total"] == 1
    assert data["avg_download_mbps"] == pytest.approx(116953764 / 125000)
    assert "binary" in data  # key present (None when nothing detected yet)

    # once detection ran, stats carries the binary info
    bin_path = _make_exec(tmp_path / "speedtest")
    monkeypatch.setattr(core.subprocess, "run", _fake_run_factory("Speedtest by Ookla 1.2.0.84\n", "--accept-license"))
    core.detect_binary(bin_path)
    st_manage._cmd_stats([])
    data2 = json.loads((tmp_path / "stats_result.json").read_text())
    assert data2["binary"]["kind"] == "ookla"
    assert data2["binary"]["path"] == bin_path


# ---------------------------------------------------------------------------
# ICMP ping (real latency / packet loss alongside the speedtest binary)
# ---------------------------------------------------------------------------

PING_OK_OUT = """PING 1.1.1.1 (1.1.1.1): 56 data bytes
64 bytes from 1.1.1.1: icmp_seq=0 ttl=58 time=10.234 ms
64 bytes from 1.1.1.1: icmp_seq=1 ttl=58 time=9.981 ms

--- 1.1.1.1 ping statistics ---
10 packets transmitted, 10 packets received, 0.0% packet loss
round-trip min/avg/max/stddev = 9.812/10.456/11.203/0.412 ms
"""

PING_TOTAL_LOSS_OUT = """PING 10.255.255.1 (10.255.255.1): 56 data bytes

--- 10.255.255.1 ping statistics ---
10 packets transmitted, 0 packets received, 100.0% packet loss
"""

PING_GARBAGE_OUT = "ping: cannot resolve no.such.host.invalid: Unknown host\n"


def _ping_run_factory(stdout, returncode=0, seen=None, raise_exc=None):
    def fake_run(cmd, capture_output=False, text=False, timeout=None, **kwargs):
        if seen is not None:
            seen.append((list(cmd), timeout))
        if raise_exc is not None:
            raise raise_exc
        return _FakeProc(stdout=stdout, returncode=returncode)
    return fake_run


def test_run_ping_parses_freebsd_quiet_output(monkeypatch):
    seen = []
    monkeypatch.setattr(core.subprocess, "run", _ping_run_factory(PING_OK_OUT, 0, seen))
    res = core.run_ping("1.1.1.1", 10)
    assert res == {
        "ping_avg_ms": pytest.approx(10.456),
        "ping_min_ms": pytest.approx(9.812),
        "ping_max_ms": pytest.approx(11.203),
        "ping_loss_pct": pytest.approx(0.0),
    }
    # subprocess list args, never a shell; default timeout = count + 10
    assert seen == [(["/sbin/ping", "-c", "10", "-q", "1.1.1.1"], 20)]


def test_run_ping_total_loss_case(monkeypatch):
    # 0 received -> 100.0% loss, no rtt line -> rtt fields None (exit 1 on FreeBSD)
    monkeypatch.setattr(core.subprocess, "run", _ping_run_factory(PING_TOTAL_LOSS_OUT, 1))
    res = core.run_ping("10.255.255.1", 10)
    assert res["ping_loss_pct"] == pytest.approx(100.0)
    assert res["ping_avg_ms"] is None
    assert res["ping_min_ms"] is None
    assert res["ping_max_ms"] is None


def test_run_ping_unparseable_or_timeout_returns_none(monkeypatch):
    monkeypatch.setattr(core.subprocess, "run", _ping_run_factory(PING_GARBAGE_OUT, 2))
    assert core.run_ping("no.such.host.invalid", 10) is None
    monkeypatch.setattr(
        core.subprocess, "run",
        _ping_run_factory("", 0, raise_exc=core.subprocess.TimeoutExpired(cmd="ping", timeout=20)),
    )
    assert core.run_ping("1.1.1.1", 10) is None
    monkeypatch.setattr(
        core.subprocess, "run",
        _ping_run_factory("", 0, raise_exc=FileNotFoundError("/sbin/ping")),
    )
    assert core.run_ping("1.1.1.1", 10) is None


def test_finalize_row_merges_ping_and_keeps_speedtest_fields(monkeypatch):
    row = core.parse_result_json(OOKLA_SAMPLE)
    assert "ping_avg_ms" not in row

    # ping disabled -> None fields, speedtest fields untouched, no ping run
    called = {"n": 0}

    def should_not_run(*a, **k):
        called["n"] += 1
        return None

    monkeypatch.setattr(core, "run_ping", should_not_run)
    cfg_off = core.PluginConfig(ping_enabled=False)
    out = core.finalize_row(dict(row), cfg_off)
    assert called["n"] == 0
    assert all(out[k] is None for k in core.PING_COLUMNS)
    assert out["download_mbps"] == pytest.approx(116953764 / 125000)
    assert out["latency_ms"] == pytest.approx(10.8)
    assert "dl_speed" not in out and "bandwidth" in out["raw"]  # raw untouched

    # ping enabled -> ping fields merged
    monkeypatch.setattr(core, "run_ping", lambda target, count: {
        "ping_avg_ms": 12.5, "ping_min_ms": 11.0, "ping_max_ms": 14.0, "ping_loss_pct": 0.0,
    })
    cfg_on = core.PluginConfig(ping_enabled=True, ping_target="1.1.1.1", ping_count=10)
    out2 = core.finalize_row(dict(row), cfg_on)
    assert out2["ping_avg_ms"] == 12.5
    assert out2["ping_loss_pct"] == 0.0
    assert out2["server_name"] == "Comcast Berlin"

    # ping enabled but ping failed -> None fields, speedtest intact
    monkeypatch.setattr(core, "run_ping", lambda target, count: None)
    out3 = core.finalize_row(dict(row), cfg_on)
    assert all(out3[k] is None for k in core.PING_COLUMNS)
    assert out3["isp"] == "Comcast"


def test_ensure_schema_migrates_old_db(tmp_path):
    import sqlite3 as _sq

    db_file = str(tmp_path / "old.db")
    # pre-0.1.0-ping schema (no ping_* columns)
    old = _sq.connect(db_file)
    old.execute(
        """CREATE TABLE metrics (
            id INTEGER PRIMARY KEY, ts INTEGER, ts_iso TEXT, server_id TEXT, server_name TEXT,
            server_sponsor TEXT, server_host TEXT, distance_km REAL, latency_ms REAL, jitter_ms REAL,
            min_ms REAL, max_ms REAL, download_mbps REAL, upload_mbps REAL, packet_loss_pct REAL,
            duration_ms INTEGER, isp TEXT, ip TEXT, raw TEXT)"""
    )
    old.execute("INSERT INTO metrics (ts, ts_iso) VALUES (1, 'x')")
    old.commit()
    old.close()

    conn = core.db_connect(db_file)  # must run the migration automatically
    cols = {r[1] for r in conn.execute("PRAGMA table_info(metrics)").fetchall()}
    assert set(core.PING_COLUMNS) <= cols
    assert conn.execute("SELECT ts FROM metrics").fetchone()[0] == 1  # data preserved
    core.ensure_schema(conn)  # idempotent
    conn.close()

    # fresh DB gets the columns from CREATE TABLE directly
    conn2 = core.db_connect(str(tmp_path / "new.db"))
    cols2 = {r[1] for r in conn2.execute("PRAGMA table_info(metrics)").fetchall()}
    assert set(core.PING_COLUMNS) <= cols2
    conn2.close()


def test_stats_includes_ping_aggregates(tmp_path):
    db_file = str(tmp_path / "metrics.db")
    conn = core.db_connect(db_file)
    row = core.parse_result_json(OOKLA_SAMPLE)
    row.update({"ping_avg_ms": 12.5, "ping_min_ms": 11.0, "ping_max_ms": 14.0, "ping_loss_pct": 0.0})
    core.insert_row(conn, row)
    row2 = core.parse_result_json(SAMPLE_V183)
    row2.update({"ping_avg_ms": 20.0, "ping_min_ms": 18.0, "ping_max_ms": 22.0, "ping_loss_pct": 10.0})
    core.insert_row(conn, row2)

    st = core.stats(conn)
    assert st["avg_ping_ms"] == pytest.approx((12.5 + 20.0) / 2)
    # min/max are taken over ping_avg_ms (same semantics as latency stats)
    assert st["min_ping_ms"] == pytest.approx(12.5)
    assert st["max_ping_ms"] == pytest.approx(20.0)
    assert st["avg_ping_loss_pct"] == pytest.approx(5.0)
    assert st["max_ping_loss_pct"] == pytest.approx(10.0)

    # new columns flow through query()
    q = core.query(conn)
    assert q["rows"][0]["ping_avg_ms"] is not None
    assert "ping_loss_pct" in q["rows"][0]
    conn.close()


# ---------------------------------------------------------------------------
# Stale binary cache (mtime/size keyed) + rate-limit visibility
# ---------------------------------------------------------------------------


def test_detect_binary_cache_invalidated_on_mtime_or_size_change(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    bin_path = _make_exec(tmp_path / "speedtest")

    monkeypatch.setattr(
        core.subprocess, "run",
        _fake_run_factory("Speedtest by Ookla 1.2.0.84\n", "--accept-license"),
    )
    info = core.detect_binary(bin_path)

    # cache now carries the binary's stat identity
    cache_file = tmp_path / "binary_info.json"
    data = json.loads(cache_file.read_text())
    st = os.stat(bin_path)
    assert data["path"] == bin_path
    assert data["mtime"] == st.st_mtime
    assert data["size"] == st.st_size

    # same path+mtime+size -> cache hit, no subprocess calls
    calls = {"n": 0}

    def counting_run(*a, **k):
        calls["n"] += 1
        return _FakeProc()

    monkeypatch.setattr(core.subprocess, "run", counting_run)
    assert core.detect_binary(bin_path) == info
    assert calls["n"] == 0

    # mismatched mtime -> re-detection
    data["mtime"] = data["mtime"] + 1.5
    cache_file.write_text(json.dumps(data))
    monkeypatch.setattr(
        core.subprocess, "run",
        _fake_run_factory("Speedtest by Ookla 1.2.0.85\n", "--accept-license"),
    )
    info2 = core.detect_binary(bin_path)
    assert info2["version"].startswith("Speedtest by Ookla 1.2.0.85")

    # mismatched size -> re-detection as well
    data2 = json.loads(cache_file.read_text())
    data2["size"] = data2["size"] + 999
    cache_file.write_text(json.dumps(data2))
    calls["n"] = 0
    monkeypatch.setattr(core.subprocess, "run", counting_run)
    core.detect_binary(bin_path)
    assert calls["n"] > 0

    # legacy cache without mtime/size keys -> re-detection
    data3 = json.loads(cache_file.read_text())
    data3.pop("mtime", None)
    data3.pop("size", None)
    cache_file.write_text(json.dumps(data3))
    calls["n"] = 0
    core.detect_binary(bin_path)
    assert calls["n"] > 0


def _measurement_run_factory(meas_stdout="", meas_stderr="", meas_rc=0):
    """Fake subprocess.run routing detect_binary calls vs the measurement cmd.

    Note: the Ookla measurement cmd itself contains --accept-license (when the
    probe succeeded), so routing must check --help / probe (--version +
    --accept-license) / --version BEFORE falling through to the measurement.
    """
    def fake_run(cmd, capture_output=False, text=False, timeout=None, **kwargs):
        if "--help" in cmd:
            return _FakeProc(stdout="--format=json --progress=no")
        if "--version" in cmd and "--accept-license" in cmd:
            return _FakeProc(stdout="", returncode=0)  # accept-flags probe
        if "--version" in cmd:
            return _FakeProc(stdout="Speedtest by Ookla 1.2.0.84\n")
        # measurement runs without text=True -> real subprocess returns bytes
        return _FakeProc(
            stdout=meas_stdout.encode() if isinstance(meas_stdout, str) else meas_stdout,
            stderr=meas_stderr.encode() if isinstance(meas_stderr, str) else meas_stderr,
            returncode=meas_rc,
        )
    return fake_run


def test_run_speedtest_detects_rate_limit_exit_173(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    bin_path = _make_exec(tmp_path / "speedtest")
    monkeypatch.setattr(
        core.subprocess, "run",
        _measurement_run_factory(meas_stderr="Limit reached: Too many requests\n", meas_rc=173),
    )
    ping_calls = {"n": 0}

    def fake_ping(*a, **k):
        ping_calls["n"] += 1
        return {"ping_avg_ms": 1.0, "ping_min_ms": 1.0, "ping_max_ms": 1.0, "ping_loss_pct": 0.0}

    monkeypatch.setattr(core, "run_ping", fake_ping)
    cfg = core.PluginConfig(binary=bin_path, ping_enabled=True)

    with pytest.raises(core.SpeedtestError) as excinfo:
        core.run_speedtest(cfg, lock_path=str(tmp_path / "test.lock"))
    assert excinfo.value.rate_limited is True
    assert "173" in str(excinfo.value)
    assert "Limit reached" in str(excinfo.value)
    # speedtest failed -> ping never ran -> no row can be built (no ping-only rows)
    assert ping_calls["n"] == 0


def test_run_speedtest_rate_limit_by_text_and_plain_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    bin_path = _make_exec(tmp_path / "speedtest")
    cfg = core.PluginConfig(binary=bin_path)
    lock = str(tmp_path / "test.lock")

    # "Too many requests" text with a non-173 exit code still counts
    monkeypatch.setattr(
        core.subprocess, "run",
        _measurement_run_factory(meas_stderr="error: Too many requests, slow down\n", meas_rc=1),
    )
    with pytest.raises(core.SpeedtestError) as e1:
        core.run_speedtest(cfg, lock_path=lock)
    assert e1.value.rate_limited is True

    # "Limit reached" in stdout (not stderr) counts too
    monkeypatch.setattr(
        core.subprocess, "run",
        _measurement_run_factory(meas_stdout="Limit reached\n", meas_rc=429),
    )
    with pytest.raises(core.SpeedtestError) as e2:
        core.run_speedtest(cfg, lock_path=lock)
    assert e2.value.rate_limited is True

    # ordinary failure -> rate_limited False
    monkeypatch.setattr(
        core.subprocess, "run",
        _measurement_run_factory(meas_stderr="boom\n", meas_rc=1),
    )
    with pytest.raises(core.SpeedtestError) as e3:
        core.run_speedtest(cfg, lock_path=lock)
    assert e3.value.rate_limited is False


def test_manage_test_now_surfaces_rate_limited_and_stores_no_row(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(core, "DB_PATH", str(tmp_path / "metrics.db"))

    def boom(cfg, lock_path=None):
        raise core.SpeedtestError(
            "speedtest exited with code 173: Limit reached: Too many requests", rate_limited=True
        )

    monkeypatch.setattr(core, "run_speedtest", boom)
    nonce = "123e4567-e89b-42d3-a456-426614174000"
    st_manage._cmd_test_now(["--req", nonce])

    data = json.loads((tmp_path / "test-now_result.json").read_text())
    assert data["cmd"] == "test-now"
    assert data["status"] == "error"
    assert data["rate_limited"] is True
    assert data["request_id"] == nonce
    assert "Limit reached" in data["message"]

    # failure path inserts no row
    conn = core.db_connect()
    assert conn.execute("SELECT COUNT(*) FROM metrics").fetchone()[0] == 0
    conn.close()


def test_daemon_logs_warn_on_rate_limit_and_stores_no_row(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(core, "DB_PATH", str(tmp_path / "metrics.db"))

    daemon_mod = _load_module("os_speedtest_daemon", SCRIPTS_DIR / "speedtest_daemon.py")

    def boom(cfg, lock_path=None):
        raise core.SpeedtestError(
            "speedtest exited with code 173: Limit reached: Too many requests", rate_limited=True
        )

    monkeypatch.setattr(core, "run_speedtest", boom)
    d = daemon_mod.SpeedtestDaemon()
    assert d.run_once() is None
    out = capsys.readouterr().out
    assert "[warn]" in out
    assert "speedtest rate-limited (exit 173), skipping this measurement" in out

    conn = core.db_connect()
    assert conn.execute("SELECT COUNT(*) FROM metrics").fetchone()[0] == 0
    conn.close()


# ---------------------------------------------------------------------------
# Feature A: cron schedule + server id in logs
# ---------------------------------------------------------------------------


def test_parse_cron_valid_expressions():
    c = core.parse_cron("* * * * *")
    assert c["min"] == set(range(60)) and c["hour"] == set(range(24))
    assert c["dom"] == set(range(1, 32)) and c["mon"] == set(range(1, 13)) and c["dow"] == set(range(7))

    assert core.parse_cron("*/15 * * * *")["min"] == {0, 15, 30, 45}
    assert core.parse_cron("0 * * * *")["min"] == {0}
    assert core.parse_cron("0 3 * * *")["hour"] == {3}
    assert core.parse_cron("0 0 1 * *")["dom"] == {1}
    assert core.parse_cron("0 0 * * 0")["dow"] == {0}
    assert core.parse_cron("0 0 * * 7")["dow"] == {0}  # 7 normalized to Sunday
    assert core.parse_cron("0,30 * * * *")["min"] == {0, 30}
    c = core.parse_cron("0 9-17 * * 1-5")
    assert c["hour"] == set(range(9, 18))
    assert c["dow"] == {1, 2, 3, 4, 5}
    assert core.parse_cron("*/10 8-18/2 * * *")["hour"] == {8, 10, 12, 14, 16, 18}
    assert core.parse_cron("5 4 * * 0")["min"] == {5}  # '5 4 * * Sun' classic


def test_parse_cron_invalid_expressions():
    for bad in ("61 * * * *", "*/0 * * * *", "a * * * *", "", "1 2 3", "0 0 32 * *",
                "0 0 * 13 *", "0 0 * * 8", "1-70 * * * *", "5/ * * * *", "* * * * * *"):
        with pytest.raises(ValueError):
            core.parse_cron(bad)


def test_next_cron_fixed_ts():
    from datetime import datetime as _dt

    base = int(_dt(2026, 7, 14, 10, 7, 30).timestamp())  # a Tuesday

    # */15 -> next quarter boundary strictly after base
    nxt = core.next_cron("*/15 * * * *", base)
    assert nxt == int(_dt(2026, 7, 14, 10, 15, 0).timestamp())

    # daily 03:00 -> next day 03:00 (base is 10:07)
    nxt = core.next_cron("0 3 * * *", base)
    assert nxt == int(_dt(2026, 7, 15, 3, 0, 0).timestamp())

    # Feb 29 -> 2028-02-29 (2028 is a leap year, within the 5y cap)
    nxt = core.next_cron("0 0 29 2 *", base)
    assert nxt == int(_dt(2028, 2, 29, 0, 0, 0).timestamp())

    # dom/dow OR-semantics: '0 0 1 * 0' -> next midnight on the 1st OR a Sunday;
    # 2026-07-19 is the first Sunday after 2026-07-14 (before Aug 1)
    nxt = core.next_cron("0 0 1 * 0", base)
    assert nxt == int(_dt(2026, 7, 19, 0, 0, 0).timestamp())

    # hourly at minute 0
    nxt = core.next_cron("0 * * * *", base)
    assert nxt == int(_dt(2026, 7, 14, 11, 0, 0).timestamp())


def test_load_config_legacy_interval_fallback(tmp_path):
    def xml_with(general_inner):
        p = tmp_path / "config.xml"
        p.write_text(
            f"<opnsense><OPNsense><speedtest><general>{general_inner}</general></speedtest></OPNsense></opnsense>"
        )
        return str(p)

    # legacy deployed 0.1.0 config.xml has interval_minutes, no schedule
    cfg = core.load_config(xml_with("<interval_minutes>60</interval_minutes>"))
    assert cfg.schedule == "0 * * * *"
    cfg = core.load_config(xml_with("<interval_minutes>15</interval_minutes>"))
    assert cfg.schedule == "*/15 * * * *"
    cfg = core.load_config(xml_with("<interval_minutes>30</interval_minutes>"))
    assert cfg.schedule == "*/30 * * * *"
    # out-of-range legacy value clamps into range
    cfg = core.load_config(xml_with("<interval_minutes>99999</interval_minutes>"))
    assert core.parse_cron(cfg.schedule)  # valid cron after clamping
    # invalid schedule string falls back to legacy/default
    cfg = core.load_config(xml_with("<schedule>not a cron</schedule><interval_minutes>15</interval_minutes>"))
    assert cfg.schedule == "*/15 * * * *"
    cfg = core.load_config(xml_with("<schedule>not a cron</schedule>"))
    assert cfg.schedule == "0 * * * *"
    # valid schedule wins over legacy
    cfg = core.load_config(xml_with("<schedule>0 3 * * *</schedule><interval_minutes>15</interval_minutes>"))
    assert cfg.schedule == "0 3 * * *"


def test_stats_includes_schedule_and_last(tmp_path):
    db_file = str(tmp_path / "metrics.db")
    conn = core.db_connect(db_file)
    row = core.parse_result_json(OOKLA_SAMPLE)
    row.update({"ping_avg_ms": 12.5, "ping_loss_pct": 0.0})
    core.insert_row(conn, row)
    st = core.stats(conn, schedule="*/15 * * * *")
    assert st["schedule"] == "*/15 * * * *"
    assert st["last"] is not None
    assert st["last"]["server_name"] == "Comcast Berlin"
    assert st["last"]["server_id"] == "1234"
    assert st["last"]["download_mbps"] == pytest.approx(116953764 / 125000)
    assert st["last"]["ping_avg_ms"] == 12.5
    assert st["last"]["isp"] == "Comcast"
    assert "ts_iso" in st["last"] and "ts" in st["last"]
    conn.close()
    # empty db -> last is None
    conn = core.db_connect(str(tmp_path / "empty.db"))
    assert core.stats(conn)["last"] is None
    conn.close()


def test_daemon_test_done_log_contains_server_id(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(core, "DB_PATH", str(tmp_path / "metrics.db"))

    daemon_mod = _load_module("os_speedtest_daemon", SCRIPTS_DIR / "speedtest_daemon.py")

    def fake_run(cfg, lock_path=None):
        row = core.parse_result_json(SAMPLE_V183)  # server_name Berlin, id 1234
        row["ts"] = int(time.time())  # keep it inside the retention window
        row.update({k: None for k in core.PING_COLUMNS})
        return row

    monkeypatch.setattr(core, "run_speedtest", fake_run)
    d = daemon_mod.SpeedtestDaemon()
    assert d.run_once() is not None
    out = capsys.readouterr().out
    assert "test done:" in out
    assert "server=Berlin (id=1234)" in out
    # ping columns were None in fake_run -> loss=? (N/A), NOT the speedtest PLOSS value
    assert "loss=?%" in out

    # row really stored with server id
    conn = core.db_connect()
    r = conn.execute("SELECT server_name, server_id FROM metrics").fetchone()
    assert r["server_name"] == "Berlin" and r["server_id"] == "1234"
    conn.close()

    # with a ping loss value present, the log line reports it (ping = the loss metric)
    def fake_run2(cfg, lock_path=None):
        row = core.parse_result_json(SAMPLE_V183)
        row["ts"] = int(time.time())
        row.update({k: None for k in core.PING_COLUMNS})
        row["ping_loss_pct"] = 2.5
        row["packet_loss_pct"] = 99.0  # must NOT appear in the log
        return row

    monkeypatch.setattr(core, "run_speedtest", fake_run2)
    assert d.run_once() is not None
    out2 = capsys.readouterr().out
    assert "loss=2.50%" in out2
    assert "99.00" not in out2



def test_manage_test_now_result_carries_server_fields(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(core, "DB_PATH", str(tmp_path / "metrics.db"))

    def fake_run(cfg, lock_path=None):
        row = core.parse_result_json(OOKLA_SAMPLE)
        row.update({k: None for k in core.PING_COLUMNS})
        return row

    monkeypatch.setattr(core, "run_speedtest", fake_run)
    nonce = "123e4567-e89b-42d3-a456-426614174000"
    st_manage._cmd_test_now(["--req", nonce])
    data = json.loads((tmp_path / "test-now_result.json").read_text())
    assert data["status"] == "ok"
    assert data["server_id"] == "1234"
    assert data["server_name"] == "Comcast Berlin"
    assert data["row"]["server_id"] == "1234"
    assert data["request_id"] == nonce


# ---------------------------------------------------------------------------
# Feature B: Lobby dashboard widget
# ---------------------------------------------------------------------------


def test_monitor_chart_loss_axis_clamped_at_zero():
    volt = (PKG_DIR / "src/opnsense/mvc/app/views/OPNsense/Speedtest/index.volt").read_text()
    # % loss and ms axes must not auto-scale below zero
    import re as _re
    y2 = _re.search(r"y2: \{(.*?)\n                    \}", volt, _re.S).group(1)
    y1 = _re.search(r"y1: \{(.*?)\n                    \},", volt, _re.S).group(1)
    assert "min: 0" in y2
    assert "min: 0" in y1


def test_monitor_chart_loss_series_is_icmp_ping_only():
    # Packet loss is determined via the ping sys util (ICMP), not the speedtest
    # PLOSS value: the only loss dataset on the chart is ping_loss_pct, and the
    # table's Pkt loss % column is ping_loss_pct (speedtest packet_loss_pct is
    # stored in the DB but not displayed).
    volt = (PKG_DIR / "src/opnsense/mvc/app/views/OPNsense/Speedtest/index.volt").read_text()
    assert "mkLoss" not in volt
    assert "data: mk('packet_loss_pct')" not in volt
    assert "data: mk('ping_loss_pct')" in volt
    assert "ICMP ping" in volt
    assert "{ key: 'ping_loss_pct',   label: '{{ lang._(\"Pkt loss %\") }}'" in volt
    assert "{ key: 'packet_loss_pct'" not in volt


def test_lobby_widget_metadata_and_js():
    meta_path = SRC_DIR / "opnsense" / "www" / "js" / "widgets" / "Metadata" / "Speedtest.xml"
    js_path = SRC_DIR / "opnsense" / "www" / "js" / "widgets" / "Speedtest.js"
    assert meta_path.exists() and js_path.exists()

    meta = ET.parse(meta_path).getroot()
    block = meta.find("speedtest")
    assert block is not None
    assert block.findtext("filename") == "Speedtest.js"
    assert block.findtext("link") == "/ui/speedtest/monitor"
    endpoints = [e.text for e in block.find("endpoints").findall("endpoint")]
    assert "/api/speedtest/service/status" in endpoints
    assert "/api/speedtest/metrics/stats" in endpoints
    trans = block.find("translations")
    assert trans.findtext("title") == "Speedtest"
    assert trans.findtext("running") and trans.findtext("stopped")

    js = js_path.read_text()
    assert "extends BaseTableWidget" in js
    assert "speedtestWidgetTable" in js
    assert "sizeToContent: 480" in js
    assert "/api/speedtest/service/status" in js
    assert "/api/speedtest/metrics/stats" in js
    assert "/ui/speedtest/monitor" in js
    assert "dataChanged(" in js and "updateTable(" in js
    assert "st.last" in js and "st.schedule" in js and "24h" in js


def test_lobby_widget_scales_without_clipping():
    js = (SRC_DIR / "opnsense" / "www" / "js" / "widgets" / "Speedtest.js").read_text()
    # fixed layout + wrapping rows so badges never overflow the widget box
    assert "table-layout: fixed" in js
    assert "overflow-wrap: anywhere" in js
    assert "flex-wrap: wrap" in js
    assert 'class="st-row' in js
    assert 'class="st-badges' in js
    # loss badge is ICMP ping loss only, never the racy speedtest PLOSS
    assert "last.ping_loss_pct" in js
    assert "last.packet_loss_pct" not in js
    # footer shows only the binary kind; full version/path stays in the tooltip
    assert "loss ${this.fmtNum(last.ping_loss_pct, 1)}%" in js


def test_stats_24h_aggregates(tmp_path):
    db_file = str(tmp_path / "metrics.db")
    conn = core.db_connect(db_file)
    now = int(time.time())
    for offset, dl in ((300, 900.0), (40 * 86400, 100.0)):  # recent + ancient
        row = core.parse_result_json(SAMPLE_V183)
        row["ts"] = now - offset
        row["download_mbps"] = dl
        core.insert_row(conn, row)
    st = core.stats(conn, schedule="0 * * * *")
    # 24h aggregates only see the recent row (dl=900)
    assert st["avg_download_mbps_24h"] == pytest.approx(900.0)
    assert st["max_download_mbps_24h"] == pytest.approx(900.0)
    # all-time aggregates see both rows (ancient dl=100, recent dl=900)
    assert st["max_download_mbps"] == pytest.approx(900.0)
    assert st["min_download_mbps"] == pytest.approx(100.0)
    assert st["last"]["download_mbps"] == 900.0
    conn.close()
