#!/usr/bin/env python3
"""演练平台自测脚本（标准库）。

覆盖场景：
  1. 正常流程：全部步骤成功，判定已恢复
  2. 暂停 -> 刷新 -> 恢复：暂停期间无推进，恢复后续跑，不重做已完成动作
  3. 局部重试：注入“下一步失败”，仅该步重试一次后成功
  4. 重启回执迟到：超时后查缓存服务记录为已重启，自动继续
  5. 结果未明 -> 待确认 -> 确认已重启 -> 继续检查
  6. 结果未明 -> 确认未重启 -> 按设置重试 -> 成功
  7. 结果未明 -> 确认未重启且无剩余重试 -> 演练失败
运行前需先启动 cache / sample-app / orchestrator 三个服务。
"""
import json
import os
import time
import urllib.error
import urllib.request

ORCH = os.environ.get("ORCH_URL", "http://127.0.0.1:8080")
CACHE = os.environ.get("CACHE_URL", "http://127.0.0.1:9000")
STEP_IDS = ["health_pre", "access_pre", "restart", "health_post", "access_post"]

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  [{extra}]" if extra and not cond else ""))


def req(method, url, body=None, timeout=15):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            raw = resp.read().decode()
            try:
                return resp.status, json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                return resp.status, {"_raw": raw}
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


def cache_cfg(process_ms):
    return req("POST", CACHE + "/config", {"process_ms": process_ms})


def wait_for(desc, pred, timeout=40, interval=0.3):
    t0 = time.time()
    while time.time() - t0 < timeout:
        s = state()
        if pred(s):
            return s
        time.sleep(interval)
    raise SystemExit(f"超时等待失败: {desc}")


def set_restart_cfg(timeout, retries):
    code, body = orch("/api/config", {"restart": {"timeout": timeout, "retries": retries}})
    assert code == 200, f"config 被拒: {body}"


def attempts_of(s, sid):
    return [a for a in s["attempts"] if a["step_id"] == sid]


def step_of(s, sid):
    return next(x for x in s["steps"] if x["step_id"] == sid)


def messages(s):
    return [e["message"] for e in s["events"]]


# ---------------------------------------------------------------- 场景

def t1_happy():
    print("场景1 正常流程")
    orch("/api/reset"); cache_cfg(2000); set_restart_cfg(5, 1)
    check("开始演练", orch("/api/start")[0] == 200)
    check("运行中重复开始被拒", orch("/api/start")[0] == 409)
    s = wait_for("完成", lambda s: s["run"]["state"] in ("success", "failed"))
    check("判定已恢复", s["run"]["verdict"] == "recovered")
    check("每步恰好 1 次尝试", all(len(attempts_of(s, sid)) == 1 for sid in STEP_IDS))
    check("完成后重复开始仍被拒", orch("/api/start")[0] == 409)
    check("首页可访问", req("GET", ORCH + "/")[0] == 200)


def t2_pause_refresh_resume():
    print("场景2 暂停 -> 刷新 -> 恢复")
    orch("/api/reset"); cache_cfg(2000); set_restart_cfg(5, 1)
    orch("/api/start")
    code, _ = orch("/api/pause")
    check("暂停成功", code == 200, f"code={code}")
    time.sleep(0.6)  # 让可能在途的尝试落定
    snap = state()
    n_events, n_attempts = len(snap["events"]), len(snap["attempts"])
    time.sleep(1.5)
    for _ in range(3):  # 模拟值班员反复刷新页面
        s2 = state()
    check("暂停期间停止派发后续步骤与重试",
          len(s2["events"]) == n_events and len(s2["attempts"]) == n_attempts)
    check("重复暂停被拒（幂等）", orch("/api/pause")[0] == 409)
    check("非空闲状态改配置被拒", orch("/api/config", {"restart": {"timeout": 1, "retries": 0}})[0] == 409)
    check("恢复成功", orch("/api/resume")[0] == 200)
    s = wait_for("完成", lambda s: s["run"]["state"] in ("success", "failed"))
    check("恢复后从停处继续并判定已恢复", s["run"]["verdict"] == "recovered")
    check("未重做已完成动作（每步 1 次尝试）",
          all(len(attempts_of(s, sid)) == 1 for sid in STEP_IDS))


def t3_partial_retry():
    print("场景3 局部重试（注入下一步失败）")
    orch("/api/reset"); cache_cfg(2000); set_restart_cfg(5, 2)
    orch("/api/start")
    orch("/api/pause")
    time.sleep(0.6)
    code, _ = orch("/api/chaos", {"type": "fail"})
    check("装配“下一步失败”", code == 200)
    orch("/api/resume")
    s = wait_for("完成", lambda s: s["run"]["state"] in ("success", "failed"))
    two = [sid for sid in STEP_IDS if len(attempts_of(s, sid)) == 2]
    one = [sid for sid in STEP_IDS if len(attempts_of(s, sid)) == 1]
    check("总尝试数 = 6（5 步 + 1 次重试）", len(s["attempts"]) == 6,
          f"total={len(s['attempts'])}")
    check("恰好一步发生重试，其余各 1 次", len(two) == 1 and len(one) == 4, f"two={two}")
    if two:
        check("被注入步骤最终成功", step_of(s, two[0])["status"] == "success")
    check("判定已恢复", s["run"]["verdict"] == "recovered")


def t4_late_receipt():
    print("场景4 重启回执迟到（服务记录已重启 -> 自动继续）")
    orch("/api/reset"); cache_cfg(2000); set_restart_cfg(5, 1)
    orch("/api/start")
    orch("/api/pause")
    time.sleep(0.6)
    check("装配“回执延迟”", orch("/api/chaos", {"type": "delay"})[0] == 200)
    orch("/api/resume")
    s = wait_for("完成", lambda s: s["run"]["state"] in ("success", "failed"), timeout=60)
    msgs = " ".join(messages(s))
    check("判定已恢复", s["run"]["verdict"] == "recovered")
    check("出现回执超时并据服务记录确认已重启", "回执超时" in msgs and "记录本次已重启" in msgs)
    check("未进入待确认", "待确认" not in msgs)
    check("重启步骤仅 1 次尝试", len(attempts_of(s, "restart")) == 1)
    recs = req("GET", CACHE + "/state")[1].get("records", {})
    check("缓存服务留有本次重启记录", any(r.get("status") == "restarted" for r in recs.values()))


def t5_confirm_restarted():
    print("场景5 结果未明 -> 待确认 -> 确认已重启")
    orch("/api/reset"); cache_cfg(15000); set_restart_cfg(2, 1)
    orch("/api/start")
    s = wait_for("待确认", lambda s: s["run"]["state"] == "awaiting_confirm")
    check("进入待确认", True)
    check("待确认时停止推进（后续步骤未派发）",
          step_of(s, "health_post")["status"] == "pending"
          and len(attempts_of(s, "health_post")) == 0)
    n = len(s["events"])
    time.sleep(1.2)
    check("待确认期间无推进", len(state()["events"]) == n)
    check("确认已重启受理", orch("/api/confirm", {"result": "restarted"})[0] == 200)
    s = wait_for("完成", lambda s: s["run"]["state"] in ("success", "failed"))
    check("继续检查后判定已恢复", s["run"]["verdict"] == "recovered")
    check("重启步骤标记成功", step_of(s, "restart")["status"] == "success")
    cache_cfg(2000)


def t6_confirm_retry():
    print("场景6 结果未明 -> 确认未重启 -> 按设置重试 -> 成功")
    orch("/api/reset"); cache_cfg(15000); set_restart_cfg(2, 1)
    orch("/api/start")
    wait_for("待确认", lambda s: s["run"]["state"] == "awaiting_confirm")
    cache_cfg(1000)  # 重试时重启将快速生效
    check("确认未重启受理", orch("/api/confirm", {"result": "not_restarted"})[0] == 200)
    s = wait_for("完成", lambda s: s["run"]["state"] in ("success", "failed"))
    check("重试后判定已恢复", s["run"]["verdict"] == "recovered")
    check("重启步骤共 2 次尝试", len(attempts_of(s, "restart")) == 2)
    check("事件含“按设置重试”", any("按设置重试" in m for m in messages(s)))
    cache_cfg(2000)


def t7_confirm_no_retry_left():
    print("场景7 结果未明 -> 确认未重启且无剩余重试 -> 失败")
    orch("/api/reset"); cache_cfg(15000); set_restart_cfg(2, 0)
    orch("/api/start")
    wait_for("待确认", lambda s: s["run"]["state"] == "awaiting_confirm")
    orch("/api/confirm", {"result": "not_restarted"})
    s = wait_for("失败", lambda s: s["run"]["state"] == "failed", timeout=15)
    check("演练以失败结束", s["run"]["verdict"] == "failed")
    check("事件含“无剩余重试”", any("无剩余重试" in m for m in messages(s)))
    check("重启步骤仅 1 次尝试", len(attempts_of(s, "restart")) == 1)
    cache_cfg(2000)


def main():
    scenarios = [t1_happy, t2_pause_refresh_resume, t3_partial_retry, t4_late_receipt,
                 t5_confirm_restarted, t6_confirm_retry, t7_confirm_no_retry_left]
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
        for name in FAIL:
            print(f"  - {name}")
    raise SystemExit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
