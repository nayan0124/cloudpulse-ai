import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from urllib.request import Request, urlopen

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
                    for mode, state in (("outage", "DOWN"), ("slow", "SLOW"), ("healthy", "UP")):
                        req = Request(address + "/demo/mode/" + mode, method="POST",
                                      headers={"X-CloudPulse-Demo": "1"})
                        with urlopen(req, timeout=2) as r:
                            self.assertEqual(json.load(r)["mode"], mode)
                        self.wait(address, state)
                result = self.wait(address, "UP", history=True)
                self.assertEqual([event["state"] for event in result["events"]][:4],
                                 ["UP", "SLOW", "DOWN", "UP"])
                self.assertLess(result["availability"], 100)
                self.assertGreater(result["p95_ms"], 0)
                self.assertIn("evidence_gap", result["events"][2])
            finally:
                p.terminate()

    def wait(self, address, desired, history=False):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            with urlopen(address + "/api/status", timeout=2) as response:
                data = json.load(response)
            if data and data["state"] == desired and (not history or len(data["events"]) >= 4):
                return data
            time.sleep(.05)
        self.fail("State not reached: " + desired)
