#!/usr/bin/env python3
"""模拟缓存服务（演练靶标）。

- 提供健康探测、键值读写。
- POST /restart 模拟重启：清空数据，并按 attempt_id 记录本次重启结果，
  供编排器在回执超时后查询（GET /restart_result/<attempt_id>）。
- 支持故障注入参数：fail（直接失败）、delay_ms（回执延迟）、
  process_ms（本次重启耗时）、lose（丢失重启记录）。
- POST /config 可在运行时调整默认重启耗时（测试钩子）。
仅使用标准库，方便在精简镜像中运行。
"""
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

PORT = int(os.environ.get("PORT", "9000"))

STORE = {}
RECORDS = {}  # attempt_id -> {"status": processing|restarted, "requested_at", "finished_at"}
CFG = {"process_ms": int(os.environ.get("RESTART_PROCESS_MS", "2000")),
       # 测试钩子：延迟/失败健康探测与读写，用于验证预检失败与迟到作废
       "slow_probe_ms": 0, "fail_probe": 0}
LOCK = threading.Lock()


def _do_restart(attempt_id, record):
    """重启实际生效：清空数据并把记录标记为已重启。"""
    with LOCK:
        STORE.clear()
        if record and attempt_id in RECORDS:
            RECORDS[attempt_id]["status"] = "restarted"
            RECORDS[attempt_id]["finished_at"] = time.time()
    print(f"[cache] restart effective, attempt_id={attempt_id}", flush=True)


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode() or "{}")
        except Exception:
            return {}

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/health":
            with LOCK:
                slow = CFG.get("slow_probe_ms", 0)
                fail_probe = CFG.get("fail_probe", 0)
            if slow:
                time.sleep(slow / 1000.0)
            if q.get("fail") == ["1"] or fail_probe:
                return self._send(500, {"status": "injected_failure"})
            with LOCK:
                n = len(STORE)
            return self._send(200, {"status": "ok", "keys": n})
        if u.path == "/get":
            with LOCK:
                slow = CFG.get("slow_probe_ms", 0)
                fail_probe = CFG.get("fail_probe", 0)
            if slow:
                time.sleep(slow / 1000.0)
            if fail_probe:
                return self._send(500, {"status": "injected_failure"})
            key = (q.get("key") or [""])[0]
            with LOCK:
                if key in STORE:
                    return self._send(200, {"key": key, "value": STORE[key]})
            return self._send(404, {"error": "not_found", "key": key})
        if u.path.startswith("/restart_result/"):
            attempt_id = u.path.rsplit("/", 1)[-1]
            with LOCK:
                rec = RECORDS.get(attempt_id)
            if not rec:
                return self._send(200, {"status": "unknown", "attempt_id": attempt_id})
            return self._send(200, {"status": rec["status"], "attempt_id": attempt_id,
                                    "requested_at": rec.get("requested_at"),
                                    "finished_at": rec.get("finished_at")})
        if u.path == "/state":
            with LOCK:
                return self._send(200, {"keys": len(STORE), "records": RECORDS, "cfg": CFG})
        return self._send(404, {"error": "not_found"})

    def do_POST(self):
        u = urlparse(self.path)
        body = self._body()
        if u.path == "/set":
            with LOCK:
                fail_probe = CFG.get("fail_probe", 0)
            if fail_probe:
                return self._send(500, {"status": "injected_failure"})
            key, value = str(body.get("key", "")), str(body.get("value", ""))
            with LOCK:
                STORE[key] = value
            return self._send(200, {"status": "ok", "key": key})
        if u.path == "/restart":
            attempt_id = str(body.get("attempt_id", ""))
            if body.get("fail"):
                return self._send(500, {"status": "injected_failure", "attempt_id": attempt_id})
            process_ms = int(body.get("process_ms") or CFG["process_ms"])
            delay_ms = int(body.get("delay_ms") or 0)
            record = not body.get("lose")
            with LOCK:
                if record:
                    RECORDS[attempt_id] = {"status": "processing", "requested_at": time.time(),
                                           "finished_at": None}
            threading.Timer(process_ms / 1000.0, _do_restart, args=(attempt_id, record)).start()
            # 回执在重启生效与额外延迟都满足后才返回
            time.sleep(max(process_ms, delay_ms) / 1000.0)
            return self._send(200, {"status": "restarted", "attempt_id": attempt_id})
        if u.path == "/config":
            if "process_ms" in body:
                CFG["process_ms"] = int(body["process_ms"])
            if "slow_probe_ms" in body:
                CFG["slow_probe_ms"] = max(0, int(body["slow_probe_ms"]))
            if "fail_probe" in body:
                CFG["fail_probe"] = 1 if body["fail_probe"] else 0
            return self._send(200, {"status": "ok", "cfg": CFG})
        return self._send(404, {"error": "not_found"})

    def log_message(self, fmt, *args):
        print(f"[cache] {fmt % args}", flush=True)


if __name__ == "__main__":
    print(f"[cache] listening on :{PORT}, restart process_ms={CFG['process_ms']}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
