"""Unit and seam tests for os-speedtest plugin and backend core."""

import importlib.util
import json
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
    assert cfg["pkg_manifest"]["version"] == "0.1.0"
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
    gen = model.find("items/general")
    for field in ("enabled", "interval_minutes", "retention_days", "binary", "server_id", "timeout_seconds"):
        assert gen.find(field) is not None, f"missing general.{field}"
    assert gen.find("binary").findtext("default") == "/usr/local/bin/speedtest-go"

    # Form field ids must carry the dotted model path
    form = ET.parse(xml_files[3]).getroot()
    ids = [f.findtext("id") for f in form.findall("field") if f.findtext("id")]
    for field in ("enabled", "interval_minutes", "retention_days", "binary", "server_id", "timeout_seconds"):
        assert f"speedtest.general.{field}" in ids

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


def test_actions_conf_parameters_only_on_query():
    conf = (SRC_DIR / "opnsense" / "service" / "conf" / "actions.d" / "actions_speedtest.conf").read_text()
    sections = re.split(r"(?m)^\[", conf)
    param_sections = [s.split("]", 1)[0] for s in sections[1:] if "parameters:%s" in s]
    assert param_sections == ["query"], f"parameters:%s must exist only on [query], got {param_sections}"

    for cmd in ("start", "stop", "restart", "reload", "status", "query", "stats", "prune", "test-now"):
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
        <interval_minutes>15</interval_minutes>
        <retention_days>90</retention_days>
        <binary>/opt/bin/speedtest-go</binary>
        <server_id>4321</server_id>
        <timeout_seconds>120</timeout_seconds>
      </general>
    </speedtest>
  </OPNsense>
</opnsense>"""
    )
    cfg = core.load_config(str(xml_path))
    assert cfg.enabled is False
    assert cfg.interval_minutes == 15
    assert cfg.retention_days == 90
    assert cfg.binary == "/opt/bin/speedtest-go"
    assert cfg.server_id == "4321"
    assert cfg.timeout_seconds == 120

    # Missing file / missing section -> defaults
    cfg_default = core.load_config(str(tmp_path / "nope.xml"))
    assert cfg_default.enabled is True
    assert cfg_default.interval_minutes == core.DEFAULT_INTERVAL_MINUTES
    assert cfg_default.binary == core.DEFAULT_BINARY
    assert cfg_default.server_id == ""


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
