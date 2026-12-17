"""Local reliability monitor for a deliberately controllable demo API."""
import argparse
import json
import math
import sqlite3
import threading
import time
import uuid
from triage.engine import triage
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, build_opener

MODES = {"healthy": (200, 0), "slow": (200, .65), "outage": (503, 0)}
THRESHOLD = 2
INDEX = Path(__file__).with_name("index.html").read_bytes()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Store:
    def __init__(self, filename):
        self.filename = filename
        Path(filename).parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS samples (
                id INTEGER PRIMARY KEY, time TEXT, status INTEGER, latency REAL, ok INTEGER, state TEXT
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, time TEXT, state TEXT, report TEXT
            );
            """)

    def connect(self):
        return sqlite3.connect(self.filename)

    def record(self, status, latency):
        timestamp, ok = now(), int(status == 200)
        state = "DOWN" if not ok else "SLOW" if latency >= 500 else "UP"
        with closing(self.connect()) as db, db:
            db.execute("INSERT INTO samples(time,status,latency,ok,state) VALUES(?,?,?,?,?)",
                       (timestamp, status, latency, ok, state))
            recent = db.execute("SELECT state FROM samples ORDER BY id DESC LIMIT ?", (THRESHOLD,)).fetchall()
            previous = db.execute("SELECT state FROM events ORDER BY id DESC LIMIT 1").fetchone()
            if recent == [(state,)] * THRESHOLD and previous != (state,):
                report = triage({"event_id": uuid.uuid4().hex, "state": state,
                                 "http_status": status, "latency_ms": round(latency)})
                db.execute("INSERT INTO events(time,state,report) VALUES(?,?,?)",
                           (timestamp, state, json.dumps(report)))

    def snapshot(self):
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            samples = db.execute("SELECT time,status,latency,ok FROM samples ORDER BY id DESC LIMIT 60").fetchall()
            events = db.execute("SELECT time,state,report FROM events ORDER BY id DESC LIMIT 10").fetchall()
        # Successful checks only: a quick HTTP 503 shouldn't lower the latency percentile.
        latencies = sorted(row[2] for row in samples if row[3])
        return {
            "state": events[0][1] if events else "CHECKING",
            "availability": round(100 * len(latencies) / len(samples), 1) if samples else None,
            "p95_ms": round(latencies[math.ceil(.95 * len(latencies)) - 1], 1) if latencies else None,
            "samples": [dict(zip(("time", "status", "ms", "ok"), row)) for row in reversed(samples)],
            "events": [{"time": t, "state": state, **json.loads(report)} for t, state, report in events],
        }


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, body, kind):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_json(self, status, obj):
        self.reply(status, json.dumps(obj).encode("utf-8"), "application/json")

    def do_GET(self):
        if self.path == "/":
            self.reply(200, INDEX, "text/html; charset=utf-8")
        elif self.path == "/api/status":
            self.send_json(200, {**self.server.store.snapshot(), "mode": self.server.mode})
        elif self.path == "/demo/health":
            mode = self.server.mode
            status, delay = MODES[mode]
            time.sleep(delay)
            self.send_json(status, {"mode": mode, "healthy": status == 200})
        else:
            self.send_json(404, {"error": "Not found"})

    def do_POST(self):
        # Custom header prevents a plain cross-origin browser form from changing the scenario.
        if self.headers.get("X-CloudPulse-Demo") != "1":
            self.send_json(403, {"error": "Demo header required"})
            return
        mode = self.path.removeprefix("/demo/mode/")
        if not self.path.startswith("/demo/mode/") or mode not in MODES:
            self.send_json(404, {"error": "Unknown mode"})
            return
        self.server.mode = mode
        self.send_json(200, {"mode": mode})

    def log_message(self, format, *args):
        pass


def run_probe(server, stop, interval):
    # No arbitrary URLs, proxies, or external targets.
    opener = build_opener(ProxyHandler({}))
    target = f"http://127.0.0.1:{server.server_port}/demo/health"
    while not stop.is_set():
        started = time.monotonic()
        try:
            with opener.open(target, timeout=2) as result:
                result.read()
                status = result.status
        except HTTPError as exc:
            status = exc.code
            exc.close()
        except (URLError, OSError):
            status = None
        server.store.record(status, round((time.monotonic() - started) * 1000, 2))
        stop.wait(interval)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", choices=("127.0.0.1", "0.0.0.0"), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--db", default="data/cloudpulse.sqlite3")
    parser.add_argument("--interval", type=float, default=2)
    args = parser.parse_args()
    if not math.isfinite(args.interval) or args.interval < .05:
        parser.error("--interval must be finite and at least 0.05 seconds")
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        server.store, server.mode = Store(args.db), "healthy"
        stop = threading.Event()
        probe = threading.Thread(target=run_probe, args=(server, stop, args.interval), daemon=True)
        probe.start()
        print(f"Open http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            probe.join(3)


if __name__ == "__main__":
    main()
