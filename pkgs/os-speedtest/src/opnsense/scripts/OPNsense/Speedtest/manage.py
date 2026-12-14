#!/usr/local/bin/python3
"""CLI management helper invoked by configd actions for os-speedtest.

Subcommands: query, export, stats, prune, test-now.

Request transport (two modes):
  - configd flow (no argv): the PHP controller staged a request payload to
    /var/db/os-speedtest/request_<cmd>.json (mode 0600) containing
    {"cmd": ..., "request_id": <uuid4 nonce>, "params": {...}}. This avoids
    configd's single-%s parameter mismatch (TypeError('Parameter mismatch')
    when more params are passed than placeholders — the command never runs)
    and its 4KB socket-message limit.
  - manual CLI flow (argv): --req <nonce> --since .. --until .. --limit ..
    --offset .. --order .. flags are parsed directly.

Every command validates the request_id nonce (^[0-9a-f-]{36}$) and the params,
writes its full result payload to /var/db/os-speedtest/<cmd>_result.json
(mode 0600, stamped with cmd + request_id) and prints only a tiny ack on
stdout — configd truncates script_output at 4096 bytes (a learned bug), so
large payloads must NEVER travel through stdout. On validation failure an
error result file carrying the request_id is written and the exit code is
non-zero.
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


def _load_staged(cmd):
    """Read + consume the staged request_<cmd>.json written by the controller.

    Returns (request_id, params, error). Exactly one of params/error is not
    None. A MISSING file is not an error (manual invocation without staging)
    — params default to {} with request_id None. A malformed file IS an error.
    """
    path = core.request_file_path(cmd)
    if not os.path.exists(path):
        return None, {}, None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        return None, None, f"Unreadable staged request for '{cmd}': {exc}"

    # The staged request is consumed exactly once.
    try:
        os.unlink(path)
    except OSError:
        pass

    if not isinstance(data, dict):
        return None, None, f"Invalid staged request payload for '{cmd}' (not an object)"

    raw_id = data.get("request_id")
    request_id = None
    if isinstance(raw_id, str) and raw_id.strip():
        try:
            request_id = core.parse_nonce(raw_id)
        except ValueError as exc:
            # keep the raw value for attribution in the error result
            return raw_id.strip().lower(), None, str(exc)

    if data.get("cmd") not in (None, cmd):
        return request_id, None, f"Staged request cmd mismatch: {data.get('cmd')!r} != {cmd!r}"

    params = data.get("params")
    if params is None or (isinstance(params, list) and not params):
        # PHP json_encode([]) can arrive as an empty list — treat as {}
        params = {}
    if not isinstance(params, dict):
        return request_id, None, f"Staged request 'params' for '{cmd}' must be an object"

    return request_id, params, None


def _resolve_request(cmd, argv):
    """Return (request_id, params).

    argv non-empty -> CLI flag mode. Otherwise -> staged request file mode;
    a validation failure there emits an error result (with request_id when
    known) and exits non-zero.
    """
    if argv:
        request_id, rest = _parse_req(argv)
        return request_id, {"_argv": rest}
    request_id, params, error = _load_staged(cmd)
    if error is not None:
        _emit_result(cmd, {"status": "error", "message": error}, request_id=request_id)
        sys.exit(1)
    return request_id, params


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


def _query_params(params):
    """Validate the query params (shared by CLI and staged mode)."""
    argv = params.get("_argv")
    if argv is not None:
        parser = argparse.ArgumentParser(prog="manage.py query")
        parser.add_argument("--since", default="0")
        parser.add_argument("--until", default="0")
        parser.add_argument("--limit", default=str(core.DEFAULT_QUERY_LIMIT))
        parser.add_argument("--offset", default="0")
        parser.add_argument("--order", default="desc", choices=["asc", "desc"])
        args = parser.parse_args(argv)
        params = {
            "since": args.since,
            "until": args.until,
            "limit": args.limit,
            "offset": args.offset,
            "order": args.order,
        }

    since = core.parse_uint(params.get("since", 0), "since", 0, 9999999999)
    until = core.parse_uint(params.get("until", 0), "until", 0, 9999999999)
    limit = core.parse_uint(params.get("limit", core.DEFAULT_QUERY_LIMIT), "limit", 1, core.MAX_QUERY_LIMIT)
    offset = core.parse_uint(params.get("offset", 0), "offset", 0, 100000000)
    order = str(params.get("order", "desc")).strip().lower()
    if order not in ("asc", "desc"):
        raise ValueError(f"Invalid order parameter: '{params.get('order')}' (must be 'asc' or 'desc')")
    return since, until, limit, offset, order


def _cmd_query(argv):
    staged_mode = not argv
    request_id, params = _resolve_request("query", argv)
    try:
        since, until, limit, offset, order = _query_params(params)
    except ValueError as exc:
        if staged_mode:
            # validation failure in the configd flow: error result carrying the
            # request_id (so the controller can attribute it) + non-zero exit
            _emit_result("query", {"status": "error", "message": str(exc)}, request_id=request_id)
            sys.exit(1)
        raise  # manual CLI mode: surface the ValueError to the caller

    conn = core.db_connect()
    try:
        res = core.query(conn, since=since, until=until, limit=limit, offset=offset, order=order)
    finally:
        conn.close()

    res["status"] = "ok"
    _emit_result("query", res, request_id=request_id)


def _cmd_export(argv):
    staged_mode = not argv
    request_id, params = _resolve_request("export", argv)
    if params.get("_argv") is not None:
        parser = argparse.ArgumentParser(prog="manage.py export")
        parser.add_argument("--since", default="0")
        parser.add_argument("--until", default="0")
        args = parser.parse_args(params["_argv"])
        params = {"since": args.since, "until": args.until}
    try:
        since = core.parse_uint(params.get("since", 0), "since", 0, 9999999999)
        until = core.parse_uint(params.get("until", 0), "until", 0, 9999999999)
    except ValueError as exc:
        if staged_mode:
            _emit_result("export", {"status": "error", "message": str(exc)}, request_id=request_id)
            sys.exit(1)
        raise

    conn = core.db_connect()
    try:
        # Full log by default; optional since/until epoch bounds. The CSV is
        # written to export.csv (0600) — the PHP controller streams that file
        # to the browser, because configd truncates script_output at 4096 bytes.
        path, rows, nbytes = core.write_export_csv(conn, since=since, until=until)
    finally:
        conn.close()
    _emit_result("export", {
        "status": "ok",
        "path": path,
        "rows": rows,
        "bytes": nbytes,
        "since": since,
        "until": until,
    }, request_id=request_id)


def _cmd_stats(argv):
    request_id, _params = _resolve_request("stats", argv)
    cfg = core.load_config()
    conn = core.db_connect()
    try:
        st = core.stats(conn, schedule=cfg.schedule)
    finally:
        conn.close()
    st["db_size_bytes"] = os.path.getsize(core.DB_PATH) if os.path.exists(core.DB_PATH) else 0
    st["status"] = "ok"
    _emit_result("stats", st, request_id=request_id)


def _cmd_prune(argv):
    request_id, _params = _resolve_request("prune", argv)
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
    request_id, _params = _resolve_request("test-now", argv)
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
        "server_id": row.get("server_id"),
        "server_name": row.get("server_name"),
        "row": {k: row.get(k) for k in core.QUERY_COLUMNS},
    }, request_id=request_id)


def main():
    if len(sys.argv) < 2:
        _emit_result("unknown", {"status": "error", "message": "Missing command"})
        sys.exit(1)

    cmd = sys.argv[1]
    argv = sys.argv[2:]
    rc = 0

    try:
        if cmd == "query":
            _cmd_query(argv)
        elif cmd == "export":
            _cmd_export(argv)
        elif cmd == "stats":
            _cmd_stats(argv)
        elif cmd == "prune":
            _cmd_prune(argv)
        elif cmd == "test-now":
            _cmd_test_now(argv)
        else:
            _emit_result(cmd, {"status": "error", "message": f"Unknown command: {cmd}"})
            rc = 1
    except SystemExit:
        raise
    except Exception as exc:
        _emit_result(cmd, {"status": "error", "message": str(exc)})
        rc = 1

    sys.exit(rc)


if __name__ == "__main__":
    main()
