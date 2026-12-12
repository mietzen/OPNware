#!/usr/local/bin/python3
"""os-speedtest measurement daemon.

Runs one speedtest-go measurement immediately at startup and then every
interval_minutes. SIGTERM/SIGINT shut down cleanly, SIGHUP re-reads the
configuration. stdout carries [info]/[error] log lines which rc.d redirects
to /var/log/speedtest/daemon.log.
"""

from datetime import datetime
import os
import signal
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import speedtest_core as core


class SpeedtestDaemon:
    def __init__(self):
        self._stop = False
        self._reload = False
        self._cfg = core.load_config()

    def _log(self, level, msg):
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"{ts} [{level}] {msg}", flush=True)

    def _on_term(self, *_args):
        self._stop = True

    def _on_hup(self, *_args):
        self._reload = True

    def _maybe_reload(self):
        if not self._reload:
            return
        self._reload = False
        try:
            self._cfg = core.load_config()
            self._log("info", "Reloaded os-speedtest configuration")
        except Exception as exc:
            self._log("error", f"Failed to reload configuration: {exc}")

    def run_once(self):
        """Run a single measurement, store it, and prune old rows."""
        cfg = self._cfg
        try:
            row = core.run_speedtest(cfg)
        except Exception as exc:
            if getattr(exc, "rate_limited", False):
                # Ookla exit 173 "Limit reached: Too many requests" — skip this
                # measurement entirely (no row is stored; ping-only rows are
                # not a thing — DL/UL are the primary metrics).
                self._log("warn", f"speedtest rate-limited (exit 173), skipping this measurement: {exc}")
            else:
                self._log("error", f"speedtest run failed: {exc}")
            return None

        conn = core.db_connect()
        try:
            core.insert_row(conn, row)
            deleted = core.prune(conn, cfg.retention_days)
        finally:
            conn.close()

        dl = f"{row['download_mbps']:.2f}" if row["download_mbps"] is not None else "?"
        ul = f"{row['upload_mbps']:.2f}" if row["upload_mbps"] is not None else "?"
        lat = f"{row['latency_ms']:.1f}" if row["latency_ms"] is not None else "?"
        loss = f"{row['packet_loss_pct']:.2f}" if row["packet_loss_pct"] is not None else "?"
        self._log(
            "info",
            f"test done: dl={dl} Mbps ul={ul} Mbps latency={lat} ms loss={loss}% "
            f"server={row['server_name'] or row['server_id'] or 'auto'} ({row['ts_iso']})",
        )
        if deleted:
            self._log("info", f"pruned {deleted} rows older than {cfg.retention_days} days")
        return row

    def loop(self):
        self._log(
            "info",
            f"os-speedtest daemon started (interval={self._cfg.interval_minutes} min, "
            f"binary={self._cfg.binary}, server={self._cfg.server_id or 'auto'})",
        )
        # Validate + detect the configured binary up front so a misconfigured
        # path is logged immediately (and cached in binary_info.json).
        try:
            info = core.detect_binary(self._cfg.binary, self._cfg)
            self._log("info", f"using binary {info['path']} ({info['kind']} {info['version']})")
        except Exception as exc:
            self._log("error", f"binary check failed: {exc}")
        # Always measure once right at startup so the UI has data immediately.
        self.run_once()
        while not self._stop:
            interval_sec = self._cfg.interval_minutes * 60
            # Sleep in 1s slices so SIGTERM/SIGINT/SIGHUP stay responsive.
            slept = 0
            while slept < interval_sec and not self._stop:
                time.sleep(1)
                slept += 1
                if self._reload:
                    break
            if self._stop:
                break
            self._maybe_reload()
            self.run_once()
        self._log("info", "os-speedtest daemon stopping")


def main():
    daemon = SpeedtestDaemon()
    signal.signal(signal.SIGTERM, daemon._on_term)
    signal.signal(signal.SIGINT, daemon._on_term)
    signal.signal(signal.SIGHUP, daemon._on_hup)
    try:
        daemon.loop()
    except Exception as exc:
        daemon._log("error", f"fatal: {exc}")
        sys.exit(1)
    sys.exit(0)


if __name__ == "__main__":
    main()
