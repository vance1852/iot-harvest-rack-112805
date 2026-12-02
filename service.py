"""联网联调服务：轮询设备读口，驱动证据引擎，并暴露查询/计划/交接班 API。

对接关系：
- 上游 feed.py（或任何同形设备网关）：GET /observations?after=&limit= 续读，
  POST /outbox 发指令。本地记录发件不代表设备已完成，指令回执仍要走事件流认领。
- 本服务（stdlib http.server，零第三方依赖）：
    GET  /state                完整证据状态快照
    GET  /slots                各槽 confirmed/held 结论
    GET  /racks                各架位置、交付、绑扎视图
    GET  /pending              待证架与原因
    GET  /evaluation           逐段限值校核
    GET  /plan                 下一卸货点可执行计划
    GET  /handovers            签收与纠正审计链
    GET  /discrepancies        全部证据异常
    POST /rebase               换车型/换经停计划，body 为新场地资料（route 可选）
    POST /ingest               直接注入一条事件（联调/演练用）
    GET  /health               存活与游标
状态在每次轮询后原子替换，快照落盘，下一班可直接从文件接手。
"""

import argparse
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from engine import (
    apply_record,
    evaluate_route,
    from_snapshot,
    initial_state,
    load_site,
    pending_racks,
    plan_next_stop,
    rack_view,
    rebase,
    slot_view,
    to_snapshot,
)


class Service:
    """持有站点资料、引擎状态、轮询游标与落盘快照。"""

    def __init__(self, site, snapshot_path, upstream=None, poll_limit=100):
        self.site = site
        self.state = initial_state(site)
        self.snapshot_path = Path(snapshot_path)
        self.upstream = upstream.rstrip("/") if upstream else None
        self.poll_limit = poll_limit
        self.lock = Lock()
        self._load_snapshot_if_present()

    def _load_snapshot_if_present(self):
        if self.snapshot_path.exists():
            snapshot = json.loads(self.snapshot_path.read_text(encoding="utf-8"))
            self.state = from_snapshot(snapshot)

    def poll_once(self):
        """从上游续读一批事件并逐条入引擎；无上游时为空操作。返回新处理条数。"""
        if self.upstream is None:
            return 0
        url = f"{self.upstream}/observations?after={self.state['cursor']}&limit={self.poll_limit}"
        with urlopen(url, timeout=5) as reply:
            document = json.load(reply)
        items = document.get("items", [])
        if not items:
            return 0
        with self.lock:
            for record in items:
                apply_record(self.state, record)
            self._persist_locked()
        return len(items)

    def ingest(self, record):
        with self.lock:
            record = dict(record)
            record.setdefault("cursor", self.state["cursor"] + 1)
            apply_record(self.state, record)
            self._persist_locked()
        return record

    def send_command(self, device, command):
        """把指令投递到上游发件口；仅代表信封已记录，不代表动作完成。"""
        if self.upstream is None:
            raise RuntimeError("未配置上游发件口")
        body = json.dumps({"device": device, "command": command}, ensure_ascii=False).encode()
        request = Request(f"{self.upstream}/outbox", data=body,
                          headers={"Content-Type": "application/json"}, method="POST")
        with urlopen(request, timeout=5) as reply:
            return json.load(reply)

    def rebase_to(self, new_site_document, route=None):
        with self.lock:
            new_site = load_site(new_site_document)
            self.state = rebase(self.state, new_site, route)
            self.site = new_site
            self._persist_locked()
        return self.snapshot()

    def snapshot(self):
        with self.lock:
            return to_snapshot(self.state)

    def _persist_locked(self):
        tmp = self.snapshot_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(to_snapshot(self.state), ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(self.snapshot_path)

    # -- 视图 ----------------------------------------------------------------

    def view_payload(self, resource):
        state = self.state
        vehicle_slots = state["site"]["vehicle"]["slots"]
        if resource == "/state":
            return self.snapshot()
        if resource == "/slots":
            return {slot: slot_view(state, slot) for slot in vehicle_slots}
        if resource == "/racks":
            return {rid: rack_view(state, rid) for rid in state["site"]["racks"]}
        if resource == "/pending":
            return {"items": pending_racks(state)}
        if resource == "/evaluation":
            return evaluate_route(state)
        if resource == "/plan":
            return plan_next_stop(state)
        if resource == "/handovers":
            return {"items": state["handovers"]}
        if resource == "/discrepancies":
            return {"items": state["discrepancies"]}
        if resource == "/health":
            return {"ok": True, "cursor": state["cursor"],
                    "reader": state["reader"], "upstream": self.upstream}
        return None


class HttpHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _answer(self, code, document):
        raw = json.dumps(document, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        path = urlsplit(self.path).path
        service = self.server.service
        if path == "/":
            self._answer(200, {"resources": [
                "/state", "/slots", "/racks", "/pending", "/evaluation",
                "/plan", "/handovers", "/discrepancies", "/health",
            ]})
            return
        payload = service.view_payload(path)
        if payload is None:
            self._answer(404, {"error": "没有该读口"})
            return
        self._answer(200, payload)

    def do_POST(self):
        path = urlsplit(self.path).path
        service = self.server.service
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 1_048_576:
                raise ValueError
            document = json.loads(self.rfile.read(length))
        except (ValueError, json.JSONDecodeError):
            self._answer(400, {"error": "请求体应为不超过 1MB 的 JSON"})
            return
        if path == "/ingest":
            if not isinstance(document, dict) or "event" not in document or "values" not in document:
                self._answer(400, {"error": "记录需含 event 与 values"})
                return
            self._answer(202, {"ingested": service.ingest(document)})
            return
        if path == "/rebase":
            if not isinstance(document, dict) or "vehicle" not in document or "racks" not in document:
                self._answer(400, {"error": "rebase 体需为完整场地资料（vehicle + racks）"})
                return
            route = document.pop("route", None)
            self._answer(200, service.rebase_to(document, route))
            return
        self._answer(404, {"error": "没有该写口"})


class ServiceServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, service):
        super().__init__(("127.0.0.1", port), HttpHandler)
        self.service = service


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", default="fixtures/site.json", help="场地资料 JSON")
    parser.add_argument("--upstream", default="http://127.0.0.1:9065",
                        help="设备网关（feed.py serve）地址，留空则仅本地演练")
    parser.add_argument("--snapshot", default="state/shift_snapshot.json", help="快照落盘路径")
    parser.add_argument("--port", type=int, default=9070)
    parser.add_argument("--interval", type=float, default=0.5, help="轮询间隔秒")
    parser.add_argument("--once", action="store_true", help="只轮询一轮后退出（演练用）")
    args = parser.parse_args()

    site = load_site(json.loads(Path(args.site).read_text(encoding="utf-8")))
    service = Service(site, args.snapshot, upstream=args.upstream or None)

    if args.once:
        processed = service.poll_once()
        print(json.dumps({"processed": processed, "cursor": service.state["cursor"]},
                         ensure_ascii=False))
        return

    import time
    from threading import Thread

    def worker():
        while True:
            try:
                service.poll_once()
            except Exception as exc:  # 网络抖动不应杀死服务
                service.state["discrepancies"].append(
                    {"cursor": service.state["cursor"], "code": "poll_error", "detail": str(exc)})
            time.sleep(args.interval)

    Thread(target=worker, daemon=True).start()
    with ServiceServer(args.port, service) as server:
        print(f"规划服务 http://127.0.0.1:{server.server_port} 上游={args.upstream or '无'}",
              flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
