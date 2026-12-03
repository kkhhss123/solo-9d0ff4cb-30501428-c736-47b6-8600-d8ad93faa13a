# 停机预算演练台（Flask + Docker Compose）

给发布值班员的演练页：在一个可控的“演练时钟”下，管理**最近 30 分钟滚动窗口**
的停机预算，提交带准备延时的本地样例构建，观察预算耗尽时构建如何待发、
预算恢复后如何自动续办，并通过独立的**服务入口**确认线上实际生效的版本。

## 领域规则

1. **滚动窗口**：预算统计区间为 `[clock_now - 29, clock_now]`，共 30 个分钟槽；
   时钟由值班员在页面手动推进，旧报告随时钟自然滑出窗口、释放预算。
2. **同分钟去重**：同一分钟可补报多份停机报告，但该分钟只扣 1 次预算；
   撤回其中一份后若仍有有效报告，该分钟继续占用，撤回最后一份才释放。
3. **预算用完可提交、不可切换**：构建照常进入 `waiting` 队列，线上版本保持不变。
4. **自动续办（FIFO）**：任何状态变化（推进时钟、撤回、改预算、提交构建）都会
   触发评估——按提交顺序检查待发构建，已到就绪时刻且**当时**预算有余才切换；
   每个候选切换前都重新核对预算，中途预算再次耗尽则停止，后面的候选不允许插队。
5. **切换不扣预算**：只有停机分钟占预算；因此预算有余时队列中所有已就绪候选
   会依次续办。
6. **服务入口与控制台分离**：网关只读数据库，对外暴露当前线上版本；
   没有已上线构建时返回 503，待发构建不会提前暴露。

## 用 Docker Compose 启动

```bash
docker compose up --build
# 控制台：    http://localhost:8080/
# 服务入口：  http://localhost:8080/gateway/version   （页面右上角链接）
# 直连网关：  http://localhost:8080/gateway/
```

| 服务 | 容器端口 | 职责 |
| --- | --- | --- |
| `web` | 8000 | 演练控制台页面 + 操作 API |
| `gateway` | 8001 | 服务入口，只读返回当前线上版本 |
| `proxy` (nginx) | 8080→80 | 统一入口：`/` 控制台，`/gateway/` 服务入口 |

数据保存在命名卷 `drill-data`（`/data/drill.db`，SQLite），两个容器共享。

## 页面能做什么

- 设置停机预算（分钟）
- 补报 / 撤回停机报告（按分钟去重，撤回按报告 id 独立操作）
- 推进演练时钟（推进后重算窗口并自动续办）
- 提交带准备延时的本地样例构建（版本号唯一，就绪时刻 = 提交时钟 + 延时）
- 查看构建队列（线上 / 待发·准备中 / 待发·已就绪）、报告明细和事件日志
- 右上角打开服务入口，核对实际生效版本
- 一键重置演练数据

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/state` | 全量快照（预算、报告、构建、日志） |
| POST | `/api/clock/advance` | `{"minutes": 5}` 推进时钟 |
| POST | `/api/budget` | `{"budget": 4}` 设置预算 |
| POST | `/api/reports` | `{"minute": 1000}` 补报停机 |
| DELETE | `/api/reports/<id>` | 撤回指定报告 |
| POST | `/api/builds` | `{"version":"x-1.0","prep_minutes":3}` 提交构建 |
| POST | `/api/reset` | 清空演练数据 |
| GET | `/service/version` | 控制台侧的线上版本查询 |
| GET | `gateway /version` | 服务入口（无线上版本返回 503） |

## 无 Docker 时的本地运行

仓库可在仅具备 Python 3.11 的环境运行（Flask 装到项目内 `.pylib`，
不污染系统环境）：

```bash
# 一次性准备依赖（需要网络）
python3 get-pip.py --break-system-packages --target=.pylib   # 如系统无 pip
PYTHONPATH=.pylib python3 -m pip install --target=.pylib -r requirements.txt

# 启动两个进程（:8000 控制台、:8001 网关）
./scripts/run_local.sh

# 另开终端，跑真实 HTTP 实测（19 项断言）
PYTHONPATH=.pylib python3 scripts/http_smoke.py

# 单元/接口测试（16 个用例）
PYTHONPATH=.pylib:. python3 -m unittest -v tests.test_drill
```

## 目录结构

```
app/
  engine.py      核心领域引擎（纯标准库 + sqlite3，可独立单测）
  web.py         Flask 控制台（页面 + API）
  gateway.py     服务入口（只读）
  main.py        进程入口（MODE=web|gateway）
  templates/index.html  单页前端（原生 JS，3 秒轮询）
tests/test_drill.py     16 个 unittest 用例
scripts/run_local.sh    本地双进程启动
scripts/http_smoke.py   真实 HTTP 三场景实测
Dockerfile / docker-compose.yml / nginx.conf
```
