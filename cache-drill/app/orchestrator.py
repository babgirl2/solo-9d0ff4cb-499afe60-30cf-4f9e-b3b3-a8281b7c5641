#!/usr/bin/env python3
"""演练编排器：确认缓存重启后，示例应用能否重新访问缓存。

演练流水线（每步可配置超时与重试次数）：
  1. health_pre   缓存健康探测（重启前）
  2. access_pre   应用访问缓存（重启前）
  3. restart      模拟重启缓存（回执超时则查缓存服务记录的本次结果）
  4. health_post  缓存健康探测（重启后）
  5. access_post  应用访问缓存（重启后）——只有它成功才判定“已恢复”

运行特性：
- 运行中可装配一次性故障：下一步失败 / 下一步回执延迟。
- 暂停后停止派发后续步骤与重试；恢复后从停处继续。
- 重启回执超时 -> 查询缓存服务记录的本次结果：
    已重启 -> 继续检查；结果未明 -> 显示“待确认”并停止推进。
- 值班员确认未重启 -> 按设置重试；确认已重启 -> 继续检查；
  确认未重启且无剩余重试 -> 演练失败。
- 状态持久化在 SQLite，刷新页面或重复点击不会重做已完成的动作。
仅使用标准库。
"""
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, urlencode

CACHE_URL = os.environ.get("CACHE_URL", "http://127.0.0.1:9000").rstrip("/")
APP_URL = os.environ.get("APP_URL", "http://127.0.0.1:9001").rstrip("/")
PORT = int(os.environ.get("PORT", "8080"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "..", "data", "drill.db"))
PAGE_PATH = os.path.join(BASE_DIR, "page.html")

STEP_DEFS = [
    ("health_pre", "缓存健康探测（重启前）"),
    ("access_pre", "应用访问缓存（重启前）"),
    ("restart", "模拟重启缓存"),
    ("health_post", "缓存健康探测（重启后）"),
    ("access_post", "应用访问缓存（重启后）"),
]
DEFAULT_CONFIG = {
    "health_pre": {"timeout": 3, "retries": 2},
    "access_pre": {"timeout": 3, "retries": 2},
    "restart": {"timeout": 5, "retries": 1},
    "health_post": {"timeout": 3, "retries": 2},
    "access_post": {"timeout": 3, "retries": 2},
}
# 重启回执超时后，向缓存服务查询“本次结果”的次数与间隔
RESULT_QUERY_TIMES = 3
RESULT_QUERY_INTERVAL = 0.8

# ---------------------------------------------------------------- 探测策略
# 示例应用始终只使用“已生效”策略。草稿与预检结果单独存放，发布才切换生效版本。
KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
VALUE_PREFIX_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,64}$")
POLICY_DEFAULT = {"key": "drill-probe", "value_prefix": "probe-",
                  "require_equal": True}
# 这些状态下演练仍在使用当前生效策略，禁止改草稿/预检/发布
POLICY_LOCKED_STATES = ("running", "paused", "awaiting_confirm")


def _policy_locked(run=None):
    run = run or get_run()
    return run["state"] in POLICY_LOCKED_STATES

_db_lock = threading.Lock()


# ---------------------------------------------------------------- 存储层

def _connect():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with _db_lock, _connect() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS run (
          id INTEGER PRIMARY KEY CHECK (id = 1),
          generation INTEGER NOT NULL DEFAULT 0,
          state TEXT NOT NULL,
          verdict TEXT,
          config_json TEXT NOT NULL,
          fail_next INTEGER NOT NULL DEFAULT 0,
          delay_next INTEGER NOT NULL DEFAULT 0,
          confirm_attempt TEXT,
          updated_at REAL
        );
        CREATE TABLE IF NOT EXISTS steps (
          step_id TEXT PRIMARY KEY,
          idx INTEGER NOT NULL,
          name TEXT NOT NULL,
          status TEXT NOT NULL,
          retries_used INTEGER NOT NULL DEFAULT 0,
          started_at REAL, finished_at REAL, detail TEXT
        );
        CREATE TABLE IF NOT EXISTS attempts (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          step_id TEXT NOT NULL, attempt_no INTEGER NOT NULL,
          started_at REAL, finished_at REAL, result TEXT, detail TEXT
        );
        CREATE TABLE IF NOT EXISTS events (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          ts REAL NOT NULL, kind TEXT NOT NULL, message TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS policy_active (
          id INTEGER PRIMARY KEY CHECK (id = 1),
          version INTEGER NOT NULL,
          key TEXT NOT NULL, value_prefix TEXT NOT NULL,
          require_equal INTEGER NOT NULL,
          published_at REAL NOT NULL, publish_seq INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS policy_draft (
          id INTEGER PRIMARY KEY CHECK (id = 1),
          revision INTEGER NOT NULL,
          key TEXT NOT NULL, value_prefix TEXT NOT NULL,
          require_equal INTEGER NOT NULL,
          updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS policy_preflight (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          token TEXT NOT NULL UNIQUE,
          draft_revision INTEGER NOT NULL,
          draft_hash TEXT NOT NULL,
          generation INTEGER NOT NULL,
          status TEXT NOT NULL,
          stage TEXT,
          detail TEXT,
          started_at REAL NOT NULL, finished_at REAL
        );
        CREATE TABLE IF NOT EXISTS policy_versions (
          version INTEGER PRIMARY KEY,
          key TEXT NOT NULL, value_prefix TEXT NOT NULL,
          require_equal INTEGER NOT NULL,
          published_at REAL NOT NULL, publish_seq INTEGER NOT NULL
        );
        """)
        if c.execute("SELECT COUNT(*) AS n FROM run").fetchone()["n"] == 0:
            c.execute(
                "INSERT INTO run(id, generation, state, verdict, config_json, updated_at)"
                " VALUES (1, 0, 'idle', NULL, ?, ?)",
                (json.dumps(DEFAULT_CONFIG), time.time()))
        # 初始策略作为 1 版生效；示例应用启动后会自动拉取并应用。
        c.execute("INSERT OR IGNORE INTO policy_active"
                  "(id, version, key, value_prefix, require_equal, published_at, publish_seq)"
                  " VALUES (1, 1, ?, ?, ?, ?, 0)",
                  (POLICY_DEFAULT["key"], POLICY_DEFAULT["value_prefix"],
                   1 if POLICY_DEFAULT["require_equal"] else 0, time.time()))
        c.execute("INSERT OR IGNORE INTO policy_draft"
                  "(id, revision, key, value_prefix, require_equal, updated_at)"
                  " VALUES (1, 0, ?, ?, ?, ?)",
                  (POLICY_DEFAULT["key"], POLICY_DEFAULT["value_prefix"],
                   1 if POLICY_DEFAULT["require_equal"] else 0, time.time()))
        row = c.execute("SELECT * FROM policy_active WHERE id=1").fetchone()
        if row and c.execute("SELECT COUNT(*) AS n FROM policy_versions"
                             ).fetchone()["n"] == 0:
            c.execute("INSERT OR IGNORE INTO policy_versions"
                      "(version, key, value_prefix, require_equal, published_at, publish_seq)"
                      " VALUES (?,?,?,?,?,?)",
                      (row["version"], row["key"], row["value_prefix"],
                       row["require_equal"], row["published_at"], row["publish_seq"]))
        # 编排器若在中途重启，运行中的演练安全地转为“已暂停”，由值班员手动恢复
        c.execute("UPDATE run SET state='paused' WHERE state='running'")
        # 中断的尝试标记为 interrupted，遗留“执行中”的步骤退回“待派发”，
        # 以便恢复后重新派发（不消耗重试次数）
        c.execute("UPDATE attempts SET finished_at=?, result='interrupted',"
                  " detail='编排器重启，尝试中断' WHERE finished_at IS NULL",
                  (time.time(),))
        c.execute("UPDATE steps SET status='pending' WHERE status='running'")


def get_run():
    with _db_lock, _connect() as c:
        row = dict(c.execute("SELECT * FROM run WHERE id=1").fetchone())
    row["config"] = json.loads(row.pop("config_json"))
    row["fail_next"] = bool(row["fail_next"])
    row["delay_next"] = bool(row["delay_next"])
    return row


def update_run(**fields):
    fields["updated_at"] = time.time()
    sql = "UPDATE run SET " + ", ".join(f"{k}=?" for k in fields) + " WHERE id=1"
    with _db_lock, _connect() as c:
        c.execute(sql, tuple(fields.values()))


def get_steps():
    with _db_lock, _connect() as c:
        return [dict(r) for r in c.execute("SELECT * FROM steps ORDER BY idx")]


def set_step(step_id, **fields):
    sql = "UPDATE steps SET " + ", ".join(f"{k}=?" for k in fields) + " WHERE step_id=?"
    with _db_lock, _connect() as c:
        c.execute(sql, tuple(fields.values()) + (step_id,))


def insert_attempt(step_id, attempt_no):
    with _db_lock, _connect() as c:
        cur = c.execute(
            "INSERT INTO attempts(step_id, attempt_no, started_at) VALUES (?,?,?)",
            (step_id, attempt_no, time.time()))
        return cur.lastrowid


def finish_attempt(attempt_id, result, detail):
    with _db_lock, _connect() as c:
        c.execute("UPDATE attempts SET finished_at=?, result=?, detail=? WHERE id=?",
                  (time.time(), result, detail, attempt_id))


def log_event(kind, message):
    with _db_lock, _connect() as c:
        c.execute("INSERT INTO events(ts, kind, message) VALUES (?,?,?)",
                  (time.time(), kind, message))
    print(f"[drill] {kind}: {message}", flush=True)


def full_state():
    with _db_lock, _connect() as c:
        steps = [dict(r) for r in c.execute("SELECT * FROM steps ORDER BY idx")]
        attempts = [dict(r) for r in c.execute("SELECT * FROM attempts ORDER BY id")]
        events = [dict(r) for r in c.execute("SELECT * FROM events ORDER BY id")]
        active = c.execute("SELECT * FROM policy_active WHERE id=1").fetchone()
        draft = c.execute("SELECT * FROM policy_draft WHERE id=1").fetchone()
        preflights = [dict(r) for r in c.execute(
            "SELECT * FROM policy_preflight ORDER BY id DESC LIMIT 6")]
        versions = [dict(r) for r in c.execute(
            "SELECT * FROM policy_versions ORDER BY version DESC LIMIT 20")]
    active = dict(active)
    draft = dict(draft)
    active["require_equal"] = bool(active["require_equal"])
    draft["require_equal"] = bool(draft["require_equal"])
    draft["hash"] = policy_hash(_policy_fields(draft))
    for p in preflights:
        # 已发布的记录是历史事实，不再按当前草稿判定“失效”
        p["stale"] = (p["status"] != "published" and
                      _preflight_stale(p, draft["revision"], draft["hash"],
                                       get_run()["generation"]))
    for v in versions:
        v["require_equal"] = bool(v["require_equal"])
    run = get_run()
    return {"run": run, "steps": steps, "attempts": attempts, "events": events,
            "policy": {"active": active, "draft": draft,
                       "preflights": preflights, "versions": versions},
            "server_time": time.time()}


# ---------------------------------------------------------------- 步骤执行

class StepTimeout(Exception):
    pass


def http_json(method, url, body=None, timeout=5.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except Exception:
            return e.code, {}
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, TimeoutError) or "timed out" in str(reason):
            raise StepTimeout(str(reason))
        raise RuntimeError(f"连接失败: {reason}")
    except TimeoutError as e:
        raise StepTimeout(str(e))


def query_restart_result(attempt_id):
    """回执超时后，查询缓存服务记录的本次重启结果。"""
    last = "unknown"
    for i in range(RESULT_QUERY_TIMES):
        if i:
            time.sleep(RESULT_QUERY_INTERVAL)
        try:
            _, body = http_json("GET", f"{CACHE_URL}/restart_result/{attempt_id}", timeout=2)
            last = body.get("status", "unknown")
        except Exception as e:
            last = f"查询失败: {e}"
        if last == "restarted":
            return "restarted", last
    return "unclear", last


def perform_step(step_id, cfg, fail, delay, attempt_id):
    """执行一次尝试，返回 (result, detail)。result: success|failure|unclear"""
    timeout = float(cfg["timeout"])
    suffix = "?fail=1" if fail else ""
    try:
        if step_id in ("health_pre", "health_post"):
            status, body = http_json("GET", f"{CACHE_URL}/health{suffix}", timeout=timeout)
            if status == 200:
                return "success", f"缓存健康（键数 {body.get('keys', '?')}）"
            return "failure", f"健康探测返回 HTTP {status}"
        if step_id in ("access_pre", "access_post"):
            status, body = http_json("GET", f"{APP_URL}/access{suffix}", timeout=timeout)
            if status == 200:
                return "success", "应用写读缓存回环成功"
            return "failure", f"应用访问返回 HTTP {status}（{body.get('status', '?')}）"
        if step_id == "restart":
            payload = {"attempt_id": attempt_id}
            if fail:
                payload["fail"] = 1
            if delay:
                payload["delay_ms"] = int(timeout * 1000) + 3000
            status, body = http_json("POST", f"{CACHE_URL}/restart", body=payload,
                                     timeout=timeout)
            if status == 200:
                return "success", "重启回执正常"
            return "failure", f"重启接口返回 HTTP {status}"
    except StepTimeout:
        if step_id == "restart":
            verdict, last = query_restart_result(attempt_id)
            if verdict == "restarted":
                return "success", f"回执超时（>{timeout}s），但缓存服务记录本次已重启"
            return "unclear", f"回执超时（>{timeout}s），缓存服务本次结果未明（{last}）"
        return "failure", f"超时（>{timeout}s）"
    except Exception as e:
        return "failure", str(e)
    return "failure", "未知步骤"


# ---------------------------------------------------------------- 状态机

def consume_chaos(step_id):
    """取出一次性故障注入标记；回执延迟只对重启步骤生效。"""
    run = get_run()
    fail = run["fail_next"]
    delay = run["delay_next"] and step_id == "restart"
    updates = {"fail_next": 0}
    if delay:
        updates["delay_next"] = 0
    update_run(**updates)
    return fail, delay


def finish_run_success():
    update_run(state="success", verdict="recovered")
    log_event("run", "演练结束：重启后应用访问缓存成功，判定【已恢复】")


def finish_run_failure(reason):
    update_run(state="failed", verdict="failed")
    log_event("run", f"演练结束：{reason}，判定【失败】")


def execute_step(run, step):
    step_id = step["step_id"]
    cfg = run["config"][step_id]
    gen = run["generation"]
    attempt_no = step["retries_used"] + 1
    fail, delay = consume_chaos(step_id)
    attempt_id = f"g{gen}-{step_id}-{attempt_no}"
    set_step(step_id, status="running", started_at=time.time())
    row_id = insert_attempt(step_id, attempt_no)
    tags = ("［注入故障］" if fail else "") + ("［回执延迟］" if delay else "")
    log_event("dispatch",
              f"派发「{step['name']}」第 {attempt_no} 次尝试"
              f"（超时 {cfg['timeout']}s，剩余重试 {cfg['retries'] - step['retries_used']}）{tags}")
    result, detail = perform_step(step_id, cfg, fail, delay, attempt_id)
    # 执行期间若被重置（generation 变化），丢弃本次结果，避免污染新一轮演练
    if get_run()["generation"] != gen:
        return
    finish_attempt(row_id, result, detail)
    if result == "success":
        set_step(step_id, status="success", finished_at=time.time(), detail=detail)
        log_event("step", f"✔「{step['name']}」第 {attempt_no} 次尝试成功：{detail}")
        if step_id == "access_post":
            finish_run_success()
    elif result == "unclear":
        set_step(step_id, status="waiting", detail=detail)
        update_run(state="awaiting_confirm", confirm_attempt=attempt_id)
        log_event("confirm", f"⏸「{step['name']}」{detail} → 待确认，停止推进")
    else:
        if step["retries_used"] < cfg["retries"]:
            set_step(step_id, status="pending",
                     retries_used=step["retries_used"] + 1, detail=detail)
            log_event("step", f"✘「{step['name']}」第 {attempt_no} 次尝试失败：{detail} → 将重试")
        else:
            set_step(step_id, status="failed", finished_at=time.time(), detail=detail)
            if step_id == "access_post":
                finish_run_failure("重启后应用访问缓存未成功，未恢复")
            else:
                finish_run_failure(f"「{step['name']}」失败且无剩余重试：{detail}")


def dispatcher():
    while True:
        time.sleep(0.2)
        try:
            run = get_run()
            if run["state"] != "running":
                continue  # 暂停/待确认/空闲时，不派发后续步骤与重试
            current = next((s for s in get_steps() if s["status"] != "success"), None)
            if current is None or current["status"] not in ("pending",):
                continue
            execute_step(run, current)
        except Exception as e:
            log_event("error", f"调度器异常: {e}")
            time.sleep(1)


# ---------------------------------------------------------------- 控制操作

def op_start():
    run = get_run()
    if run["state"] != "idle":
        return 409, {"error": f"当前状态为 {run['state']}，不能重复开始"}
    with _db_lock, _connect() as c:
        c.execute("DELETE FROM steps")
        c.execute("DELETE FROM attempts")
        c.execute("DELETE FROM events")
        for i, (sid, name) in enumerate(STEP_DEFS):
            c.execute("INSERT INTO steps(step_id, idx, name, status) VALUES (?,?,?,'pending')",
                      (sid, i, name))
    update_run(state="running", verdict=None, confirm_attempt=None)
    log_event("run", "演练开始")
    return 200, {"status": "started"}


def op_pause():
    run = get_run()
    if run["state"] != "running":
        return 409, {"error": f"当前状态为 {run['state']}，无法暂停"}
    update_run(state="paused")
    log_event("run", "已暂停：停止派发后续步骤与重试")
    return 200, {"status": "paused"}


def op_resume():
    run = get_run()
    if run["state"] != "paused":
        return 409, {"error": f"当前状态为 {run['state']}，无法恢复"}
    update_run(state="running")
    log_event("run", "恢复：从停处继续")
    return 200, {"status": "running"}


def op_reset():
    run = get_run()
    gen = run["generation"] + 1
    with _db_lock, _connect() as c:
        c.execute("DELETE FROM steps")
        c.execute("DELETE FROM attempts")
        c.execute("DELETE FROM events")
    update_run(state="idle", verdict=None, generation=gen,
               fail_next=0, delay_next=0, confirm_attempt=None)
    log_event("run", "已重置，可重新开始演练")
    return 200, {"status": "idle", "generation": gen}


def op_config(body):
    run = get_run()
    if run["state"] != "idle":
        return 409, {"error": "仅空闲状态可修改配置"}
    cfg = run["config"]
    for sid, name in STEP_DEFS:
        if sid in body and isinstance(body[sid], dict):
            t = body[sid].get("timeout", cfg[sid]["timeout"])
            r = body[sid].get("retries", cfg[sid]["retries"])
            cfg[sid] = {"timeout": min(60.0, max(0.5, float(t))),
                        "retries": min(5, max(0, int(r)))}
    update_run(config_json=json.dumps(cfg))
    log_event("run", "已更新各步骤超时与重试配置")
    return 200, {"status": "ok", "config": cfg}


def op_chaos(body):
    run = get_run()
    if run["state"] not in ("running", "paused"):
        return 409, {"error": "仅运行中/已暂停可装配故障"}
    kind = (body or {}).get("type")
    if kind == "fail":
        update_run(fail_next=1)
        log_event("chaos", "已装配：下一步失败（一次性）")
        return 200, {"status": "armed", "type": "fail"}
    if kind == "delay":
        update_run(delay_next=1)
        log_event("chaos", "已装配：下一步回执延迟（一次性，作用于重启步骤）")
        return 200, {"status": "armed", "type": "delay"}
    return 400, {"error": "未知故障类型"}


def op_confirm(body):
    run = get_run()
    if run["state"] != "awaiting_confirm":
        return 409, {"error": f"当前状态为 {run['state']}，无需确认"}
    result = (body or {}).get("result")
    step = next((s for s in get_steps() if s["step_id"] == "restart"), None)
    cfg = run["config"]["restart"]
    if result == "restarted":
        set_step("restart", status="success", finished_at=time.time(),
                 detail="值班员确认已重启")
        update_run(state="running", confirm_attempt=None)
        log_event("confirm", "值班员确认【已重启】→ 继续后续检查")
        return 200, {"status": "confirmed", "action": "continue"}
    if result == "not_restarted":
        if step["retries_used"] < cfg["retries"]:
            set_step("restart", status="pending",
                     retries_used=step["retries_used"] + 1,
                     detail="确认未重启，等待重试")
            update_run(state="running", confirm_attempt=None)
            log_event("confirm",
                      f"值班员确认【未重启】→ 按设置重试（第 {step['retries_used'] + 1} 次重试）")
            return 200, {"status": "confirmed", "action": "retry"}
        set_step("restart", status="failed", finished_at=time.time(),
                 detail="确认未重启且无剩余重试")
        update_run(confirm_attempt=None)
        finish_run_failure("确认重启未生效且无剩余重试")
        return 200, {"status": "confirmed", "action": "failed"}
    return 400, {"error": "result 须为 restarted 或 not_restarted"}


# ---------------------------------------------------------------- 策略草稿 / 预检 / 发布

class PolicyValidationError(ValueError):
    pass


class PublishConflict(Exception):
    pass


def validate_policy(body):
    """校验并规范化一份策略；非法输入整体拒绝。"""
    if not isinstance(body, dict):
        raise PolicyValidationError("策略必须是 JSON 对象")
    key = str(body.get("key", "")).strip()
    prefix = str(body.get("value_prefix", "")).strip()
    equal = body.get("require_equal")
    if not KEY_RE.match(key):
        raise PolicyValidationError(
            "探测键须为 1~128 位字母/数字/._:/-，且不能以符号开头")
    if not VALUE_PREFIX_RE.match(prefix):
        raise PolicyValidationError("值前缀须为 1~64 位字母/数字/._:/-")
    if not isinstance(equal, bool):
        raise PolicyValidationError("require_equal 必须是布尔值")
    return {"key": key, "value_prefix": prefix, "require_equal": equal}


def policy_hash(policy):
    raw = json.dumps(policy, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def _policy_fields(row):
    """从草稿/生效行中取出参与哈希与校验的三个字段。"""
    return {"key": row["key"], "value_prefix": row["value_prefix"],
            "require_equal": bool(row["require_equal"])}


def get_policy_draft():
    with _db_lock, _connect() as c:
        row = dict(c.execute("SELECT * FROM policy_draft WHERE id=1").fetchone())
    row["require_equal"] = bool(row["require_equal"])
    return row


def get_active_policy():
    with _db_lock, _connect() as c:
        row = dict(c.execute("SELECT * FROM policy_active WHERE id=1").fetchone())
    row["require_equal"] = bool(row["require_equal"])
    return row


def op_policy_draft(body):
    """保存草稿。若探测键/前缀/相等要求任一变化则 revision+1，
    并在同一事务内把进行中的预检作废，避免旧结果批准新草稿。"""
    if _policy_locked():
        return 409, {"error": f"演练进行中（{get_run()['state']}）不可修改策略草稿"}
    policy = validate_policy(body)
    h = policy_hash(policy)
    with _db_lock, _connect() as c:
        cur = dict(c.execute("SELECT * FROM policy_draft WHERE id=1").fetchone())
        old = {"key": cur["key"], "value_prefix": cur["value_prefix"],
               "require_equal": bool(cur["require_equal"])}
        changed = old != policy
        revision = cur["revision"] + (1 if changed else 0)
        c.execute("UPDATE policy_draft SET revision=?, key=?, value_prefix=?,"
                  " require_equal=?, updated_at=? WHERE id=1",
                  (revision, policy["key"], policy["value_prefix"],
                   1 if policy["require_equal"] else 0, time.time()))
        if changed:
            c.execute("UPDATE policy_preflight SET status='superseded',"
                      " finished_at=?, detail='草稿已变更，结果作废'"
                      " WHERE status IN ('running','passed')", (time.time(),))
    if changed:
        log_event("policy", f"策略草稿已修改（r{revision}）：键 {policy['key']}，"
                            f"前缀 {policy['value_prefix']}，"
                            f"{'要求' if policy['require_equal'] else '不要求'}读回相等")
    else:
        log_event("policy", "策略草稿内容未变，版本号与既有预检保持不变")
    return 200, {"status": "ok", "draft": get_policy_draft(),
                 "changed": changed, "hash": h}


def _preflight_stale(preflight, draft_revision, draft_hash, generation):
    """预检结果是否已不再对应当前草稿与本轮演练代次。"""
    if preflight["draft_revision"] != draft_revision:
        return True
    if preflight["draft_hash"] != draft_hash:
        return True
    # 演练代次只在一次完整演练生命周期内不变；预检发起后若重置/重开，
    # 演练代次变化，旧结果同样不得用于发布。
    return preflight["generation"] != generation


def _cas_preflight(token, statuses, status, stage, detail, finished=True):
    """仅当预检处于允许的状态时落定，返回是否成功。"""
    placeholders = ",".join("?" for _ in statuses)
    with _db_lock, _connect() as c:
        cur = c.execute(
            f"UPDATE policy_preflight SET status=?, stage=?, detail=?, finished_at=?"
            f" WHERE token=? AND status IN ({placeholders})",
            (status, stage, detail,
             time.time() if finished else None, token, *statuses))
        return cur.rowcount == 1


def _probe_policy_once(policy):
    """用草稿对缓存/示例应用做一次实际探测；不写入生效策略。"""
    url = APP_URL + "/probe?" + urlencode({
        "key": policy["key"],
        "value_prefix": policy["value_prefix"],
        "require_equal": "1" if policy["require_equal"] else "0",
    })
    status, body = http_json("GET", url, timeout=3.0)
    ok = status == 200 and body.get("status") == "ok"
    return ok, body


def _run_preflight(token, policy, draft_revision, draft_hash, generation):
    """版本化预检：两轮健康探测 + 两轮应用读写回环。
    每轮结束前用 CAS 校验草稿版本、草稿哈希和演练代次；
    任何一次变化都作废旧预检（status=superseded），绝不批准发布。"""
    active = get_active_policy()
    with _db_lock, _connect() as c:
        cur = c.execute(
            "UPDATE policy_preflight SET status='running', stage='checks',"
            " detail='开始预检', started_at=? WHERE token=? AND status='pending'",
            (time.time(), token))
        if cur.rowcount != 1:
            # 已被新发起的预检/草稿变更作废，或已被并发处理，不再执行
            log_event("policy", f"预检 {token} 启动前已被取代，跳过")
            return
        # 同一时刻只允许一个新预检在跑；只取代更早的记录，
        # 避免迟到的旧线程把更新、已通过的预检误作废。
        c.execute("UPDATE policy_preflight SET status='superseded', finished_at=?,"
                  " detail='已被更新的预检取代'"
                  " WHERE status IN ('running','passed')"
                  " AND id < (SELECT id FROM policy_preflight WHERE token=?)",
                  (time.time(), token))
    log_event("policy", f"预检开始（草稿 r{draft_revision}，演练代次 {generation}）")

    checks = ["缓存健康探测", "应用读写回环"] * 2
    for i, label in enumerate(checks, 1):
        # 每轮开始前先核对草稿/代次，避免在已变化的上下文里继续跑
        cur = get_policy_draft()
        if (cur["revision"] != draft_revision
                or policy_hash(_policy_fields(cur)) != draft_hash
                or get_run()["generation"] != generation):
            if _cas_preflight(token, ("running",), "superseded", "stale",
                              "草稿或演练代次已变化，预检作废", finished=True):
                log_event("policy", f"预检 {token} 作废：草稿或演练代次已变化")
            return
        try:
            if i % 2 == 1:
                status, body = http_json("GET", CACHE_URL + "/health", timeout=3.0)
                ok = status == 200
                detail = f"健康探测 HTTP {status}"
            else:
                ok, body = _probe_policy_once(policy)
                detail = (f"应用回环 {body.get('status', '?')}，"
                          f"写入前缀 {policy['value_prefix']}")
        except Exception as e:
            ok, detail = False, f"{label} 异常: {e}"
        if not ok:
            if _cas_preflight(token, ("running",), "failed", "checks",
                              f"第 {i}/4 项 {label} 失败：{detail}"):
                log_event("policy", f"预检失败（第 {i}/4 项）：{detail}")
            return
        with _db_lock, _connect() as c:
            c.execute("UPDATE policy_preflight SET stage=?, detail=? WHERE token=?"
                      " AND status='running'",
                      (f"checks:{i}/4", f"第 {i}/4 项 {label} 通过", token))

    # 全部通过后再做一次最终校验，然后 CAS 落定为 passed
    cur = get_policy_draft()
    changed = (cur["revision"] != draft_revision
               or policy_hash(_policy_fields(cur)) != draft_hash
               or get_run()["generation"] != generation)
    if changed:
        if _cas_preflight(token, ("running",), "superseded", "stale",
                          "预检结束时草稿或演练代次已变化，结果作废"):
            log_event("policy", f"预检 {token} 作废：批准前校验未通过")
        return
    if _cas_preflight(token, ("running",), "passed", "done",
                      f"全部 4 项通过；目标版本 v{active['version'] + 1}"):
        log_event("policy", f"预检通过（草稿 r{draft_revision}），可发布为 v"
                            f"{active['version'] + 1}")


def op_policy_preflight():
    if _policy_locked():
        return 409, {"error": f"演练进行中（{get_run()['state']}）不可发起预检"}
    draft = get_policy_draft()
    policy = {"key": draft["key"], "value_prefix": draft["value_prefix"],
              "require_equal": draft["require_equal"]}
    h = policy_hash(policy)
    gen = get_run()["generation"]
    token = uuid.uuid4().hex[:16]
    with _db_lock, _connect() as c:
        c.execute("UPDATE policy_preflight SET status='superseded', finished_at=?,"
                  " detail='被新发起的预检取代'"
                  " WHERE status IN ('running','passed')", (time.time(),))
        c.execute("INSERT INTO policy_preflight(token, draft_revision, draft_hash,"
                  " generation, status, stage, detail, started_at)"
                  " VALUES (?,?,?,?,'pending','queued','排队中',?)",
                  (token, draft["revision"], h, gen, time.time()))
    threading.Thread(target=_run_preflight, daemon=True,
                     args=(token, policy, draft["revision"], h, gen)).start()
    log_event("preflight", f"已发起预检 {token}（草稿 r{draft['revision']}，"
                           f"演练代次 {gen}）")
    return 200, {"status": "started", "token": token,
                 "draft_revision": draft["revision"], "generation": gen}


def op_policy_publish(body):
    token = str((body or {}).get("token", ""))
    if _policy_locked():
        return 409, {"error": f"演练进行中（{get_run()['state']}）不可发布策略"}
    draft = get_policy_draft()
    h = policy_hash(_policy_fields(draft))
    gen = get_run()["generation"]
    try:
        with _db_lock, _connect() as c:
            p = c.execute("SELECT * FROM policy_preflight WHERE token=?",
                          (token,)).fetchone()
            if not p:
                return 409, {"error": "预检不存在，请重新预检"}
            p = dict(p)
            if p["draft_revision"] != draft["revision"]:
                return 409, {"error": "草稿版本已变化，请重新预检"}
            if p["draft_hash"] != h:
                return 409, {"error": "草稿内容已变化，请重新预检"}
            if p["generation"] != gen:
                return 409, {"error": "演练代次已变化，请重新预检"}
            if p["status"] != "passed":
                return 409, {"error": f"预检状态为 {p['status']}，未通过不得发布"}
            active = dict(c.execute("SELECT * FROM policy_active WHERE id=1").fetchone())
            new_version = active["version"] + 1
            now = time.time()
            # 先在事务内锁定预检结果：仅当仍为 passed 时可消费；
            # 后续任何冲突都抛异常回滚，生效策略保持原样。
            cur = c.execute(
                "UPDATE policy_preflight SET status='published', finished_at=?,"
                " detail=? WHERE token=? AND status='passed'",
                (now, f"已发布为 v{new_version}", token))
            if cur.rowcount != 1:
                raise PublishConflict("预检已被并发发布使用，请重新预检")
            # CAS：仅当生效版本未被其他发布更新时才切换
            cur = c.execute(
                "UPDATE policy_active SET version=?, key=?, value_prefix=?,"
                " require_equal=?, published_at=?, publish_seq=publish_seq+1"
                " WHERE id=1 AND version=?", (new_version, draft["key"],
                draft["value_prefix"], 1 if draft["require_equal"] else 0, now,
                active["version"]))
            if cur.rowcount != 1:
                raise PublishConflict("生效版本已被其他发布更新，请刷新后重试")
            c.execute("INSERT INTO policy_versions(version, key, value_prefix,"
                      " require_equal, published_at, publish_seq) VALUES (?,?,?,?,?,?)",
                      (new_version, draft["key"], draft["value_prefix"],
                       1 if draft["require_equal"] else 0, now,
                       active["publish_seq"] + 1))
    except PublishConflict as e:
        log_event("policy", f"策略发布失败（已回滚）：{e}")
        return 409, {"error": str(e)}
    log_event("policy", f"策略发布成功：v{active['version']} → v{new_version}；"
                        f"键 {draft['key']}，前缀 {draft['value_prefix']}，"
                        f"{'要求' if draft['require_equal'] else '不要求'}读回相等")
    return 200, {"status": "published", "version": new_version,
                 "policy": {"key": draft["key"],
                            "value_prefix": draft["value_prefix"],
                            "require_equal": draft["require_equal"]}}


# ---------------------------------------------------------------- HTTP 接口

class Handler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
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
        path = urlparse(self.path).path
        if path == "/":
            with open(PAGE_PATH, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/state":
            return self._send(200, full_state())
        if path == "/api/policy/active":
            active = get_active_policy()
            return self._send(200, {"version": active["version"],
                                    "policy": {"key": active["key"],
                                               "value_prefix": active["value_prefix"],
                                               "require_equal": active["require_equal"]},
                                    "published_at": active["published_at"]})
        return self._send(404, {"error": "not_found"})

    def do_POST(self):
        path = urlparse(self.path).path
        body = self._body()
        ops = {
            "/api/start": lambda: op_start(),
            "/api/pause": lambda: op_pause(),
            "/api/resume": lambda: op_resume(),
            "/api/reset": lambda: op_reset(),
            "/api/config": lambda: op_config(body),
            "/api/chaos": lambda: op_chaos(body),
            "/api/confirm": lambda: op_confirm(body),
            "/api/policy/draft": lambda: op_policy_draft(body),
            "/api/policy/preflight": lambda: op_policy_preflight(),
            "/api/policy/publish": lambda: op_policy_publish(body),
        }
        op = ops.get(path)
        if not op:
            return self._send(404, {"error": "not_found"})
        try:
            code, obj = op()
        except PolicyValidationError as e:
            code, obj = 400, {"error": str(e)}
        except Exception as e:
            code, obj = 500, {"error": str(e)}
        return self._send(code, obj)

    def log_message(self, fmt, *args):
        print(f"[orchestrator] {fmt % args}", flush=True)


if __name__ == "__main__":
    init_db()
    threading.Thread(target=dispatcher, daemon=True).start()
    print(f"[orchestrator] listening on :{PORT}, cache={CACHE_URL}, app={APP_URL}, "
          f"db={DB_PATH}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
