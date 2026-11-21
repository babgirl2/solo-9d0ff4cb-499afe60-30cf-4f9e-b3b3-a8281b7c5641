#!/usr/bin/env python3
"""示例应用：对缓存做一次写-读回环，验证“应用能否访问缓存”。

探测策略由编排器下发（GET /api/policy/active），本应用只使用当前“已生效”
策略；草稿和预检不改变示例应用的默认回环行为。预检期间由编排器通过
/probe 显式带上候选参数来调用同样的回环逻辑。
"""
import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

PORT = int(os.environ.get("PORT", "9001"))
CACHE_URL = os.environ.get("CACHE_URL", "http://127.0.0.1:9000").rstrip("/")
ORCH_URL = os.environ.get("ORCH_URL", "http://127.0.0.1:8080").rstrip("/")
POLICY_REFRESH_SECONDS = float(os.environ.get("POLICY_REFRESH_SECONDS", "1"))
DEFAULT_POLICY = {"key": "drill-probe", "value_prefix": "probe-",
                  "require_equal": True}

POLICY = dict(DEFAULT_POLICY)
POLICY_VERSION = 0
POLICY_LOCK = threading.Lock()


def _req(method, url, body=None, timeout=2.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode() or "{}")


def roundtrip(policy):
    """按给定策略写入一个带前缀的值并读回。"""
    value = f"{policy['value_prefix']}{time.time():.6f}"
    _req("POST", f"{CACHE_URL}/set", {"key": policy["key"], "value": value})
    got = _req("GET", f"{CACHE_URL}/get?key={policy['key']}")
    if policy["require_equal"]:
        if got.get("value") != value:
            return {"status": "cache_mismatch", "expected": value,
                    "got": got.get("value")}
    else:
        if not str(got.get("value", "")).startswith(policy["value_prefix"]):
            return {"status": "cache_prefix_mismatch",
                    "prefix": policy["value_prefix"], "got": got.get("value")}
    return {"status": "ok", "key": policy["key"], "roundtrip": value}


def fetch_active_policy():
    global POLICY, POLICY_VERSION
    try:
        body = _req("GET", f"{ORCH_URL}/api/policy/active", timeout=2.0)
    except Exception:
        return  # 编排器暂不可达：继续使用上次生效的版本
    p = body.get("policy") or {}
    version = int(body.get("version") or 0)
    try:
        candidate = {"key": str(p["key"]), "value_prefix": str(p["value_prefix"]),
                     "require_equal": bool(p["require_equal"])}
    except Exception:
        return
    with POLICY_LOCK:
        if version > POLICY_VERSION:
            POLICY = candidate
            POLICY_VERSION = version
            print(f"[app] active policy -> v{version}: {candidate}", flush=True)


def policy_loop():
    while True:
        fetch_active_policy()
        time.sleep(POLICY_REFRESH_SECONDS)


def _active():
    with POLICY_LOCK:
        return dict(POLICY), POLICY_VERSION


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
        if u.path == "/policy":
            policy, version = _active()
            return self._send(200, {"version": version, "policy": policy})
        if u.path == "/access":
            policy, version = _active()
            if q.get("fail") == ["1"]:
                return self._send(500, {"status": "injected_failure"})
            try:
                result = roundtrip(policy)
            except Exception as e:
                return self._send(502, {"status": "cache_unreachable",
                                        "error": str(e), "policy_version": version})
            code = 200 if result["status"] == "ok" else 502
            result["policy_version"] = version
            return self._send(code, result)
        if u.path == "/probe":
            # 仅供编排器预检使用：显式传入候选策略，不改变生效策略
            key = (q.get("key") or [""])[0]
            prefix = (q.get("value_prefix") or [""])[0]
            equal = q.get("require_equal", ["1"])[0] == "1"
            if not key or not prefix:
                return self._send(400, {"status": "bad_request"})
            try:
                result = roundtrip({"key": key, "value_prefix": prefix,
                                    "require_equal": equal})
            except Exception as e:
                return self._send(502, {"status": "cache_unreachable",
                                        "error": str(e)})
            code = 200 if result["status"] == "ok" else 502
            return self._send(code, result)
        return self._send(404, {"error": "not_found"})

    def log_message(self, fmt, *args):
        print(f"[app] {fmt % args}", flush=True)


if __name__ == "__main__":
    fetch_active_policy()
    threading.Thread(target=policy_loop, daemon=True).start()
    print(f"[app] listening on :{PORT}, cache={CACHE_URL}, orch={ORCH_URL}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
