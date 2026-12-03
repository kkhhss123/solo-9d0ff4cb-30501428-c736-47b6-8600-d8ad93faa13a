# 停机预算演练台（Flask + Docker Compose）

给发布值班员的演练页：在一个可控的“演练时钟”下，管理**最近 30 分钟滚动窗口**
的停机预算，提交带准备延时的本地样例构建（可附一张不超过 2 MiB 的 PNG
标识图），观察预算耗尽时构建如何待发、预算恢复后如何自动续办，并通过独立的
**服务入口**确认线上实际生效的构建及其标识图。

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
7. **标识图可选、按构建 id 不可变**：提交时可附一张不超过 2 MiB 的 PNG，
   无图构建照常提交。图片未收齐、超限或保存失败时，这次构建不入队。
   只有演练把构建记为已上线后，网关才提供它的图；样例页打开时把图片地址
   固定为当次构建 id，因此换版后旧页面按原地址仍能取回原图。重置会删除
   构建与图片，旧地址失效——即使之后再次提交同名版本，新构建也是新 id。

## 用 Docker Compose 启动

```bash
docker compose up --build
# 控制台：        http://localhost:8080/
# 服务入口样例页：http://localhost:8080/gateway/   （页面右上角链接）
# 服务入口 JSON： http://localhost:8080/gateway/version
```

| 服务 | 容器端口 | 职责 |
| --- | --- | --- |
| `web` | 8000 | 演练控制台页面 + 操作 API |
| `gateway` | 8001 | 服务入口：样例页、当前版本、已上线构建的标识图（只读） |
| `proxy` (nginx) | 8080→80 | 统一入口：`/` 控制台，`/gateway/` 服务入口 |

数据与标识图保存在命名卷 `drill-data`（`/data/drill.db`、`/data/badge-images`），
两个容器共享。nginx 的 `client_max_body_size` 已放大到 4 MiB，保证 2 MiB 图片
不会在代理层被 413 拦掉。

### 演示：保留一个已打开的页面，换版后再从旧页取图

1. 打开 `http://localhost:8080/gateway/`，页面上会显示**打开时**实际生效的构建，
   并引用 `builds/<构建id>/badge.png`。先不要刷新这个页面。
2. 在控制台提交一个新版本（可附新图），推进时钟或恢复预算让它上线。
3. 换版后，旧页面里的图片地址仍指向旧构建 id；直接请求该地址（或在浏览器
   开发者工具里重新请求图片），拿到的仍是旧图。对照刷新后的 `/gateway/` 则是新图。
4. 重置演练后，旧图片地址返回 404；重新提交同名版本也不会让旧地址复活。

用命令行复现同一流程：

```bash
# 1) 提交旧版（附 PNG）并上线；保存样例页里的旧图片地址
curl -s -F version=page-old-1.0 -F prep_minutes=0 -F image=@old.png \
  http://localhost:8080/api/builds
curl -s http://localhost:8080/gateway/ > old-page.html
# 从 old-page.html 里取出 img src（形如 /gateway/builds/<id>/badge.png）

# 2) 提交新版并上线
curl -s -F version=page-new-2.0 -F prep_minutes=0 -F image=@new.png \
  http://localhost:8080/api/builds
curl -s http://localhost:8080/gateway/version   # live_version = page-new-2.0

# 3) 换版后按旧页地址取图：仍是旧图
curl -s -o old-from-old-page.png http://localhost:8080<旧 img src>
```

## 页面能做什么

- 设置停机预算（分钟）
- 补报 / 撤回停机报告（按分钟去重，撤回按报告 id 独立操作）
- 推进演练时钟（推进后重算窗口并自动续办）
- 提交带准备延时的本地样例构建（版本号唯一，就绪时刻 = 提交时钟 + 延时），
  可附一张不超过 2 MiB 的 PNG 标识图；不选文件即无图构建
- 查看构建队列（线上 / 待发·准备中 / 待发·已就绪、是否附标识图）、报告明细和事件日志
- 右上角打开服务入口样例页，核对实际生效构建及其标识图
- 一键重置演练数据（同时删除图片）

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/state` | 全量快照（预算、报告、构建、日志） |
| POST | `/api/clock/advance` | `{"minutes": 5}` 推进时钟 |
| POST | `/api/budget` | `{"budget": 4}` 设置预算 |
| POST | `/api/reports` | `{"minute": 1000}` 补报停机 |
| DELETE | `/api/reports/<id>` | 撤回指定报告 |
| POST | `/api/builds` | JSON `{"version":"x-1.0","prep_minutes":3}`（无图，原方式）；或 `multipart/form-data`，字段 `version`、`prep_minutes`、可选 `image`（PNG，≤2 MiB） |
| POST | `/api/reset` | 清空演练数据与标识图 |
| GET | `/service/version` | 控制台侧的线上版本查询 |
| GET | `gateway /version` | 服务入口 JSON（无线上构建返回 503，含 `live_build_id`、`badge_url`） |
| GET | `gateway /` | 服务入口样例页（打开时生效构建 + 标识图） |
| GET | `gateway /builds/<id>/badge.png` | 已上线构建的标识图；未上线/不存在/已重置返回 404 |

## 无 Docker 时的本地运行

仓库可在仅具备 Python 3.11 的环境运行（Flask 装到项目内 `.pylib`，
不污染系统环境）：

```bash
# 一次性准备依赖（需要网络）
python3 get-pip.py --break-system-packages --target=.pylib   # 如系统无 pip
PYTHONPATH=.pylib python3 -m pip install --target=.pylib -r requirements.txt

# 启动两个进程（:8000 控制台、:8001 网关）
./scripts/run_local.sh

# 另开终端，跑真实 HTTP 实测（43 项断言，含标识图与并发上传场景）
PYTHONPATH=.pylib python3 scripts/http_smoke.py

# 单元/接口测试（37 个用例）
PYTHONPATH=.pylib:. python3 -m unittest -v tests.test_drill

# 可选：复刻 nginx 的 /gateway/ 前缀拓扑（:8080），用来验证样例页带前缀
# 的图片地址（需先以 PUBLIC_PATH_PREFIX=/gateway 启动网关）
PUBLIC_PATH_PREFIX=/gateway ./scripts/run_local.sh
PYTHONPATH=.pylib python3 scripts/proxy_local.py   # 另开终端
```

## 目录结构

```
app/
  engine.py      核心领域引擎（纯标准库 + sqlite3，含 PNG 校验/存储，可独立单测）
  web.py         Flask 控制台（页面 + API，multipart 可选图片）
  gateway.py     服务入口（样例页、版本、按构建 id 的标识图）
  main.py        进程入口（MODE=web|gateway）
  templates/index.html    控制台单页（原生 JS，3 秒轮询）
  templates/gateway.html  服务入口样例页（打开时锁定构建 id）
tests/test_drill.py     37 个 unittest 用例
scripts/run_local.sh    本地双进程启动
scripts/http_smoke.py   真实 HTTP 全流程实测（含旧页取图与慢上传并发）
scripts/proxy_local.py  无 Docker 时模拟 nginx 的 /gateway/ 前缀（验证用）
Dockerfile / docker-compose.yml / nginx.conf
```
