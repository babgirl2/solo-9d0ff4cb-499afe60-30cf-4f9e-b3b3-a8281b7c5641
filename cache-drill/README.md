# 缓存重启恢复演练平台

值班员用于确认“缓存重启后，示例应用能否重新访问缓存”的演练页。
Python 标准库实现，无第三方依赖。

## 组成

| 服务 | 文件 | 端口 | 说明 |
|---|---|---|---|
| 编排器（演练页） | `app/orchestrator.py` + `app/page.html` | 8080 | 状态机 + Web 页面 + REST API |
| 模拟缓存 | `app/cache_service.py` | 9000 | 健康探测、键值读写、模拟重启并记录每次结果 |
| 示例应用 | `app/sample_app.py` | 9001 | 对缓存做写-读回环，验证应用能否访问缓存 |

## 启动（Docker Compose）

```bash
cd cache-drill
docker compose up --build
# 打开 http://localhost:8080
```

本地无 Docker 时也可直接运行（Python ≥ 3.9）：

```bash
cd cache-drill
PORT=9000 python3 app/cache_service.py &
PORT=9001 CACHE_URL=http://127.0.0.1:9000 python3 app/sample_app.py &
PORT=8080 CACHE_URL=http://127.0.0.1:9000 APP_URL=http://127.0.0.1:9001 \
  DB_PATH=./data/drill.db python3 app/orchestrator.py &
```

## 演练流水线

1. 缓存健康探测（重启前）
2. 应用访问缓存（重启前）
3. 模拟重启缓存
4. 缓存健康探测（重启后）
5. 应用访问缓存（重启后）——**只有它成功才判定“已恢复”**

每步可单独设置超时与重试次数（空闲时在页面修改）。

## 运行规则

- **故障注入**：运行中可装配一次性“下一步失败”或“下一步回执延迟”（后者作用于重启步骤）。
- **暂停/恢复**：暂停后停止派发后续步骤与重试；恢复后从停处继续。
- **重启回执超时**：编排器改查缓存服务记录的本次结果（`GET /restart_result/<attempt_id>`）：
  - 已重启 → 继续检查；
  - 结果未明 → 页面显示“待确认”并停止推进。
- **人工确认**：确认未重启 → 按设置重试；确认已重启 → 继续检查；
  确认未重启且无剩余重试 → 演练失败。
- **幂等**：状态持久化在 SQLite（`data/drill.db`，Compose 中为命名卷），
  刷新页面或重复点击不会重做已完成的动作；只有显式“重置”才会清空重来。

## API 摘要

- `GET /` 演练页；`GET /api/state` 全量状态
- `POST /api/start` `/api/pause` `/api/resume` `/api/reset`
- `POST /api/config` `{step_id:{timeout,retries}}`（仅空闲）
- `POST /api/chaos` `{"type":"fail"|"delay"}`（运行中/已暂停）
- `POST /api/confirm` `{"result":"restarted"|"not_restarted"}`（待确认时）

缓存服务测试钩子：`POST /config {"process_ms": N}` 调整重启生效耗时；
`POST /restart` 支持 `fail` / `delay_ms` / `process_ms` / `lose` 故障参数。

## 自测

```bash
python3 tests/selftest.py    # 需先启动三个服务
```

场景：正常流程、暂停-刷新-恢复、局部重试、回执迟到自动继续、
待确认后确认已重启/确认未重启重试/确认未重启无重试失败。结果见 `NOTES.md`。
