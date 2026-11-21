#!/usr/bin/env python3
"""探测策略草稿 / 版本化预检 / 发布 自测（标准库）。

需先启动 cache / sample-app / orchestrator 三个服务。
覆盖：
  1. 草稿校验、保存不改生效版本、内容未变不递增版本号
  2. 预检通过 -> 发布 v2 -> 示例应用切换到新生效版本
  3. 预检失败 -> 不可发布 -> 生效版本不变（失败保留当前策略）
  4. 预检期间草稿变化 -> 旧结果作废，不可发布
  5. 预检期间演练代次（重置）变化 -> 旧结果作废，不可发布
  6. 并发发布同一预检结果 -> 恰好一个成功，版本只加一
  7. 旧预检迟到（被新预检取代）-> 旧结果不可发布，新结果可发布
  8. 预检通过后草稿再变更 -> 发布 409，生效版本与发布历史回滚不变
"""
import json
import os
import threading
import time
import urllib.error
import urllib.request

ORCH = os.environ.get("ORCH_URL", "http://127.0.0.1:8080")
CACHE = os.environ.get("CACHE_URL", "http://127.0.0.1:9000")
APP = os.environ.get("APP_URL", "http://127.0.0.1:9001")
PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  [{extra}]" if extra and not cond else ""))


def req(method, url, body=None, timeout=20):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {}


def orch(path, body=None):
    return req("POST", ORCH + path, body if body is not None else {})


def state():
    return req("GET", ORCH + "/api/state")[1]


def cache_cfg(**kw):
    return req("POST", CACHE + "/config", kw)


def wait_for(desc, pred, timeout=30, interval=0.2):
    t0 = time.time()
    while time.time() - t0 < timeout:
        s = state()
        if pred(s):
            return s
        time.sleep(interval)
    raise SystemExit(f"超时等待失败: {desc}")


def active(s):
    return s["policy"]["active"]


def preflight_of(s, token):
    return next((p for p in s["policy"]["preflights"] if p["token"] == token), None)


def reset_all():
    orch("/api/reset")
    cache_cfg(fail_probe=0, slow_probe_ms=0, process_ms=2000)
    # 草稿回到与生效版本一致，避免跨场景串扰
    a = active(state())
    orch("/api/policy/draft", {k: a[k] for k in ("key", "value_prefix", "require_equal")})


def wait_preflight_done(token, timeout=30):
    return wait_for(f"预检 {token} 落定",
                    lambda s: (preflight_of(s, token) or {}).get("status")
                    not in (None, "pending", "running"), timeout=timeout)


# ---------------------------------------------------------------- 场景

def t1_draft_validation():
    print("场景1 草稿保存与校验")
    reset_all()
    base = active(state())
    code, body = orch("/api/policy/draft", {"key": "", "value_prefix": "x",
                                            "require_equal": True})
    check("空探测键被拒", code == 400, f"code={code}")
    code, _ = orch("/api/policy/draft", {"key": "bad key", "value_prefix": "x",
                                         "require_equal": True})
    check("含空格的探测键被拒", code == 400)
    code, _ = orch("/api/policy/draft", {"key": "k", "value_prefix": "",
                                         "require_equal": True})
    check("空值前缀被拒", code == 400)
    code, _ = orch("/api/policy/draft", {"key": "k", "value_prefix": "p",
                                         "require_equal": "yes"})
    check("非布尔 require_equal 被拒", code == 400)
    s = state()
    rev0 = s["policy"]["draft"]["revision"]
    code, _ = orch("/api/policy/draft", {"key": "bad key", "value_prefix": "x",
                                         "require_equal": True})
    s = state()
    check("非法草稿未改动生效版本", active(s)["version"] == base["version"])
    check("非法草稿未改动草稿 revision",
          s["policy"]["draft"]["revision"] == rev0, f"rev={s['policy']['draft']['revision']} rev0={rev0}")
    code, body = orch("/api/policy/draft", {"key": "stag-probe", "value_prefix": "stag-",
                                            "require_equal": False})
    s = state()
    check("合法草稿保存成功", code == 200 and s["policy"]["draft"]["key"] == "stag-probe")
    rev1 = s["policy"]["draft"]["revision"]
    check("草稿版本号递增", rev1 == rev0 + 1, f"rev={rev1} rev0={rev0}")
    code, body = orch("/api/policy/draft", {"key": "stag-probe", "value_prefix": "stag-",
                                            "require_equal": False})
    check("内容不变不递增版本号", body["changed"] is False
          and state()["policy"]["draft"]["revision"] == rev1)
    check("草稿不影响生效版本", active(state())["version"] == base["version"])
    p = req("GET", APP + "/policy")[1]
    check("示例应用仍使用生效版本", p["version"] == base["version"])


def t2_pass_publish():
    print("场景2 预检通过 -> 发布 -> 示例应用切换")
    reset_all()
    v0 = active(state())["version"]
    orch("/api/policy/draft", {"key": "drill-probe-v2", "value_prefix": "v2-",
                               "require_equal": True})
    code, body = orch("/api/policy/preflight")
    check("发起预检受理", code == 200 and body.get("token"), f"code={code}")
    s = wait_preflight_done(body["token"])
    pf = preflight_of(s, body["token"])
    check("预检通过", pf["status"] == "passed", f"status={pf['status']} detail={pf['detail']}")
    check("预检记录对应草稿版本", pf["draft_revision"] == s["policy"]["draft"]["revision"])
    check("预检期间生效版本未变", active(s)["version"] == v0)
    code, body2 = orch("/api/policy/publish", {"token": body["token"]})
    check("通过后可发布", code == 200 and body2["version"] == v0 + 1,
          f"code={code} body={body2}")
    s = state()
    check("发布后生效版本递增", active(s)["version"] == v0 + 1)
    check("生效策略为草稿内容",
          active(s)["key"] == "drill-probe-v2"
          and active(s)["value_prefix"] == "v2-"
          and active(s)["require_equal"] is True)
    check("发布历史含新版本", any(v["version"] == v0 + 1 for v in s["policy"]["versions"]))
    # 示例应用轮询生效版本（测试环境 0.3s）
    deadline = time.time() + 8
    while time.time() < deadline:
        p = req("GET", APP + "/policy")[1]
        if p["version"] == v0 + 1:
            break
        time.sleep(0.2)
    check("示例应用已切换到新生效版本", p["version"] == v0 + 1, f"app={p}")
    code, acc = req("GET", APP + "/access")
    check("示例应用按生效策略读写回环成功",
          code == 200 and acc["status"] == "ok"
          and acc["roundtrip"].startswith("v2-"), f"{code} {acc}")
    check("预检记录标记已发布", preflight_of(state(), body["token"])["status"] == "published")
    code, _ = orch("/api/policy/publish", {"token": body["token"]})
    check("同一预检不可重复发布", code == 409)


def t3_preflight_failure_keeps_active():
    print("场景3 预检失败 -> 不可发布 -> 生效策略保留")
    reset_all()
    s0 = state()
    v0, key0 = active(s0)["version"], active(s0)["key"]
    orch("/api/policy/draft", {"key": "bad-probe", "value_prefix": "bad-",
                               "require_equal": True})
    cache_cfg(fail_probe=1)
    code, body = orch("/api/policy/preflight")
    s = wait_preflight_done(body["token"])
    pf = preflight_of(s, body["token"])
    cache_cfg(fail_probe=0)
    check("预检失败落定", pf["status"] == "failed", f"status={pf['status']}")
    check("失败详情可见", bool(pf["detail"]))
    code, _ = orch("/api/policy/publish", {"token": body["token"]})
    check("未通过预检不可发布", code == 409)
    s = state()
    check("发布失败后生效版本不变", active(s)["version"] == v0)
    check("发布失败后生效策略不变", active(s)["key"] == key0)
    check("草稿仍保留待处理", s["policy"]["draft"]["key"] == "bad-probe")
    check("示例应用仍使用原生效版本", req("GET", APP + "/policy")[1]["version"] == v0)


def t4_stale_after_draft_change():
    print("场景4 预检期间草稿变化 -> 旧结果作废")
    reset_all()
    v0 = active(state())["version"]
    orch("/api/policy/draft", {"key": "slow-probe", "value_prefix": "slow-",
                               "require_equal": True})
    cache_cfg(slow_probe_ms=1200)
    code, body = orch("/api/policy/preflight")
    token = body["token"]
    time.sleep(0.4)
    # 预检进行中修改草稿
    orch("/api/policy/draft", {"key": "changed-probe", "value_prefix": "changed-",
                               "require_equal": True})
    s = wait_preflight_done(token, timeout=30)
    cache_cfg(slow_probe_ms=0)
    pf = preflight_of(s, token)
    check("旧预检不再是通过态", pf["status"] != "passed", f"status={pf['status']}")
    check("旧预检被标记作废/失效", pf["status"] in ("superseded", "failed") and pf["stale"])
    code, resp = orch("/api/policy/publish", {"token": token})
    check("旧预检不可批准新草稿发布", code == 409, f"code={code} {resp}")
    check("生效版本未变", active(state())["version"] == v0)


def t5_stale_after_generation_change():
    print("场景5 预检期间演练代次变化 -> 旧结果作废")
    reset_all()
    v0 = active(state())["version"]
    orch("/api/policy/draft", {"key": "gen-probe", "value_prefix": "gen-",
                               "require_equal": True})
    cache_cfg(slow_probe_ms=1200)
    code, body = orch("/api/policy/preflight")
    token = body["token"]
    time.sleep(0.4)
    orch("/api/reset")  # generation +1
    s = wait_preflight_done(token, timeout=30)
    cache_cfg(slow_probe_ms=0)
    pf = preflight_of(s, token)
    check("代次变化后旧预检作废", pf["status"] == "superseded" and pf["stale"],
          f"status={pf['status']} stale={pf['stale']}")
    code, _ = orch("/api/policy/publish", {"token": token})
    check("代次变化后旧预检不可发布", code == 409)
    check("生效版本未变", active(state())["version"] == v0)


def t6_concurrent_publish():
    print("场景6 并发发布同一预检结果")
    reset_all()
    orch("/api/policy/draft", {"key": "conc-probe", "value_prefix": "conc-",
                               "require_equal": True})
    code, body = orch("/api/policy/preflight")
    token = body["token"]
    s = wait_preflight_done(token)
    check("预检通过", preflight_of(s, token)["status"] == "passed")
    v0 = active(s)["version"]
    results = []
    barrier = threading.Barrier(2)

    def worker():
        barrier.wait()
        results.append(orch("/api/policy/publish", {"token": token}))

    ts = [threading.Thread(target=worker) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    codes = sorted(c for c, _ in results)
    check("恰好一个发布成功、一个被拒", codes == [200, 409], f"codes={codes}")
    s = state()
    check("生效版本只增加一", active(s)["version"] == v0 + 1,
          f"v={active(s)['version']} v0={v0}")
    check("发布历史无重复版本",
          len([v for v in s["policy"]["versions"] if v["version"] == v0 + 1]) == 1)


def t7_late_old_preflight():
    print("场景7 旧预检迟到 + 新预检：只有新结果可发布")
    reset_all()
    orch("/api/policy/draft", {"key": "late-probe", "value_prefix": "late-",
                               "require_equal": True})
    cache_cfg(slow_probe_ms=1200)
    code, old_body = orch("/api/policy/preflight")
    time.sleep(0.3)
    cache_cfg(slow_probe_ms=0)  # 新预检将快速完成
    code, new_body = orch("/api/policy/preflight")
    check("两次预检均受理", code == 200 and old_body["token"] != new_body["token"])
    s = wait_preflight_done(new_body["token"])
    check("新预检通过", preflight_of(s, new_body["token"])["status"] == "passed")
    pf_old = preflight_of(s, old_body["token"])
    check("旧预检被取代（非通过态）", pf_old["status"] != "passed", f"status={pf_old['status']}")
    code, _ = orch("/api/policy/publish", {"token": old_body["token"]})
    check("迟到的旧预检不可发布", code == 409)
    code, resp = orch("/api/policy/publish", {"token": new_body["token"]})
    check("新预检可发布", code == 200, f"code={code} {resp}")
    s = state()
    check("生效策略来自新预检", active(s)["key"] == "late-probe")
    check("版本只增加一",
          len([v for v in s["policy"]["versions"] if v["version"] == resp["version"]]) == 1)


def t8_publish_rejected_rollback():
    print("场景8 预检通过后草稿再变更 -> 发布被拒且回滚")
    reset_all()
    v0 = active(state())["version"]
    n_hist0 = len(state()["policy"]["versions"])
    orch("/api/policy/draft", {"key": "roll-probe", "value_prefix": "roll-",
                               "require_equal": True})
    code, body = orch("/api/policy/preflight")
    s = wait_preflight_done(body["token"])
    check("预检通过", preflight_of(s, body["token"])["status"] == "passed")
    orch("/api/policy/draft", {"key": "other-probe", "value_prefix": "other-",
                               "require_equal": True})
    code, _ = orch("/api/policy/publish", {"token": body["token"]})
    check("草稿变更后旧通过结果不可发布", code == 409)
    s = state()
    check("生效版本回滚/未变", active(s)["version"] == v0)
    check("生效策略未变", active(s)["key"] != "roll-probe")
    check("发布历史未新增", len(s["policy"]["versions"]) == n_hist0)
    pf = preflight_of(s, body["token"])
    check("该预检未被标为已发布", pf["status"] != "published", f"status={pf['status']}")
    check("失效标记可见", pf["stale"] is True)
    check("示例应用仍使用原版本", req("GET", APP + "/policy")[1]["version"] == v0)


def main():
    # 确认服务可用
    for name, url in (("orchestrator", ORCH + "/api/state"), ("cache", CACHE + "/health"),
                      ("app", APP + "/policy")):
        try:
            if req("GET", url)[0] != 200:
                raise SystemExit(f"{name} 未就绪")
        except SystemExit:
            raise
        except Exception as e:
            raise SystemExit(f"{name} 不可达: {e}")
    scenarios = [t1_draft_validation, t2_pass_publish, t3_preflight_failure_keeps_active,
                 t4_stale_after_draft_change, t5_stale_after_generation_change,
                 t6_concurrent_publish, t7_late_old_preflight,
                 t8_publish_rejected_rollback]
    for fn in scenarios:
        try:
            fn()
        except SystemExit:
            raise
        except Exception as e:
            check(f"{fn.__name__} 执行异常", False, repr(e))
    print(f"\n结果: {len(PASS)} 通过, {len(FAIL)} 失败")
    if FAIL:
        print("失败项:")
        for n in FAIL:
            print(f"  - {n}")
    raise SystemExit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
