#!/usr/local/bin/python3
"""CLI management helper invoked by configd actions for os-speedtest.

Subcommands: query, stats, prune, test-now. Every command accepts a leading
--req <nonce> (uuid4 shape, validated as ^[0-9a-f-]{36}$) which is echoed back
as "request_id" in the result payload so the PHP side can reject stale result
files from earlier requests.

Every command writes its full result payload to
/var/db/os-speedtest/<cmd>_result.json (mode 0600) and prints only a tiny ack
on stdout — configd truncates script_output at 4096 bytes (a learned bug), so
large payloads must NEVER travel through stdout; the PHP controller reads the
result file and only trusts payloads carrying "cmd" == <cmd> and the matching
"request_id".
"""

import argparse
import json
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import speedtest_core as core


def _parse_req(argv):
    """Extract and validate a leading --req <nonce> from argv.

    Returns (nonce_or_None, remaining_argv). Accepts both '--req <value>'
    and '--req=<value>'.
    """
    nonce = None
    rest = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--req" and i + 1 < len(argv):
            nonce = core.parse_nonce(argv[i + 1])
            i += 2
            continue
        if arg.startswith("--req="):
            nonce = core.parse_nonce(arg.split("=", 1)[1])
            i += 1
            continue
        rest.append(arg)
        i += 1
    return nonce, rest


def _emit_result(cmd, payload, request_id=None):
    """Write the full result payload to <cmd>_result.json (0600) and print a tiny ack."""
    payload = dict(payload)
    payload["cmd"] = cmd
    if request_id is not None:
        payload["request_id"] = request_id
    path = core.result_path(cmd)
    os.makedirs(core.STATE_DIR, mode=0o755, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    # Tiny ack only — never a large stdout payload (configd truncates at 4096 bytes).
    ack = {"cmd": cmd, "status": payload.get("status", "ok")}
    if request_id is not None:
        ack["request_id"] = request_id
    print(json.dumps(ack))


def _cmd_query(argv):
    request_id, argv = _parse_req(argv)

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
    _emit_result("query", res, request_id=request_id)


def _cmd_stats(argv):
    request_id, _argv = _parse_req(argv)
    conn = core.db_connect()
    try:
        st = core.stats(conn)
    finally:
        conn.close()
    st["db_size_bytes"] = os.path.getsize(core.DB_PATH) if os.path.exists(core.DB_PATH) else 0
    st["status"] = "ok"
    _emit_result("stats", st, request_id=request_id)


def _cmd_prune(argv):
    request_id, _argv = _parse_req(argv)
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
    }, request_id=request_id)


def _cmd_test_now(argv):
    request_id, _argv = _parse_req(argv)
    cfg = core.load_config()
    try:
        # Same flock as the daemon: a manual test never overlaps a scheduled run.
        # run_speedtest validates + detects the configured binary (speedtest-go
        # or Ookla) and parses whichever schema it emits. On failure no row is
        # inserted; rate-limited failures are flagged in the result JSON.
        row = core.run_speedtest(cfg)
    except Exception as exc:
        payload = {"status": "error", "message": str(exc)}
        if getattr(exc, "rate_limited", False):
            payload["rate_limited"] = True
        _emit_result("test-now", payload, request_id=request_id)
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
    }, request_id=request_id)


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
            _cmd_stats(argv)
        elif cmd == "prune":
            _cmd_prune(argv)
        elif cmd == "test-now":
            _cmd_test_now(argv)
        else:
            _emit_result(cmd, {"status": "error", "message": f"Unknown command: {cmd}"})
    except Exception as exc:
        _emit_result(cmd, {"status": "error", "message": str(exc)})


if __name__ == "__main__":
    main()
