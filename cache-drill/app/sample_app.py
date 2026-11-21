#!/usr/bin/env python3
"""示例应用：对缓存做一次写-读回环，验证“应用能否访问缓存”。"""
import json
import os
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

PORT = int(os.environ.get("PORT", "9001"))
CACHE_URL = os.environ.get("CACHE_URL", "http://127.0.0.1:9000").rstrip("/")


def _req(method, url, body=None, timeout=2.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode() or "{}")


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path != "/access":
            return self._send(404, {"error": "not_found"})
        if q.get("fail") == ["1"]:
            return self._send(500, {"status": "injected_failure"})
        value = f"probe-{time.time()}"
        try:
            _req("POST", f"{CACHE_URL}/set", {"key": "drill-probe", "value": value})
            got = _req("GET", f"{CACHE_URL}/get?key=drill-probe")
            if got.get("value") != value:
                return self._send(502, {"status": "cache_mismatch"})
            return self._send(200, {"status": "ok", "roundtrip": value})
        except Exception as e:
            return self._send(502, {"status": "cache_unreachable", "error": str(e)})

    def log_message(self, fmt, *args):
        print(f"[app] {fmt % args}", flush=True)


if __name__ == "__main__":
    print(f"[app] listening on :{PORT}, cache={CACHE_URL}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
