# enterprise-agent

`enterprise-agent` 是一个可运行、可验证、可恢复、受控扩展的 Agent 应用底座第一版。它采用 Python + Pydantic + LangGraph/LangChain/Deep Agents + FastAPI，并把 API 与 Worker 分进程运行。离线模式不需要模型凭证或外部搜索服务，使用确定性假模型、假搜索和固定网页完成完整链路。

第一版是应用底座，不是“已经满足所有企业生产要求”的承诺：真实模型、真实搜索、生产认证、密钥管理、高可用数据库、审计归档和容量压测仍需结合部署环境补齐。

## 快速开始

```bash
uv sync --extra dev
cp .env.example .env
uv run alembic upgrade head
uv run uvicorn apps.api.main:app --reload
# 另一个终端
uv run python -m apps.worker.main
```

开发默认使用本地 SQLite；Docker Compose 使用 PostgreSQL。提交后 API 只写入运行记录和任务表，Worker 领取任务并执行 LangGraph 图。

```bash
curl -X POST http://127.0.0.1:8000/api/v1/runs \
  -H 'content-type: application/json' \
  -d '{"input":"请直接回答：什么是幂等性？"}'
curl http://127.0.0.1:8000/health
```

## 常用验证

```bash
uv run ruff check .
uv run mypy src apps
uv run pytest
uv run python -m evals.run_offline
docker compose -f deploy/compose.yaml up --build
```

四个可执行示例见 `examples/`；中文架构、状态所有权、恢复限制和 Deep Agents/LangGraph 版本能力见 `docs/`。真实模型和真实搜索测试需要显式设置 `EA_REAL_TESTS=1` 以及对应凭证，未设置时不会被 CI 假称通过。

## Trace 可视化控制台

独立前端位于 `console/trace-ui`，与 `apps/` 的 API、Worker、未来 Agent 交互入口分开。启动 API 后，在该目录运行 `npm ci && npm run dev`，访问 <http://127.0.0.1:5173>。

支持历史 Trace 搜索/分页、调用树和 Waterfall、节点输入/输出/错误、实时刷新及 JSON 导出。部分 LLM/Tool 节点为补录，界面会明确提示耗时未采集。启动、租户设置、构建和测试详见 [控制台 README](console/trace-ui/README.md)。

### 开发账号的数据查询权限

在虚拟机项目根目录运行以下命令，初始化独立的玩家档案库。批次 `vm-players-v1` 写入租户 `tenant_a` 的 100 名合成玩家，`game_a` 有 60 名，`game_b` 有 40 名。再次执行会保留已导入玩家的档案修改。

```bash
.venv/bin/python -m enterprise_agent.semantic_query.player_store
```

Worker 按 `EA_PLAYER_DATABASE_PATH` 只读打开玩家库，默认路径是项目根目录下的 `game_players.sqlite`（从该目录启动 Worker）。也可以在项目 `.env` 中指定绝对路径，给导入命令和 Worker 使用。档案包括玩家 ID、昵称、游戏、区服、等级、注册时间和最近登录时间。

在控制台右上角选择租户 `tenant_a` 和运营账号，再在聊天中输入“查询玩家 P00042”或“查询昵称为星河的玩家”。重名时可以继续输入候选玩家 ID。各账号能查看的游戏如下。

| 账号 | 可查询游戏 |
|---|---|
| `ops_admin` | `game_a`、`game_b` |
| `ops_game_a` | `game_a` |
| `ops_no_access` | 无 |

已有开发账号 `local-user` 保留 `game_a` 权限。API 使用 `X-Tenant-Id` 和 `X-User-Id` 两个开发身份头选择账号。会话、运行历史及对应 Trace 按租户和账号隔离。

服务端授权配置位于 `configs/data_access.yaml`，按 `tenant_id + user_id` 精确匹配，未配置账号默认拒绝。可通过 `EA_DATA_ACCESS_CONFIG` 指定其他路径，API 和 Worker 必须读取同一份配置。Worker 构建执行上下文时重新读取授权，包括恢复执行；客户端请求体、提示词和任务约束不能授予数据权限。撤销权限影响后续上下文构建，不撤回已返回的结果或已开始执行的查询。

```yaml
grants:
  - tenant_id: tenant_a
    user_id: local-user
    authorized_game_ids: [game_a]
```

`GET /api/v1/me` 返回当前身份和数据查询范围。更新代码后重启 API 和 Worker，后续授权文件调整会在下一次查询时生效。当前 VM 使用开发身份头，任何能访问服务的调用方都可选择账号。玩家档案查询读取持久化库，原有收入、日活和充值等运营指标继续使用内置样例数据。

Staging deployment is managed by the CD workflow.
