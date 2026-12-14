#!/usr/local/bin/python3
"""Core domain logic for os-speedtest.

Supports two speedtest binaries:
  - speedtest-go (showwin)  : `--json`, servers[] schema, local timestamp
  - official Ookla CLI      : `--format=json --progress=no`, result schema
                              with ping/download/upload blocks, UTC timestamp

Covers: config loading, binary detection/validation, result JSON parsing,
single-test execution under flock, and the SQLite metrics store.
"""

import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import io
import json
import os
import re
import subprocess
import sqlite3
import time
import xml.etree.ElementTree as ET

# Filesystem & runtime constants
CONFIG_XML_PATH = "/conf/config.xml"
STATE_DIR = "/var/db/os-speedtest"
RUN_DIR = "/var/run/os-speedtest"
LOG_DIR = "/var/log/speedtest"
DB_PATH = f"{STATE_DIR}/metrics.db"
LOCK_FILE = f"{RUN_DIR}/test.lock"
# Per-command result files live at {STATE_DIR}/<cmd>_result.json (payload
# transport that avoids configd's 4096-byte script_output truncation; the PHP
# side reads them instead of trusting raw stdout). See result_path().

DEFAULT_BINARY = "/usr/local/bin/speedtest-go"
DEFAULT_SCHEDULE = "0 * * * *"  # hourly
DEFAULT_RETENTION_DAYS = 30
DEFAULT_TIMEOUT_SECONDS = 180
DEFAULT_QUERY_LIMIT = 1000
MAX_QUERY_LIMIT = 5000
DEFAULT_PING_TARGET = "1.1.1.1"
DEFAULT_PING_COUNT = 10
MIN_PING_COUNT = 1
MAX_PING_COUNT = 100

MIN_RETENTION_DAYS = 1
MAX_RETENTION_DAYS = 3650
MIN_TIMEOUT_SECONDS = 30
MAX_TIMEOUT_SECONDS = 600
MAX_LEGACY_INTERVAL_MINUTES = 1440

BINARY_FORMATS = ("auto", "speedtest-go", "ookla")

# Strict non-negative integer validation for configd parameters
RE_INT = re.compile(r"^[0-9]+$")
# Request nonce (uuid4) passed as --req <nonce> to every manage.py command
RE_NONCE = re.compile(r"^[0-9a-f-]{36}$")
RE_CMD_SAFE = re.compile(r"^[a-z0-9-]+$")

# Columns of the metrics table, in schema order (id is the primary key and
# excluded from insert/query column lists).
METRIC_COLUMNS = (
    "ts",
    "ts_iso",
    "server_id",
    "server_name",
    "server_sponsor",
    "server_host",
    "distance_km",
    "latency_ms",
    "jitter_ms",
    "min_ms",
    "max_ms",
    "download_mbps",
    "upload_mbps",
    "packet_loss_pct",
    "duration_ms",
    "ping_avg_ms",
    "ping_min_ms",
    "ping_max_ms",
    "ping_loss_pct",
    "isp",
    "ip",
    "raw",
)

# ICMP ping columns added after the initial 0.1.0 release — ensure_schema()
# migrates existing databases by ALTER TABLE ADD COLUMN.
PING_COLUMNS = ("ping_avg_ms", "ping_min_ms", "ping_max_ms", "ping_loss_pct")

# Columns returned to the WebUI (raw JSON blob stays in the DB only).
QUERY_COLUMNS = tuple(c for c in METRIC_COLUMNS if c != "raw")

SCHEMA = """
CREATE TABLE IF NOT EXISTS metrics (
    id INTEGER PRIMARY KEY,
    ts INTEGER,
    ts_iso TEXT,
    server_id TEXT,
    server_name TEXT,
    server_sponsor TEXT,
    server_host TEXT,
    distance_km REAL,
    latency_ms REAL,
    jitter_ms REAL,
    min_ms REAL,
    max_ms REAL,
    download_mbps REAL,
    upload_mbps REAL,
    packet_loss_pct REAL,
    duration_ms INTEGER,
    ping_avg_ms REAL,
    ping_min_ms REAL,
    ping_max_ms REAL,
    ping_loss_pct REAL,
    isp TEXT,
    ip TEXT,
    raw TEXT
);
CREATE INDEX IF NOT EXISTS idx_metrics_ts ON metrics(ts);
"""


class SpeedtestError(RuntimeError):
    """A speedtest run failure.

    rate_limited=True when the CLI hit a provider-side rate limit
    (Ookla exit code 173 / "Limit reached" / "Too many requests").
    """

    def __init__(self, message, rate_limited=False):
        super().__init__(message)
        self.rate_limited = bool(rate_limited)


@dataclass
class PluginConfig:
    enabled: bool = True
    schedule: str = DEFAULT_SCHEDULE
    retention_days: int = DEFAULT_RETENTION_DAYS
    binary: str = DEFAULT_BINARY
    binary_format: str = "auto"
    server_id: str = ""
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    ping_enabled: bool = True
    ping_target: str = DEFAULT_PING_TARGET
    ping_count: int = DEFAULT_PING_COUNT


def _clamp(value, lo, hi, fallback):
    try:
        val = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(lo, min(hi, val))


# --- stdlib-only cron parsing (5-field expressions) -------------------------

# (lo, hi, field name) for minute, hour, day-of-month, month, day-of-week
CRON_FIELDS = (
    (0, 59, "minute"),
    (0, 23, "hour"),
    (1, 31, "day-of-month"),
    (1, 12, "month"),
    (0, 7, "day-of-week"),  # 0 and 7 are both Sunday; normalized to 0
)
CRON_KEYS = ("min", "hour", "dom", "mon", "dow")


def _parse_cron_field(field, lo, hi, name):
    """Parse one cron field ('*', '*/n', 'a', 'a-b', 'a-b/n', comma lists)."""
    values = set()
    for part in str(field).split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"empty element in {name} field '{field}'")
        step = 1
        base = part
        if "/" in part:
            base, step_s = part.split("/", 1)
            if not RE_INT.match(step_s):
                raise ValueError(f"invalid step '{step_s}' in {name} field '{field}'")
            step = int(step_s)
            if step < 1:
                raise ValueError(f"step must be >= 1 in {name} field '{field}'")
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a, b = base.split("-", 1)
            if not (RE_INT.match(a) and RE_INT.match(b)):
                raise ValueError(f"invalid range '{base}' in {name} field '{field}'")
            start, end = int(a), int(b)
        else:
            if not RE_INT.match(base):
                raise ValueError(f"invalid value '{base}' in {name} field '{field}'")
            start = int(base)
            end = hi if "/" in part else start  # 'a/n' means a..hi step n
        if start < lo or end > hi or start > end:
            raise ValueError(f"value out of range in {name} field '{field}' (allowed {lo}-{hi})")
        values.update(range(start, end + 1, step))
    if not values:
        raise ValueError(f"empty {name} field '{field}'")
    return values


def parse_cron(expr):
    """Parse a 5-field cron expression into {min,hour,dom,mon,dow} value sets.

    Supports '*', '*/n', 'a', 'a-b', 'a-b/n' and comma lists. dow 7 -> 0.
    Raises ValueError with a clear message on bad input.
    """
    parts = str(expr or "").split()
    if len(parts) != 5:
        raise ValueError(f"cron expression must have 5 fields, got {len(parts)}: '{expr}'")
    cron = {}
    for idx, ((lo, hi, name), key) in enumerate(zip(CRON_FIELDS, CRON_KEYS)):
        vals = _parse_cron_field(parts[idx], lo, hi, name)
        if key == "dow" and 7 in vals:
            vals.discard(7)
            vals.add(0)
        cron[key] = vals
    return cron


def next_cron(expr, after_ts):
    """Epoch of the first minute strictly after after_ts matching expr.

    Standard cron dom/dow OR-semantics when both are restricted. The search
    is capped at ~5 years (raises ValueError beyond that).
    """
    cron = parse_cron(expr)
    full_dom = set(range(1, 32))
    full_dow = set(range(0, 7))
    dom_restricted = cron["dom"] != full_dom
    dow_restricted = cron["dow"] != full_dow

    t = (int(after_ts) // 60 + 1) * 60  # next whole minute (local time)
    cap = t + 5 * 366 * 86400
    while t < cap:
        dt = datetime.fromtimestamp(t)
        if dt.minute in cron["min"] and dt.hour in cron["hour"] and dt.month in cron["mon"]:
            dom_match = dt.day in cron["dom"]
            cron_dow = (dt.weekday() + 1) % 7  # python Mon=0 -> cron Sun=0
            dow_match = cron_dow in cron["dow"]
            if dom_restricted and dow_restricted:
                day_ok = dom_match or dow_match
            else:
                day_ok = dom_match and dow_match
            if day_ok:
                return t
        t += 60
    raise ValueError(f"no matching time within ~5 years for cron '{expr}'")


def _interval_to_cron(minutes):
    """Convert a legacy interval_minutes value (1..1440) to a cron expression."""
    try:
        n = int(minutes)
    except (TypeError, ValueError):
        return DEFAULT_SCHEDULE
    n = max(1, min(n, MAX_LEGACY_INTERVAL_MINUTES))
    if n < 60:
        return f"*/{n} * * * *"
    if n == 60:
        return "0 * * * *"
    if n % 60 == 0:
        hours = n // 60
        if hours < 24:
            return f"0 */{hours} * * *"
        return "0 0 * * *"  # >= 24h -> daily
    return "0 * * * *"  # non-divisor > 60min: closest sane fallback is hourly


def _resolve_schedule(gen):
    """Read 'schedule' from config; fall back to legacy 'interval_minutes'
    (still present in deployed 0.1.0 config.xml), then to the default."""
    raw = (gen.findtext("schedule") or "").strip()
    if raw:
        try:
            parse_cron(raw)
            return " ".join(raw.split())
        except ValueError:
            pass  # invalid -> legacy fallback below
    legacy = (gen.findtext("interval_minutes") or "").strip()
    if legacy and RE_INT.match(legacy):
        return _interval_to_cron(int(legacy))
    return DEFAULT_SCHEDULE


def load_config(xml_path=CONFIG_XML_PATH):
    """Load os-speedtest settings from /conf/config.xml (//OPNsense/speedtest/general)."""
    cfg = PluginConfig()
    if not os.path.exists(xml_path):
        return cfg

    root = ET.parse(xml_path).getroot()
    gen = root.find("OPNsense/speedtest/general")
    if gen is None:
        return cfg

    cfg.enabled = (gen.findtext("enabled") or "1") == "1"
    cfg.schedule = _resolve_schedule(gen)
    cfg.retention_days = _clamp(
        gen.findtext("retention_days"), MIN_RETENTION_DAYS, MAX_RETENTION_DAYS, DEFAULT_RETENTION_DAYS
    )
    cfg.binary = (gen.findtext("binary") or "").strip() or DEFAULT_BINARY
    fmt = (gen.findtext("binary_format") or "auto").strip().lower()
    cfg.binary_format = fmt if fmt in BINARY_FORMATS else "auto"
    cfg.server_id = (gen.findtext("server_id") or "").strip()
    cfg.timeout_seconds = _clamp(
        gen.findtext("timeout_seconds"), MIN_TIMEOUT_SECONDS, MAX_TIMEOUT_SECONDS, DEFAULT_TIMEOUT_SECONDS
    )
    cfg.ping_enabled = (gen.findtext("ping_enabled") or "1") == "1"
    cfg.ping_target = (gen.findtext("ping_target") or "").strip() or DEFAULT_PING_TARGET
    cfg.ping_count = _clamp(gen.findtext("ping_count"), MIN_PING_COUNT, MAX_PING_COUNT, DEFAULT_PING_COUNT)
    return cfg


def parse_uint(raw, name, lo=0, hi=9999999999):
    """Validate a configd-supplied integer parameter: ^[0-9]+$ and range-checked."""
    txt = str(raw if raw is not None else "").strip()
    if not RE_INT.match(txt):
        raise ValueError(f"Invalid {name} parameter: '{txt}' (must be a non-negative integer)")
    val = int(txt)
    if val < lo or val > hi:
        raise ValueError(f"{name} parameter {val} out of range [{lo}, {hi}]")
    return val


def parse_nonce(raw):
    """Validate a --req request nonce (uuid4 shape)."""
    txt = str(raw if raw is not None else "").strip().lower()
    if not RE_NONCE.match(txt):
        raise ValueError(f"Invalid request nonce: '{raw}' (expected ^[0-9a-f-]{{36}}$)")
    return txt


def result_path(cmd):
    """Return the per-command result file path (cmd sanitized to [a-z0-9-])."""
    return os.path.join(STATE_DIR, f"{_safe_cmd(cmd)}_result.json")


def request_file_path(cmd):
    """Return the staged per-command request file path (written by the PHP
    controller, consumed by manage.py — payload transport that avoids
    configd's single-%s parameter mismatch and 4KB socket limit)."""
    return os.path.join(STATE_DIR, f"request_{_safe_cmd(cmd)}.json")


def export_csv_path():
    """Path of the CSV export file written by `manage.py export` and streamed
    to the browser by the PHP exportAction (never via configd stdout — 4KB
    truncation)."""
    return os.path.join(STATE_DIR, "export.csv")


def write_export_csv(conn, since=0, until=0):
    """Write the full metrics log as CSV to export_csv_path() (mode 0600,
    atomic tmp+rename). Returns (path, row_count, byte_count)."""
    text, count = export_csv(conn, since=since, until=until)
    path = export_csv_path()
    os.makedirs(STATE_DIR, mode=0o755, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path, count, os.path.getsize(path)


def _safe_cmd(cmd):
    safe = str(cmd or "").strip().lower()
    if not RE_CMD_SAFE.match(safe):
        raise ValueError(f"Invalid command name '{cmd}'")
    # Resolve against the *current* STATE_DIR so tests can relocate it.
    return safe


def binary_info_path():
    """Path of the cached binary detection result (resolved at call time)."""
    return os.path.join(STATE_DIR, "binary_info.json")


def _read_binary_info():
    try:
        with open(binary_info_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_binary_info(info):
    try:
        os.makedirs(STATE_DIR, mode=0o755, exist_ok=True)
        path = binary_info_path()
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(info, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        pass


def validate_binary(path):
    """The configured binary must be an absolute path to an executable file."""
    if not path or not os.path.isabs(path):
        raise RuntimeError(f"Invalid speedtest binary path '{path}': must be an absolute path")
    if not os.path.isfile(path):
        raise RuntimeError(f"Speedtest binary not found: {path}")
    if not os.access(path, os.X_OK):
        raise RuntimeError(f"Speedtest binary is not executable: {path}")
    return path


def detect_binary(binary, cfg=None, force=False):
    """Detect kind/version of the configured binary and cache the result.

    Returns {"path", "kind" ("speedtest-go"|"ookla"), "version", "accept_flags",
    "mtime", "size"}.
    The cache (/var/db/os-speedtest/binary_info.json, mode 0600) is reused
    only while path AND st_mtime AND st_size all match — a replaced binary
    (e.g. pkg upgrade) or a cache written by an older plugin version (no
    mtime/size keys) triggers re-detection. force=True always re-detects.
    Raises RuntimeError when the binary fails validation (A2 reviewer fix) —
    the message lands in the daemon log / test-now result.
    """
    validate_binary(binary)
    fmt = getattr(cfg, "binary_format", "auto") if cfg is not None else "auto"

    try:
        st = os.stat(binary)
        mtime, size = st.st_mtime, st.st_size
    except OSError:
        mtime, size = None, None

    cached = None if force else _read_binary_info()
    if (
        cached
        and cached.get("path") == binary
        and cached.get("kind")
        and cached.get("mtime") == mtime
        and cached.get("size") == size
    ):
        return cached

    version_out = ""
    help_out = ""
    try:
        proc = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=15)
        version_out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    except (OSError, subprocess.TimeoutExpired):
        version_out = ""
    try:
        proc = subprocess.run([binary, "--help"], capture_output=True, text=True, timeout=15)
        help_out = ((proc.stdout or "") + (proc.stderr or ""))
    except (OSError, subprocess.TimeoutExpired):
        help_out = ""

    if fmt in ("speedtest-go", "ookla"):
        kind = fmt
    else:
        low = version_out.lower()
        if "ookla" in low:
            kind = "ookla"
        elif "speedtest-go" in low or "@showwin" in low:
            kind = "speedtest-go"
        else:
            kind = "speedtest-go"

    # Some Ookla builds refuse to run without explicit license/GDPR acceptance.
    # The help text is checked first, but newer builds (e.g. Ookla CLI 1.2.0.84
    # on FreeBSD) hide --accept-license from --help — so when the help text
    # does not mention it, probe directly: [binary, --accept-license,
    # --accept-gdpr, --version] exits 0 only when the flags are accepted.
    accept_flags = "accept-license" in help_out
    if not accept_flags:
        try:
            probe = subprocess.run(
                [binary, "--accept-license", "--accept-gdpr", "--version"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            accept_flags = probe.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            accept_flags = False

    version = version_out.splitlines()[0].strip() if version_out else "unknown"
    info = {
        "path": binary,
        "kind": kind,
        "version": version,
        "accept_flags": bool(accept_flags),
        "mtime": mtime,
        "size": size,
    }
    _write_binary_info(info)
    return info


def build_cmd(binary, kind, server_id="", accept_flags=False):
    """Build the measurement command line for the given binary kind."""
    if kind == "ookla":
        cmd = [binary, "--format=json", "--progress=no"]
        if accept_flags:
            cmd += ["--accept-license", "--accept-gdpr"]
        if server_id:
            cmd += ["--server-id", str(server_id)]
        return cmd
    # speedtest-go
    cmd = [binary, "--json"]
    if server_id:
        cmd += ["--server", str(server_id)]
    return cmd


def _ns_to_ms(value):
    """Nanoseconds -> milliseconds."""
    if value is None:
        return None
    try:
        return float(value) / 1e6
    except (TypeError, ValueError):
        return None


def _bytes_per_sec_to_mbps(value):
    """Bytes/second -> Mbit/s (1 Mbit = 125000 bytes)."""
    if value is None:
        return None
    try:
        return float(value) / 125000.0
    except (TypeError, ValueError):
        return None


def _as_float(value):
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value):
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_timestamp_local(txt):
    """Parse speedtest-go's 'YYYY-MM-DD HH:MM:SS.mmm' timestamp as LOCAL time."""
    now = int(time.time())
    if not txt:
        return now, datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S")
    cleaned = str(txt).strip()
    try:
        dt = datetime.strptime(cleaned.split(".")[0].split("+")[0].rstrip("Z"), "%Y-%m-%d %H:%M:%S")
        return int(dt.timestamp()), dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return now, datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S")


def _parse_timestamp_utc(txt):
    """Parse an ISO8601 UTC timestamp (Ookla) to (epoch, utc iso string)."""
    now = int(time.time())
    if not txt:
        return now, datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    try:
        dt = datetime.fromisoformat(str(txt).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
        return int(dt.timestamp()), dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return now, datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def parse_speedtest_json(raw):
    """Parse speedtest-go v1.8.x '--json' output into a metrics row dict.

    Schema (speedtest-go v1.8.x):
      {"timestamp": "YYYY-MM-DD HH:MM:SS.mmm" (local time),
       "user_info": {"IP":..., "Lat":..., "Lon":..., "Isp":..., "Country":...},
       ("users" accepted as a fallback for "user_info")
       "servers": [{"id":..., "name":..., "sponsor":..., "host":..., "country":...,
                    "distance": km, "latency": ns, "max_latency": ns, "min_latency": ns,
                    "jitter": ns, "dl_speed": bytes/s, "ul_speed": bytes/s,
                    "test_duration": {"ping": ns, "download": ns, "upload": ns, "total": ns},
                    "packet_loss": {"sent": n, "dup": n, "max": n}, "cc": ...}]}
    Conversions: ms = ns / 1e6, Mbps = bytes/s / 125000,
    packet_loss_pct = None if sent == 0 else (1 - (sent-dup)/(max+1)) * 100.
    """
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    data = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(data, dict):
        raise ValueError("speedtest JSON root is not an object")

    servers = data.get("servers") or []
    srv = servers[0] if isinstance(servers, list) and servers and isinstance(servers[0], dict) else {}
    user = data.get("user_info") or data.get("users") or {}
    if not isinstance(user, dict):
        user = {}

    pl = srv.get("packet_loss") or {}
    if not isinstance(pl, dict):
        pl = {}
    sent = _as_int(pl.get("sent")) or 0
    dup = _as_int(pl.get("dup")) or 0
    mx = _as_int(pl.get("max")) or 0
    if sent == 0:
        loss_pct = None
    else:
        loss_pct = (1.0 - (sent - dup) / (mx + 1)) * 100.0

    dur = srv.get("test_duration") or {}
    if not isinstance(dur, dict):
        dur = {}
    total_ns = _as_float(dur.get("total"))

    ts, ts_iso = _parse_timestamp_local(data.get("timestamp"))

    return {
        "ts": ts,
        "ts_iso": ts_iso,
        "server_id": str(srv.get("id") or ""),
        "server_name": str(srv.get("name") or ""),
        "server_sponsor": str(srv.get("sponsor") or ""),
        "server_host": str(srv.get("host") or ""),
        "distance_km": _as_float(srv.get("distance")),
        "latency_ms": _ns_to_ms(srv.get("latency")),
        "jitter_ms": _ns_to_ms(srv.get("jitter")),
        "min_ms": _ns_to_ms(srv.get("min_latency")),
        "max_ms": _ns_to_ms(srv.get("max_latency")),
        "download_mbps": _bytes_per_sec_to_mbps(srv.get("dl_speed")),
        "upload_mbps": _bytes_per_sec_to_mbps(srv.get("ul_speed")),
        "packet_loss_pct": loss_pct,
        "duration_ms": int(total_ns / 1e6) if total_ns is not None else None,
        "isp": str(user.get("Isp") or ""),
        "ip": str(user.get("IP") or ""),
        "raw": raw if isinstance(raw, str) else json.dumps(data),
    }


def _parse_ookla_json(data, raw):
    """Map the official Ookla CLI --format=json result onto a metrics row.

    Ookla schema: ping.latency/jitter/low/high are already ms (floats),
    download/upload.bandwidth are bytes/s (Mbps = bandwidth/125000),
    packetLoss is already a percent (0..100), timestamp is UTC ISO8601.
    """
    ping = data.get("ping") or {}
    dl = data.get("download") or {}
    ul = data.get("upload") or {}
    srv = data.get("server") or {}
    iface = data.get("interface") or {}

    ts, ts_iso = _parse_timestamp_utc(data.get("timestamp"))
    elapsed = (dl.get("elapsed") or 0) + (ul.get("elapsed") or 0)

    return {
        "ts": ts,
        "ts_iso": ts_iso,
        "server_id": str(srv.get("id") or ""),
        "server_name": str(srv.get("name") or ""),
        "server_sponsor": ", ".join(str(x) for x in (srv.get("location"), srv.get("country")) if x),
        "server_host": str(srv.get("host") or ""),
        "distance_km": None,
        "latency_ms": _as_float(ping.get("latency")),
        "jitter_ms": _as_float(ping.get("jitter")),
        "min_ms": _as_float(ping.get("low")),
        "max_ms": _as_float(ping.get("high")),
        "download_mbps": _bytes_per_sec_to_mbps(dl.get("bandwidth")),
        "upload_mbps": _bytes_per_sec_to_mbps(ul.get("bandwidth")),
        "packet_loss_pct": _as_float(data.get("packetLoss")),
        "duration_ms": int(elapsed) if elapsed else None,
        "isp": str(data.get("isp") or ""),
        "ip": str(iface.get("externalIp") or ""),
        "raw": raw if isinstance(raw, str) else json.dumps(data),
    }


def parse_result_json(raw):
    """Parse a measurement result from either supported binary.

    speedtest-go results carry a "servers" list; the Ookla CLI returns a
    single object with "download" and "ping" blocks. Anything else raises
    ValueError.
    """
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    data = json.loads(raw) if isinstance(raw, str) else raw
    if isinstance(data, dict) and isinstance(data.get("servers"), list):
        return parse_speedtest_json(raw)
    if isinstance(data, dict) and "download" in data and "ping" in data:
        return _parse_ookla_json(data, raw)
    raise ValueError(
        "Unrecognized speedtest result schema "
        "(expected speedtest-go 'servers' list or Ookla 'download'/'ping' object)"
    )


# FreeBSD `ping -q` summary lines
RE_PING_SUMMARY = re.compile(
    r"(\d+) packets transmitted, (\d+)(?: packets)? received(?:, \+\d+ duplicates)?, ([\d.]+)% packet loss"
)
RE_PING_RTT = re.compile(
    r"(?:round-trip|rtt) min/avg/max/(?:stddev|mdev) = ([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+) ms"
)


def run_ping(target, count=DEFAULT_PING_COUNT, timeout=None):
    """Run a FreeBSD ICMP ping (`/sbin/ping -c <n> -q <target>`) and parse it.

    Returns {'ping_avg_ms', 'ping_min_ms', 'ping_max_ms', 'ping_loss_pct'} —
    the rtt fields are None on 100% loss (no rtt summary line). Returns None
    on subprocess error/timeout or unparseable output. Never uses a shell;
    the target comes from the validated config (Mask ^[A-Za-z0-9._-]+$).
    """
    count = max(MIN_PING_COUNT, min(int(count), MAX_PING_COUNT))
    if timeout is None:
        timeout = count + 10  # 1s per packet + slack
    try:
        proc = subprocess.run(
            ["/sbin/ping", "-c", str(count), "-q", str(target)],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None

    out = proc.stdout or ""
    m_loss = RE_PING_SUMMARY.search(out)
    if not m_loss:
        # non-zero exit with garbage output (e.g. unknown host) -> no result
        return None
    loss = float(m_loss.group(3))
    m_rtt = RE_PING_RTT.search(out)
    if m_rtt:
        mn, avg, mx = float(m_rtt.group(1)), float(m_rtt.group(2)), float(m_rtt.group(3))
    else:
        mn = avg = mx = None
    return {
        "ping_avg_ms": avg,
        "ping_min_ms": mn,
        "ping_max_ms": mx,
        "ping_loss_pct": loss,
    }


def finalize_row(row, cfg):
    """Merge ICMP ping results into a parsed speedtest row (both binary kinds).

    Ping fields are None when ping is disabled or the ping failed; the
    speedtest-binary fields are never touched and raw stays the speedtest
    JSON only.
    """
    if getattr(cfg, "ping_enabled", False):
        ping_res = run_ping(getattr(cfg, "ping_target", DEFAULT_PING_TARGET), getattr(cfg, "ping_count", DEFAULT_PING_COUNT))
        row.update(ping_res if ping_res else {k: None for k in PING_COLUMNS})
    else:
        row.update({k: None for k in PING_COLUMNS})
    return row


def run_speedtest(cfg, lock_path=None):
    """Run one measurement under an exclusive non-blocking flock.

    The same lock file is used by the daemon and by `manage.py test-now`, so a
    manual test never runs concurrently with the scheduled one.
    The binary is validated and detected (cached) first, so a misconfigured
    binary produces a clear RuntimeError that lands in the daemon log /
    test-now result. Returns the parsed row dict.
    """
    lock_path = lock_path or LOCK_FILE
    binary_info = detect_binary(cfg.binary, cfg)
    cmd = build_cmd(binary_info["path"], binary_info["kind"], cfg.server_id, binary_info["accept_flags"])

    lock_dir = os.path.dirname(lock_path)
    if lock_dir:
        os.makedirs(lock_dir, exist_ok=True)

    lock_fh = open(lock_path, "a+")
    try:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("another speedtest run is already in progress")

        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=cfg.timeout_seconds)
        except FileNotFoundError:
            raise RuntimeError(f"speedtest binary not found: {cfg.binary}")
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"speedtest timed out after {cfg.timeout_seconds}s")

        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            out_text = ((proc.stdout or b"") + b"\n" + (proc.stderr or b"")).decode("utf-8", errors="replace")
            # Ookla CLI exits 173 ("Limit reached: Too many requests") when run
            # too often; speedtest-go has no CLI-side limit.
            rate_limited = (
                proc.returncode == 173
                or "Limit reached" in out_text
                or "Too many requests" in out_text
            )
            raise SpeedtestError(
                f"speedtest exited with code {proc.returncode}: {err[:300]}",
                rate_limited=rate_limited,
            )

        # speedtest result + optional ICMP ping, merged into one row.
        # If the speedtest binary failed we never get here — no row is
        # inserted at all (ping-only rows are NOT stored; DL/UL are primary).
        return finalize_row(parse_result_json(proc.stdout), cfg)
    finally:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
        except OSError:
            pass
        lock_fh.close()


def ensure_schema(conn):
    """Idempotent migration: ALTER TABLE metrics adding any missing ping_*
    columns (databases created by os-speedtest 0.1.0 predate them)."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(metrics)").fetchall()}
    for col in PING_COLUMNS:
        if col not in existing:
            conn.execute(f"ALTER TABLE metrics ADD COLUMN {col} REAL")
    conn.commit()


def db_connect(db_path=None):
    """Open the metrics SQLite DB in WAL mode and ensure the schema exists."""
    db_path = db_path or DB_PATH
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    conn = sqlite3.connect(db_path, timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(SCHEMA)
    ensure_schema(conn)
    return conn


def insert_row(conn, row):
    """Insert one parsed metrics row; returns the new row id."""
    cols = [c for c in METRIC_COLUMNS if c in row]
    sql = "INSERT INTO metrics (%s) VALUES (%s)" % (
        ",".join(cols),
        ",".join("?" for _ in cols),
    )
    cur = conn.execute(sql, [row.get(c) for c in cols])
    conn.commit()
    return cur.lastrowid


def prune(conn, retention_days, now=None):
    """Delete rows older than retention_days; returns number of deleted rows."""
    now = int(now if now is not None else time.time())
    cutoff = now - int(retention_days) * 86400
    cur = conn.execute("DELETE FROM metrics WHERE ts < ?", (cutoff,))
    conn.commit()
    return cur.rowcount or 0


def query(conn, since=0, until=0, limit=DEFAULT_QUERY_LIMIT, offset=0, order="desc"):
    """Query metrics rows (without the raw JSON blob) plus total count."""
    clauses = []
    params = []
    if since:
        clauses.append("ts >= ?")
        params.append(int(since))
    if until:
        clauses.append("ts <= ?")
        params.append(int(until))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""

    limit = int(limit) if limit else DEFAULT_QUERY_LIMIT
    limit = max(1, min(limit, MAX_QUERY_LIMIT))
    offset = max(0, int(offset))
    order_sql = "ASC" if str(order).strip().lower() == "asc" else "DESC"

    cols = ",".join(["id"] + list(QUERY_COLUMNS))
    sql = f"SELECT {cols} FROM metrics{where} ORDER BY ts {order_sql}, id {order_sql} LIMIT ? OFFSET ?"
    rows = [dict(r) for r in conn.execute(sql, [*params, limit, offset]).fetchall()]
    total = int(conn.execute(f"SELECT COUNT(*) FROM metrics{where}", params).fetchone()[0])
    return {"rows": rows, "total": total}


LAST_FIELDS = (
    "ts", "ts_iso", "download_mbps", "upload_mbps", "latency_ms", "jitter_ms",
    "packet_loss_pct", "ping_avg_ms", "ping_loss_pct", "server_name", "server_id", "isp",
)


def export_csv(conn, since=0, until=0):
    """Export the full measurement log as RFC 4180 CSV (header row included).

    Columns: id + QUERY_COLUMNS (the raw JSON blob never leaves the DB).
    Ordered by ts ASC, id ASC so the file reads chronologically.
    NULL values become empty fields. Returns (csv_text, row_count).
    """
    clauses = []
    params = []
    if since:
        clauses.append("ts >= ?")
        params.append(int(since))
    if until:
        clauses.append("ts <= ?")
        params.append(int(until))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""

    cols = ["id"] + list(QUERY_COLUMNS)
    sql = f"SELECT {','.join(cols)} FROM metrics{where} ORDER BY ts ASC, id ASC"
    buf = io.StringIO()
    writer = csv.writer(buf)  # default lineterminator \r\n (RFC 4180 / Excel)
    writer.writerow(cols)
    count = 0
    for row in conn.execute(sql, params):
        writer.writerow(["" if row[c] is None else row[c] for c in cols])
        count += 1
    return buf.getvalue(), count


def stats(conn, schedule=None):
    """Aggregate statistics over all stored metrics, plus the latest row,
    the configured cron schedule, and detected binary info."""
    head = conn.execute(
        "SELECT COUNT(*) AS cnt, MIN(ts) AS first_ts, MAX(ts) AS last_ts FROM metrics"
    ).fetchone()
    agg = conn.execute(
        """
        SELECT AVG(download_mbps) AS dl_avg, MAX(download_mbps) AS dl_max, MIN(download_mbps) AS dl_min,
               AVG(upload_mbps) AS ul_avg, MAX(upload_mbps) AS ul_max, MIN(upload_mbps) AS ul_min,
               AVG(latency_ms) AS lat_avg, MAX(latency_ms) AS lat_max, MIN(latency_ms) AS lat_min,
               AVG(jitter_ms) AS jit_avg, MAX(jitter_ms) AS jit_max,
               AVG(packet_loss_pct) AS loss_avg, MAX(packet_loss_pct) AS loss_max,
               AVG(ping_avg_ms) AS ping_avg, MIN(ping_avg_ms) AS ping_min, MAX(ping_avg_ms) AS ping_max,
               AVG(ping_loss_pct) AS ping_loss_avg, MAX(ping_loss_pct) AS ping_loss_max
        FROM metrics
        """
    ).fetchone()
    day_ago = int(time.time()) - 86400
    day = conn.execute(
        """
        SELECT AVG(download_mbps) AS dl_avg, MAX(download_mbps) AS dl_max,
               AVG(upload_mbps) AS ul_avg, MAX(upload_mbps) AS ul_max,
               AVG(latency_ms) AS lat_avg, MAX(latency_ms) AS lat_max
        FROM metrics WHERE ts >= ?
        """,
        (day_ago,),
    ).fetchone()
    result = {
        "total": int(head["cnt"] or 0),
        "first_ts": head["first_ts"],
        "last_ts": head["last_ts"],
        "avg_download_mbps": agg["dl_avg"],
        "max_download_mbps": agg["dl_max"],
        "min_download_mbps": agg["dl_min"],
        "avg_upload_mbps": agg["ul_avg"],
        "max_upload_mbps": agg["ul_max"],
        "min_upload_mbps": agg["ul_min"],
        "avg_latency_ms": agg["lat_avg"],
        "max_latency_ms": agg["lat_max"],
        "min_latency_ms": agg["lat_min"],
        "avg_jitter_ms": agg["jit_avg"],
        "max_jitter_ms": agg["jit_max"],
        "avg_packet_loss_pct": agg["loss_avg"],
        "max_packet_loss_pct": agg["loss_max"],
        "avg_ping_ms": agg["ping_avg"],
        "min_ping_ms": agg["ping_min"],
        "max_ping_ms": agg["ping_max"],
        "avg_ping_loss_pct": agg["ping_loss_avg"],
        "max_ping_loss_pct": agg["ping_loss_max"],
        "avg_download_mbps_24h": day["dl_avg"],
        "max_download_mbps_24h": day["dl_max"],
        "avg_upload_mbps_24h": day["ul_avg"],
        "max_upload_mbps_24h": day["ul_max"],
        "avg_latency_ms_24h": day["lat_avg"],
        "max_latency_ms_24h": day["lat_max"],
        "schedule": schedule,
        "last": None,
        "binary": _read_binary_info(),
    }
    last_row = conn.execute(
        "SELECT %s FROM metrics ORDER BY ts DESC, id DESC LIMIT 1" % ",".join(LAST_FIELDS)
    ).fetchone()
    if last_row is not None:
        result["last"] = {k: last_row[k] for k in LAST_FIELDS}
    return result
