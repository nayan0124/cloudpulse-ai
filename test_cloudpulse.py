import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from cloudpulse import RETAIN_EVENTS, RETAIN_SAMPLES, MAINTENANCE_INTERVAL, Store
from contextlib import closing
from triage.engine import triage
from triage.handler import process

ENTRY = json.loads(Path("examples/eventbridge.json").read_text())[0]
EVENT = {"source": ENTRY["Source"], "detail-type": ENTRY["DetailType"], "detail": json.loads(ENTRY["Detail"])}


class AdapterTests(unittest.TestCase):
    def test_ambiguous_outage_cites_evidence_and_abstains(self):
        report = triage(EVENT["detail"])
        gap = report["evidence_gap"]
        self.assertEqual([h["evidence_ids"] for h in gap["hypotheses"]], [["outage-demo-01"]] * 2)
        self.assertIn("unconfirmed", gap["conclusion"])
        self.assertEqual(gap["mode"], "read-only recommendation")
        self.assertTrue(report["requires_human_review"])

    def test_additional_trace_changes_discriminating_check(self):
        detail = {**EVENT["detail"], "trace": {"id": "trace-42", "first_error": "dependency"}}
        gap = triage(detail)["evidence_gap"]
        self.assertIn("trace-42", gap["hypotheses"][1]["evidence_ids"])
        self.assertIn("unconfirmed", gap["conclusion"])
        self.assertIn("another service", gap["next_test"])

    def test_bedrock_and_fallback_keep_fixed_severity(self):
        class Bedrock:
            def converse(self, **request):
                assert request["modelId"] == "test-model"
                assert "toolConfig" not in request
                return {"output": {"message": {"content": [{"text": "The demo API returned HTTP 503."}]}}}
        model = Bedrock()
        self.assertEqual(triage(EVENT["detail"], model, "test-model")["summary_source"], "bedrock")
        model.converse = lambda **_: {}
        report = triage(EVENT["detail"], model, "test-model")
        self.assertEqual((report["summary_source"], report["severity"]), ("rules_fallback", "HIGH"))

    def test_dynamodb_conditional_write(self):
        class Duplicate(Exception):
            pass
        class Table:
            meta = SimpleNamespace(client=SimpleNamespace(
                exceptions=SimpleNamespace(ConditionalCheckFailedException=Duplicate)))
            item = None
            def put_item(self, Item, ConditionExpression):
                assert ConditionExpression == "attribute_not_exists(event_id)"
                if self.item is not None:
                    raise Duplicate
                self.item = Item
        table = Table()
        self.assertEqual(process(EVENT, table)["outcome"], "stored")
        self.assertEqual(process(EVENT, table)["outcome"], "duplicate")
        self.assertIn("evidence_gap", json.loads(table.item["report"]))

    def test_malformed_event_rejected(self):
        with self.assertRaises(ValueError):
            triage({**EVENT["detail"], "http_status": 200})


class HistoryTests(unittest.TestCase):
    def test_cursor_pages_and_state_filter(self):
        with tempfile.TemporaryDirectory() as local:
            store = Store(Path(local) / "history.sqlite")
            for status, latency in ((200, 3), (503, 5), (200, 600), (200, 7)):
                for _ in range(2):
                    store.record(status, latency)
            first = store.history(limit=2)
            second = store.history(limit=2, before=first["next_before"])
            self.assertEqual([e["state"] for e in first["events"] + second["events"]],
                             ["UP", "SLOW", "DOWN", "UP"])
            self.assertIsNone(second["next_before"])
            self.assertEqual([e["state"] for e in store.history(state="DOWN")["events"]], ["DOWN"])

    def test_periodic_retention_keeps_recent_evidence(self):
        with tempfile.TemporaryDirectory() as local:
            store = Store(Path(local) / "history.sqlite")
            sample_max = ((RETAIN_SAMPLES + 2 * MAINTENANCE_INTERVAL) // MAINTENANCE_INTERVAL) * MAINTENANCE_INTERVAL
            with closing(store.connect()) as db, db:
                db.executemany("INSERT INTO samples(time,status,latency,ok,state) VALUES('now',200,2,1,'UP')",
                               [()] * (sample_max - 1))
                db.executemany("INSERT INTO events(time,state,report) VALUES('now','UP','{}')",
                               [()] * (RETAIN_EVENTS + 8))
            store.record(200, 2)
            with closing(store.connect()) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM samples").fetchone()[0], RETAIN_SAMPLES)
                self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], RETAIN_EVENTS)
            self.assertEqual(len(store.snapshot()["samples"]), 60)


class LiveDemoTests(unittest.TestCase):
    def test_local_dashboard_outage_slow_recovery_persist(self):
        with tempfile.TemporaryDirectory() as local:
            db = str(Path(local) / "data.sqlite")
            self.run_demo(db, True)
            self.run_demo(db, False)

    def run_demo(self, db, change_mode):
        with subprocess.Popen([sys.executable, "cloudpulse.py", "--port", "0",
                               "--interval", ".1", "--db", db], stdout=subprocess.PIPE, text=True) as p:
            try:
                address = p.stdout.readline().strip().removeprefix("Open ")
                with urlopen(address, timeout=2) as r:
                    self.assertIn("CloudPulse AI", r.read().decode())
                self.wait(address, "UP")
                if change_mode:
                    for query in ("limit=0", "state=UNKNOWN", "before=9223372036854775808", "limit=2&limit=3"):
                        with self.assertRaises(HTTPError) as error:
                            urlopen(address + "/api/incidents?" + query, timeout=2)
                        self.assertEqual(error.exception.code, 400)
                        error.exception.close()
                    with closing(sqlite3.connect(db)) as db_lock:
                        db_lock.execute("BEGIN IMMEDIATE")
                        self.wait_for_probe(address, "storage_degraded")
                        db_lock.rollback()
                    self.wait_for_probe(address, "recording")
                    for mode, state in (("outage", "DOWN"), ("slow", "SLOW"), ("healthy", "UP")):
                        req = Request(address + "/demo/mode/" + mode, method="POST",
                                      headers={"X-CloudPulse-Demo": "1"})
                        with urlopen(req, timeout=2) as r:
                            self.assertEqual(json.load(r)["mode"], mode)
                        self.wait(address, state)
                result = self.wait(address, "UP", history=True)
                self.assertEqual([event["state"] for event in result["events"]][:4],
                                 ["UP", "SLOW", "DOWN", "UP"])
                with urlopen(address + "/api/incidents?state=DOWN&limit=1", timeout=2) as r:
                    self.assertEqual(json.load(r)["events"][0]["state"], "DOWN")
                self.assertLess(result["availability"], 100)
                self.assertGreater(result["p95_ms"], 0)
                self.assertIn("evidence_gap", result["events"][2])
            finally:
                p.terminate()

    def wait_for_probe(self, address, status):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            with urlopen(address + "/api/status", timeout=2) as response:
                if json.load(response)["probe"]["status"] == status:
                    return
            time.sleep(.05)
        self.fail("Probe status not reached: " + status)

    def wait(self, address, desired, history=False):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            with urlopen(address + "/api/status", timeout=2) as response:
                data = json.load(response)
            if data and data["state"] == desired and (not history or len(data["events"]) >= 4):
                return data
            time.sleep(.05)
        self.fail("State not reached: " + desired)
