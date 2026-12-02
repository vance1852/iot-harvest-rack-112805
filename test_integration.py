"""联网联调：feed.py 回放器 + service.py 规划服务的真实 HTTP 端到端测试。"""

import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from threading import Thread
from urllib.request import Request, urlopen
from urllib.error import HTTPError

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from feed import Replay, read_trace
from service import Service, ServiceServer


def http_get(url):
    with urlopen(url, timeout=3) as reply:
        return json.load(reply)


def http_get_or_error(url):
    try:
        with urlopen(url, timeout=3) as reply:
            return reply.status, json.load(reply)
    except HTTPError as exc:
        return exc.code, json.load(exc)


def http_post(url, document):
    request = Request(url, data=json.dumps(document, ensure_ascii=False).encode(),
                      headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urlopen(request, timeout=3) as reply:
            return reply.status, json.load(reply)
    except HTTPError as exc:
        return exc.code, json.load(exc)


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        folder = Path(self.tmp.name)
        self.records = read_trace("fixtures/shift.ndjson")
        self.outbox = folder / "outbox.ndjson"
        self.snapshot = folder / "snapshot.json"
        self.feed = Replay(0, self.records, self.outbox)
        self.feed_thread = Thread(target=self.feed.serve_forever, args=(0.01,), daemon=True)
        self.feed_thread.start()
        self.upstream = f"http://127.0.0.1:{self.feed.server_port}"
        site = json.loads(Path("fixtures/site.json").read_text(encoding="utf-8"))
        from engine import load_site
        self.service = Service(load_site(site), self.snapshot, upstream=self.upstream)
        self.server = ServiceServer(0, self.service)
        self.api_thread = Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        self.api_thread.start()
        self.api = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.feed.shutdown()
        self.api_thread.join(timeout=2)
        self.feed_thread.join(timeout=2)
        self.server.server_close()
        self.feed.server_close()
        self.tmp.cleanup()

    def test_poll_drains_feed_and_persists_snapshot(self):
        # 分两轮续读，验证游标推进与断线续传
        first = self.service.poll_once()
        self.assertGreater(first, 0)
        self.assertEqual(self.service.poll_once(), 0)  # 已读尽
        health = http_get(self.api + "/health")
        self.assertEqual(health["cursor"], len(self.records))
        self.assertTrue(self.snapshot.exists())

    def test_http_views_reflect_evidence_rules(self):
        self.service.poll_once()
        slots = http_get(self.api + "/slots")
        # D 待证：RF、RR 双槽 held
        self.assertEqual(slots["RF"]["status"], "held")
        self.assertIn("D", slots["RF"]["racks"])
        self.assertEqual(slots["RR"]["status"], "held")
        # B 位置确认但绑扎未认领
        racks = http_get(self.api + "/racks")
        self.assertEqual(racks["B"]["location"], "confirmed")
        self.assertEqual(racks["B"]["lashing"], [])
        pending = {item["rack"] for item in http_get(self.api + "/pending")["items"]}
        self.assertEqual(pending, {"B", "D"})

    def test_plan_and_evaluation_endpoints(self):
        self.service.poll_once()
        plan = http_get(self.api + "/plan")
        self.assertEqual(plan["stop"], "D1")
        ops = {step["op"] for step in plan["steps"]}
        self.assertIn("verify_location", ops)
        evaluation = http_get(self.api + "/evaluation")
        stops = [s.get("stop") for s in evaluation["stages"] if s["stage"] == "after_unload"]
        self.assertEqual(stops, ["D1", "D2"])

    def test_handover_audit_chain(self):
        self.service.poll_once()
        handovers = http_get(self.api + "/handovers")["items"]
        corrected = next(h for h in handovers if h["status"] == "corrected")
        correction = next(h for h in handovers if h["status"] == "correction")
        self.assertEqual((corrected["rack"], correction["rack"]), ("D", "C"))
        self.assertEqual(correction["replaces"], corrected["id"])

    def test_rebase_to_new_vehicle(self):
        self.service.poll_once()
        new_site = copy.deepcopy(json.loads(Path("fixtures/site.json").read_text(encoding="utf-8")))
        new_site["vehicle"]["id"] = "V2"
        new_site["vehicle"]["front_min"] = 150
        new_site["route"] = ["D2"]
        status, payload = http_post(self.api + "/rebase", new_site)
        self.assertEqual(status, 200)
        self.assertEqual(payload["site"]["vehicle"]["id"], "V2")
        # 实际装卸状态随车交接
        self.assertIsNotNone(payload["racks"]["A"]["delivered"])

    def test_ingest_and_bad_requests(self):
        status, _ = http_post(self.api + "/ingest",
                              {"event": "scan", "values": ["B", "LR"]})
        self.assertEqual(status, 202)
        status, payload = http_post(self.api + "/ingest", {"nope": True})
        self.assertEqual(status, 400)
        status, payload = http_post(self.api + "/rebase", {"vehicle": {}})
        self.assertEqual(status, 400)
        status, _ = http_get_or_error(self.api + "/nope")
        self.assertEqual(status, 404)

    def test_next_shift_resumes_from_snapshot(self):
        self.service.poll_once()
        from engine import load_site
        site = load_site(json.loads(Path("fixtures/site.json").read_text(encoding="utf-8")))
        successor = Service(site, self.snapshot, upstream=None)
        self.assertEqual(successor.state["cursor"], len(self.records))
        pending = {item["rack"] for item in successor.view_payload("/pending")["items"]}
        self.assertEqual(pending, {"B", "D"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
