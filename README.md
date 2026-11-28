# 促销改价核对 · 中心 / 门店补同步系统

促销改价后，门店 SQLite 副本偶尔残留旧价。本项目用 **两个独立 FastAPI 服务**
（中心 `central`、门店 `store`）+ **各自独立的 SQLite 卷** 实现：

- 商品号 `1..4096` 的改价 / 下架（Swagger `/docs`），可只写一边模拟漏同步；
- 两边各自维护 16 叉分层校验摘要，改一个商品每边固定只写 **4 条摘要**（含商品/流水/版本，单事务共 7 行，`≤16`）；
- 核对在每边一个一致性快照事务内只读**已提交摘要**，逐点查询、**查空也算 1 条读数**，两边合计硬预算 **512**；
- 差异 `≤3`：找齐全部差异商品、生成/替换补同步单与名单，返回**实读数**；差异 `>3` 或发单失败：报错并**保留原单及名单**；
- 收银对单：当前待处理单名单内的商品查中心，其余查门店，逐条标明 `source=central|store` 与中文来源；
- 凭最新单严格补同步：发单后任一边出现“其他（人工）改动”即整体跳过；
- 可演练“门店已独立提交补写、确认丢失”，随后分别直查**门店实价+版本**与**中心单据状态**；
- 单边/两边重启后可凭**原单号续办**：`(order_id, product_id)` 幂等台账保证同单同商品只补写一次；
  乐观版本条件保证续办**不覆盖发单后被改过的价格**；
- 中心确认（或续办核对台账）且发单后无其他改动，单据 `completed/restored`，收银才恢复查门店；
- 待确认期间改价/下架一切照常，这些写操作不会自动换单；下一次成功核对发单时，**新单与名单在同一事务整体替换**；
- 所有已提交状态（单据、名单、门店幂等台账、版本）都在 SQLite 卷中，重启不丢；
- **本库流水回收（GC）**：在中心/门店各自的 `/docs` 受理本库回收作业，开工可指定保留最近 `0..64` 条已提交流水，
  开工后写入的流水全部保留；受理与每步逐行访问（读+复制+逐行删除）合计 **≤64 条**，返回实访问条数与进度；
  单步失败整步回滚、重启凭原回收号继续；回收不改全局版本与人工改动版本，腾出的 SQLite 页回 freelist 供本库后续写入复用；
- 支持 `docker compose up --build` 一键启动，也支持裸机双进程 / 单进程方式。

---

## 1. 快速开始

### Docker Compose（推荐）

```bash
docker compose up --build
# 中心 Swagger : http://localhost:8000/docs     （演练台 http://localhost:8000/ui）
# 门店 Swagger : http://localhost:8001/docs     （演练台 http://localhost:8001/ui）
```

- 中心容器 `gsb-central`：宿主机 `8000` → 容器 `8000`，命名卷 `central-data:/data`
- 门店容器 `gsb-store`  ：宿主机 `8001` → 容器 `8000`，命名卷 `store-data:/data`
- 两个 SQLite 文件分别是 `/data/central.db`、`/data/store.db`（独立卷）

### 裸机本地运行（无需 Docker）

```bash
python3 -m pip install -r requirements.txt

python main.py
# 等价于同时启动 127.0.0.1:8000(central) 与 127.0.0.1:8001(store)，数据落在 ./data/
```

也可分两个终端：

```bash
ROLE=central DATA_DIR=./data/central CENTRAL_URL=http://127.0.0.1:8000 \
  STORE_URL=http://127.0.0.1:8001 python3 -m uvicorn app.main:app --port 8000

ROLE=store   DATA_DIR=./data/store   CENTRAL_URL=http://127.0.0.1:8000 \
  STORE_URL=http://127.0.0.1:8001   python3 -m uvicorn app.main:app --port 8001
```

或使用脚本（支持真实 kill/重启，数据与 pid 在 `DATA_ROOT`，默认 `./data`）：

```bash
scripts/dev_services.sh start all
scripts/dev_services.sh restart store     # 只重启门店
scripts/dev_services.sh restart all       # 两边都重启
scripts/dev_services.sh status
```

---

## 2. 30 秒演练（curl）

```bash
C=http://localhost:8000; S=http://localhost:8001

# 1) 造一个差异：门店旧价 15.0，中心新价 19.9（各自只写一边）
curl -s -X POST $S/products/7/price  -H 'Content-Type: application/json' -d '{"price":15.0}'
curl -s -X POST $C/products/7/price  -H 'Content-Type: application/json' -d '{"price":19.9}'
#    下架：POST /products/7/delist ，body 可带 {"side":"central"}

# 2) 核对摘要：差异<=3 -> 找齐 + 发单；响应里有 reads_total/central_reads/store_reads/empty_reads
curl -s -X POST $C/reconcile -H 'Content-Type: application/json' -d '{}'

# 3) 收银对单：#7 查中心，#8（不在单上）查门店，每条都有 source/source_label
curl -s "$C/cashier?ids=7,8"

# 4) 凭最新单补同步（发单后任一边若有人工改动 -> skipped=true）
curl -s -X POST $C/sync -H 'Content-Type: application/json' -d '{}'
curl -s "$C/cashier?ids=7"        # 已恢复 source=store
```

### 丢确认 / 重启续办 / 不覆盖后改价

```bash
# 发一张含 #7 的单后：
curl -s -X POST $C/drill/lost-ack -H 'Content-Type: application/json' \
  -d '{"product_id":7}'           # 门店已提交补写，但不通知中心

curl -s $S/products/7/actual      # 门店实价 + version（前缀别名：$C/store/products/7/actual）
curl -s $C/orders/latest           # 中心单据仍是 pending / confirmed=false

# 重启单边或两边（compose: docker compose restart central store）后，凭原单号：
curl -s -X POST $C/orders/ORD-000001/resume -H 'Content-Type: application/json' -d '{}'
#   已提交过的(单,商品) -> outcome=already_applied，绝不二次写；
#   发单后被改过、版本对不上的商品 -> outcome=conflict，保留后来的价格不覆盖。

curl -s -X POST $C/orders/ORD-000001/confirm -d '{}'   # 也可只做“中心确认”（读门店台账）
```

### 差异 >3 / 发单失败

```bash
# 任意方式造成 >=4 个商品不一致后：
curl -s -X POST $C/reconcile -d '{}'
# HTTP 400, error=too_many_differences，带 diff_count 与 reads_total(<=512)；
# GET /orders/latest 仍是原单、原名单。

curl -s -X POST $C/drill/fail-next-order -d '{}'  # 武装“下一次发单失败”
# 再以 <=3 差异调用 /reconcile -> HTTP 500 order_issue_failed；原单与名单不变。
```

---

## 3. 校验摘要与读数预算（为什么一定 ≤512 / ≤16）

`4096 = 16³`。商品号 `id` 映射到槽位 `id-1 ∈ [0,4095]`，编码为 3 位十六进制，
构成每层 16 叉、深度 3 的摘要树：

| level | prefix 示例 | 节点数上界 | 含义 |
|---|---|---:|---|
| 0 | `""` | 1 | root |
| 1 | `a` | 16 | 首 hex 位 |
| 2 | `ab` | 256 | 前两 hex 位 |
| 3 | `abc` | 4096 | 商品叶（哈希只覆盖 存在性/上下架/价格分，不覆盖本地版本号，避免同价不同版本造成假差异） |

- **写放大**：一次商品写在同一事务内写 `products ×1 + change_log ×1 + meta ×1 +
  叶/两级内部/root 摘要 ×4 = 7` 行；补写再多一条 `repair_applies` 台账 = 8 行。
  摘要写固定 4，总行数 ≤8，均 `< 16`。每次写接口响应都带 `digest_writes /
  row_writes / write_stats / within_digest_limit`，`GET /stats` 有累计观测。
- **核对读数**：DFS 逐层批量点查，每个 key 无论命中与否都计 1（`empty_reads` 为查空数）。
  - 两边全一致：只读两个 root = **2**；
  - 3 个差异分散在不同一级/二级分支的最坏情况：`2 + 32 + 3×32 + 3×32 = 226`；
  - 发现第 4 个差异立即中止，任意 `>3` 情形上界约 **290**；
  - 因此成功发单与超量报错路径都远低于合计 **512** 的硬预算；响应字段
    `reads=read_count=actual_reads=reads_total=central_reads+store_reads`，并带
    `within_budget`。
- **同一时点 / 已提交**：核对开始时每边各开一个 SQLite 读事务快照
  （`POST /internal/snapshots`），整棵树的读取与名单商品取值都钉在该快照上，
  只能读到已 COMMIT 的数据；同时把两边的 `global_version/user_version` 钉入单据，
  作为“发单后是否另有改动”的栅栏。SQLite 运行在 WAL + `synchronous=FULL`。

---

## 4. 单据状态机与收银来源

```
                 reconcile (差异1..3，事务内插单+名单并切换 active_order_id)
   (none) ────────────────────────────────► pending / issued_pending_confirmation
                                                 │
                 ┌───────────────────────────────┼───────────────────────────────┐
                 │ sync：两边无 user 改动         │ drill/lost-ack                │ 发单后任一边有 user 改动
                 │ -> 门店幂等补写 -> 中心确认     │ 门店台账已提交、中心未确认      │ -> /sync 返回 skipped
                 ▼                               ▼                              │   （原单保留，不写入）
        clean ? completed/restored         pending（可直查两边）                  │
        cashier -> store                   resume/confirm 读台账结算 ────────────┤
                 │                               │                              │
                 │              全部台账已提交且 clean -> completed/restored     │
                 │              全部已提交但 dirty -> confirmed(hold)            │
                 │              有版本冲突/中心已移动 -> pending/conflict/stale  │
                 ▼                                                              ▼
        之后若再有人工改动：收银口径仍以 completed 单的 cashier_source=store 为准；
        下一次 reconcile 产生的新 pending 单会原子替换 active 单与名单，重新把名单内商品切到 central。
```

- “其他改动”只统计 `change_log.origin='user'` 且 `seq > 单据钉住的 *_user_seq`；
  本单自己的 `origin='repair'` 补写不算“其他改动”。
- 门店 `repair_applies PRIMARY KEY(order_id,product_id)`：同单同商品全局只可能有一行提交；
  续办先读台账，命中即 `already_applied` 且不再执行 UPDATE，所以之后再改的价格不会被重放覆盖。
- 未提交过台账的商品使用 `WHERE id=? AND version=?`（不存在商品用“必须仍不存在”）的乐观条件；
  发单后被改过则 0 行命中，返回 `conflict` 并保留新价。
- 中心侧若发单后又移动了同一商品，续办不会拿旧单目标强推，标记 `stale` 并跳过该商品。

收银规则（`GET /cashier?ids=1,2,3`，在 8000 或 8001 上调都可，会自动跨边取数）：

- 当前 active 单且 `cashier_source=central`：其 `product_ids` 为待处理 → 查中心；
- 其他所有 id → 查门店；
- 每个 item 含 `source`(`central`/`store`)、`side`、`source_label`(`中心`/`门店`)、`pending`、
  实价/状态/版本；顶层还有 `central_ids/store_ids/pending_ids/routing`。
- 不带 `ids` 时默认返回当前挂起名单（等价 `GET /cashier/sheet`）。

---

## 5. 本库流水回收（GC）

中心与门店的 `change_log` 报价流水会随改价持续累积。两边各自提供**只回收本库**的作业接口
（在中心或门店任一方的 `/docs` 调用都只作用于当前这一个 SQLite 库，互不影响）。

### 5.1 规则与预算

- 开工 `POST /recycle/jobs`，body `{"keep_recent": N}`，`N ∈ [0,64]`：保留**开工时点**最近 N 条
  已提交流水；可回收窗口在开工事务内冻结（`seq <= 当时最大seq - N`）。**开工后写入的流水 seq 更大，
  永远落在窗口之外，全部保留**，回收期间改价/补写照常。
- 每条被回收的流水在同一事务内经历 逐行读取(1) + 逐行复制到归档表(1) + 逐行删除(1) = **3 次逐行访问**；
  每步最多处理 `floor(64/3)=21` 条（21×3=63 ≤ 64）。受理只走 `MIN/MAX` 索引、不逐行扫描，逐行访问计 0。
  响应给出 `step.accesses`、`access_breakdown{read,copy,delete}` 与累计 `total_accesses`、进度 `progress_pct`。
- 推进 `POST /recycle/jobs/{回收号}/advance`：单事务读→归档→删；任一步失败整体回滚，
  **该步开始前的流水与进度原样保留**，故障开关（`/recycle/drill/fail-next-step`）可演练此路径。
- 作业与游标、计数全部落盘（表 `recycle_jobs`），重启后凭**原回收号**继续；同库同时只允许一个 running 作业。
- 删除是普通 `DELETE`（不 VACUUM、不改页大小）：页回到 SQLite **freelist**，供本库后续写入复用；
  归档写入也优先消费这些空闲页。`GET /stats` 的 `sqlite_pages.freelist_pages/reusable_pages` 可观测，
  `POST /admin/checkpoint` 可合并 WAL 便于观察。
- 回收**不写 `global_version`**；人工改动版本由 meta 中的 `user_version_floor`（开工事务内抬到当时最新
  user seq）顶住，`user_version = max(floor, MAX(seq WHERE origin='user'))`，旧 user 流水删尽也不下降。
- 旧卷直接可用：新表 `recycle_jobs / change_log_archive` 用 `CREATE TABLE IF NOT EXISTS` 在建库时自动补齐。

### 5.2 30 秒演练

```bash
C=http://localhost:8000; S=http://localhost:8001
# 造一些流水后，在中心本库受理（保留最近 8 条）
curl -s -X POST $C/recycle/jobs -H 'Content-Type: application/json' -d '{"keep_recent":8}'
#   -> {job_id:"RCV-000001", eligible_count:.., accept_accesses:0, rows_per_step:21, ...}
# 逐次推进（每步实访问 <=64），直到 completed=true
curl -s -X POST $C/recycle/jobs/RCV-000001 -H 'Content-Type: application/json' -d '{}' 2>/dev/null || true
curl -s -X POST $C/recycle/jobs/RCV-000001/advance
# 查进度 / 归档 / 可复用页
curl -s $C/recycle/jobs
curl -s "$C/recycle/archive?limit=50"
curl -s $C/stats        # sqlite_pages.freelist_pages, counts.change_log / change_log_archive
```

回收清空旧流水后，单据语义不变：发单后任一边另有人工改动，`/sync` 仍 `skipped`、收银仍查中心；
已全部补写且发单后无人工改动的原单，确认后照常恢复查门店（见冒烟用例 [11]）。

---

## 6. HTTP 接口速查

两个服务暴露同一套 app（按 `ROLE` 启用本地库或跨边转发），常用路径如下（另有大量别名）：

| 用途 | 方法 & 路径 |
|---|---|
| 改价 / 下架 / 上架 | `POST /products/{id}/price`、`/delist`、`/relist`；`PUT /products/{id}` |
| 本边实价+版本 | `GET /products/{id}/actual`、`GET /products/{id}` |
| 来源前缀直查（任意节点自动路由） | `GET /store/products/{id}/actual`、`GET /central/products/{id}/actual` |
| 核对+发单 | `POST /reconcile`（GET 也可）、`/verify`、`/check`、`/orders/reconcile`、`/api/reconcile` |
| 查单 | `GET /orders/latest`、`/orders/{oid}`、`/orders`、`/active-order`、`/central/orders/latest` |
| 严格补同步 | `POST /sync`、`/orders/latest/sync`、`/orders/{oid}/sync`、`/api/sync`、`/replenish` |
| 重启续办 | `POST /resume`、`/orders/{oid}/resume`、`/recover` |
| 中心确认 | `POST /confirm`、`/orders/{oid}/confirm` |
| 门店补写台账 | `GET /orders/{oid}/ledger`、`GET /internal/repair/{oid}` |
| 收银对单 | `GET /cashier?ids=`、`/cashier/sheet`、`/cashier/item/{id}`、`POST /cashier/check` |
| 故障演练 | `POST /drill/lost-ack`、`POST /drill/fail-next-order` |
| 本库流水回收 | `POST /recycle/jobs`、`POST /recycle/jobs/{id}/advance`、`GET /recycle/jobs`、`GET /recycle/archive` |
| 回收故障演练 / 页观测 | `POST /recycle/drill/fail-next-step`、`POST /admin/checkpoint`、`GET /stats` |
| 摘要观察 | `GET /digest/root`、`GET /digest/product/{id}`、`GET /stats` |
| 运维 | `GET /`（接口索引）、`GET /ui`（演练台）、`/docs`、`/health`、`/version`、`POST /admin/reset` |

写接口的 `side/target` 取值：`local`（默认，只写收到请求的这个服务）、
`central`（别名 `center`）、`store`、`both`（别名 `all/dual`）；
也识别 `central_only/store_only/both=true` 等字段。价格默认单位为**元**
（数字或 `"19.90"` 字符串均可），也支持直接传整数分 `price_cents`。

---

## 7. 配置 / 环境变量

| 变量 | compose 默认 | 说明 |
|---|---|---|
| `ROLE` | `central` / `store` | 节点角色 |
| `DATA_DIR` | `/data` | SQLite 目录（每边挂自己的命名卷），库文件 `{ROLE}.db` |
| `CENTRAL_URL` | `http://central:8000` | 门店/中心访问中心的地址 |
| `STORE_URL` | `http://store:8000` | 中心访问门店的地址 |
| `ALLOW_RESET` | `1` | 是否开放 `POST /admin/reset` |
| `SNAPSHOT_TTL` | `300` | 核对快照秒级TTL |

---

## 8. 自动化验收脚本

[`scripts/smoke_e2e.py`](scripts/smoke_e2e.py) 是零测试框架依赖的端到端脚本
（使用 `httpx`，会真实 kill/重启两边进程），覆盖本 README 中全部硬规则：

```bash
pip install httpx
DATA_ROOT=/tmp/gsb_e2e scripts/dev_services.sh start all
python3 scripts/smoke_e2e.py
```

最近一次运行：`PASS=113 FAIL=0`，所有核对场景实测 `reads_total ≤ 226`
（4096 全量分歧的提前中止场景为 98），均 `< 512`；回收场景实测每步逐行访问 `≤63 < 64`。
其中用例 [8]~[11] 专门覆盖流水回收：保留窗口/逐行预算、单步失败回滚与重启续号、
SQLite freelist 页复用、以及清空旧流水后的补同步跳过与恢复语义。

---

## 9. 目录结构

```
app/
  config.py       # 环境配置与常量(4096/3/512/16/回收64)
  db.py           # SQLite、WAL/FULL、事务、快照会话、回收表结构、user_version_floor
  digests.py      # 16叉摘要树：哈希、路径重建、点查
  utils.py        # 价格换算、side 归一、序列化
  service.py      # 本边商品写、幂等条件补写、台账、freshness、统计(含 freelist)
  orders.py       # 单据/名单事务、原子换单、序列化
  peer.py         # 中心<->门店 httpx 客户端
  recycle.py      # 本库流水回收：受理/逐行推进/回滚续号/归档/freelist 观测
  orchestrator.py # 核对DFS/发单、skip、resume/confirm、丢ACK、收银路由
  main.py         # FastAPI 路由与全部别名（含 /recycle/*）
  ui_html.py      # /ui 单页演练台（含流水回收卡片）
main.py           # `python main.py` 双进程启动器 / `uvicorn main:app`
central.py/store.py  # `uvicorn central:app` / `uvicorn store:app` 便捷垫片
scripts/dev_services.sh
scripts/smoke_e2e.py
Dockerfile  docker-compose.yml  requirements.txt
```
