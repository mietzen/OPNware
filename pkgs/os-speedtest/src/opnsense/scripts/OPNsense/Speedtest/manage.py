#!/usr/local/bin/python3
"""CLI management helper invoked by configd actions for os-speedtest.

Subcommands: query, stats, prune, test-now.

Every command writes its full result payload to
/var/db/os-speedtest/<cmd>_result.json (mode 0600) and prints only a tiny ack
on stdout — configd truncates script_output at 4096 bytes (a learned bug), so
large payloads must NEVER travel through stdout; the PHP controller reads the
result file and only trusts payloads carrying "cmd" == <cmd>.
"""

import argparse
import json
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import speedtest_core as core


def _emit_result(cmd, payload):
    """Write the full result payload to <cmd>_result.json (0600) and print a tiny ack."""
    payload = dict(payload)
    payload["cmd"] = cmd
    path = core.result_path(cmd)
    os.makedirs(core.STATE_DIR, mode=0o755, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    # Tiny ack only — never a large stdout payload (configd truncates at 4096 bytes).
    print(json.dumps({"cmd": cmd, "status": payload.get("status", "ok")}))


def _cmd_query(argv):
    parser = argparse.ArgumentParser(prog="manage.py query")
    parser.add_argument("--since", default="0")
    parser.add_argument("--until", default="0")
    parser.add_argument("--limit", default=str(core.DEFAULT_QUERY_LIMIT))
    parser.add_argument("--offset", default="0")
    parser.add_argument("--order", default="desc", choices=["asc", "desc"])
    args = parser.parse_args(argv)

    since = core.parse_uint(args.since, "since", 0, 9999999999)
    until = core.parse_uint(args.until, "until", 0, 9999999999)
    limit = core.parse_uint(args.limit, "limit", 1, core.MAX_QUERY_LIMIT)
    offset = core.parse_uint(args.offset, "offset", 0, 100000000)
    order = args.order

    conn = core.db_connect()
    try:
        res = core.query(conn, since=since, until=until, limit=limit, offset=offset, order=order)
    finally:
        conn.close()

    res["status"] = "ok"
    _emit_result("query", res)


def _cmd_stats():
    conn = core.db_connect()
    try:
        st = core.stats(conn)
    finally:
        conn.close()
    st["db_size_bytes"] = os.path.getsize(core.DB_PATH) if os.path.exists(core.DB_PATH) else 0
    st["status"] = "ok"
    _emit_result("stats", st)


def _cmd_prune():
    cfg = core.load_config()
    conn = core.db_connect()
    try:
        deleted = core.prune(conn, cfg.retention_days)
    finally:
        conn.close()
    _emit_result("prune", {
        "status": "ok",
        "deleted": deleted,
        "retention_days": cfg.retention_days,
    })


def _cmd_test_now():
    cfg = core.load_config()
    try:
        # Same flock as the daemon: a manual test never overlaps a scheduled run.
        row = core.run_speedtest(cfg)
    except Exception as exc:
        _emit_result("test-now", {"status": "error", "message": str(exc)})
        return

    conn = core.db_connect()
    try:
        core.insert_row(conn, row)
        core.prune(conn, cfg.retention_days)
    finally:
        conn.close()

    _emit_result("test-now", {
        "status": "ok",
        "message": "speedtest completed",
        "row": {k: row.get(k) for k in core.QUERY_COLUMNS},
    })


def main():
    if len(sys.argv) < 2:
        _emit_result("unknown", {"status": "error", "message": "Missing command"})
        return

    cmd = sys.argv[1]
    argv = sys.argv[2:]

    try:
        if cmd == "query":
            _cmd_query(argv)
        elif cmd == "stats":
            _cmd_stats()
        elif cmd == "prune":
            _cmd_prune()
        elif cmd == "test-now":
            _cmd_test_now()
        else:
            _emit_result(cmd, {"status": "error", "message": f"Unknown command: {cmd}"})
    except Exception as exc:
        _emit_result(cmd, {"status": "error", "message": str(exc)})


if __name__ == "__main__":
    main()
