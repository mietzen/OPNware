#!/usr/local/bin/python3
"""Core domain logic for os-speedtest: config loading, speedtest-go JSON
parsing, single-test execution under flock, and the SQLite metrics store."""

from dataclasses import dataclass
from datetime import datetime
import fcntl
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
DEFAULT_INTERVAL_MINUTES = 60
DEFAULT_RETENTION_DAYS = 30
DEFAULT_TIMEOUT_SECONDS = 180
DEFAULT_QUERY_LIMIT = 1000
MAX_QUERY_LIMIT = 5000

MIN_INTERVAL_MINUTES = 5
MAX_INTERVAL_MINUTES = 1440
MIN_RETENTION_DAYS = 1
MAX_RETENTION_DAYS = 3650
MIN_TIMEOUT_SECONDS = 30
MAX_TIMEOUT_SECONDS = 600

# Strict non-negative integer validation for configd parameters
RE_INT = re.compile(r"^[0-9]+$")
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
    "isp",
    "ip",
    "raw",
)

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
    isp TEXT,
    ip TEXT,
    raw TEXT
);
CREATE INDEX IF NOT EXISTS idx_metrics_ts ON metrics(ts);
"""


@dataclass
class PluginConfig:
    enabled: bool = True
    interval_minutes: int = DEFAULT_INTERVAL_MINUTES
    retention_days: int = DEFAULT_RETENTION_DAYS
    binary: str = DEFAULT_BINARY
    server_id: str = ""
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS


def _clamp(value, lo, hi, fallback):
    try:
        val = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(lo, min(hi, val))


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
    cfg.interval_minutes = _clamp(
        gen.findtext("interval_minutes"), MIN_INTERVAL_MINUTES, MAX_INTERVAL_MINUTES, DEFAULT_INTERVAL_MINUTES
    )
    cfg.retention_days = _clamp(
        gen.findtext("retention_days"), MIN_RETENTION_DAYS, MAX_RETENTION_DAYS, DEFAULT_RETENTION_DAYS
    )
    cfg.binary = (gen.findtext("binary") or "").strip() or DEFAULT_BINARY
    cfg.server_id = (gen.findtext("server_id") or "").strip()
    cfg.timeout_seconds = _clamp(
        gen.findtext("timeout_seconds"), MIN_TIMEOUT_SECONDS, MAX_TIMEOUT_SECONDS, DEFAULT_TIMEOUT_SECONDS
    )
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


def result_path(cmd):
    """Return the per-command result file path (cmd sanitized to [a-z0-9-])."""
    safe = str(cmd or "").strip().lower()
    if not RE_CMD_SAFE.match(safe):
        raise ValueError(f"Invalid command name '{cmd}'")
    # Resolve against the *current* STATE_DIR so tests can relocate it.
    return os.path.join(STATE_DIR, f"{safe}_result.json")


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


def _parse_timestamp(txt):
    """Parse speedtest-go's 'YYYY-MM-DD HH:MM:SS.mmm' timestamp to (epoch, iso)."""
    now = int(time.time())
    if not txt:
        return now, datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S")
    cleaned = str(txt).strip()
    try:
        dt = datetime.strptime(cleaned.split(".")[0].split("+")[0].rstrip("Z"), "%Y-%m-%d %H:%M:%S")
        return int(dt.timestamp()), dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return now, datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S")


def parse_speedtest_json(raw):
    """Parse speedtest-go v1.8.x '--json' output into a metrics row dict.

    Schema (speedtest-go v1.8.x):
      {"timestamp": "YYYY-MM-DD HH:MM:SS.mmm",
       "user_info": {"IP":..., "Lat":..., "Lon":..., "Isp":..., "Country":...},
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
    user = data.get("user_info") or {}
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

    ts, ts_iso = _parse_timestamp(data.get("timestamp"))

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


def run_speedtest(cfg, lock_path=None):
    lock_path = lock_path or LOCK_FILE
    """Run one speedtest-go measurement under an exclusive non-blocking flock.

    The same lock file is used by the daemon and by `manage.py test-now`, so a
    manual test never runs concurrently with the scheduled one.
    Returns the parsed row dict; raises RuntimeError on failure.
    """
    lock_dir = os.path.dirname(lock_path)
    if lock_dir:
        os.makedirs(lock_dir, exist_ok=True)

    lock_fh = open(lock_path, "a+")
    try:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("another speedtest run is already in progress")

        cmd = [cfg.binary, "--json"]
        if cfg.server_id:
            cmd += ["--server", cfg.server_id]

        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=cfg.timeout_seconds)
        except FileNotFoundError:
            raise RuntimeError(f"speedtest binary not found: {cfg.binary}")
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"speedtest timed out after {cfg.timeout_seconds}s")

        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"speedtest-go exited with code {proc.returncode}: {err[:300]}")

        return parse_speedtest_json(proc.stdout)
    finally:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
        except OSError:
            pass
        lock_fh.close()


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


def stats(conn):
    """Aggregate statistics over all stored metrics."""
    head = conn.execute(
        "SELECT COUNT(*) AS cnt, MIN(ts) AS first_ts, MAX(ts) AS last_ts FROM metrics"
    ).fetchone()
    agg = conn.execute(
        """
        SELECT AVG(download_mbps) AS dl_avg, MAX(download_mbps) AS dl_max, MIN(download_mbps) AS dl_min,
               AVG(upload_mbps) AS ul_avg, MAX(upload_mbps) AS ul_max, MIN(upload_mbps) AS ul_min,
               AVG(latency_ms) AS lat_avg, MAX(latency_ms) AS lat_max, MIN(latency_ms) AS lat_min,
               AVG(jitter_ms) AS jit_avg, MAX(jitter_ms) AS jit_max,
               AVG(packet_loss_pct) AS loss_avg, MAX(packet_loss_pct) AS loss_max
        FROM metrics
        """
    ).fetchone()
    return {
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
    }
