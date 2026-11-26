# 演出提词器服务（FastAPI + SQLite）—— 左右双台分屏领词版

演出中途，导演可以随时提交一份**完整提词稿**，每行指定分给 **1 号机（左舞台）、
2 号机（右舞台）或两台共用**；未标注的行视为两台共用，两边都要领到。两台提词器各自凭
"上次领到的行号"顺序领取**分给本台**的下一行，领词沿用原稿行号、跳过非本台的行号。
已领成功的请求重发幂等返回原行，跳过的行号不能拿来领词；到本台稿尾先报"暂无"，
换稿/续稿后可用原请求继续领词。所有状态（稿件、每行归属、两台进度）落在 SQLite，
重启后照原进度续领、重发。

## 目录结构

```
.
├── app/
│   ├── __init__.py
│   └── main.py            # FastAPI 应用、SQLite 持久化、全部业务规则
├── tests/
│   └── test_api.py        # pytest 用例（TestClient，含重启/旧库迁移模拟）
├── scripts/
│   └── e2e.sh             # 对运行中服务的端到端 HTTP 自测脚本（40 项检查）
├── Dockerfile
├── docker-compose.yml     # 单服务 + 命名卷 prompter-data 持久化 /data/prompter.db
├── requirements.txt
└── README.md
```

## 快速开始（Docker Compose）

```bash
docker compose up -d --build
# 打开交互文档（可直接在页面上试交稿、分台领词、换稿）
open http://localhost:8000/docs      # Linux: xdg-open http://localhost:8000/docs
curl http://localhost:8000/health    # {"status":"ok"}
```

数据库存放在命名卷 `prompter-data`（容器内 `/data/prompter.db`），
`docker compose down` 后数据仍在；要彻底清空：`docker compose down -v`。

### 不用 Docker 的本地运行方式

```bash
pip install -r requirements.txt
export PROMPTER_DB=./prompter.db          # 默认为 /data/prompter.db
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

> 注意：必须单 worker 运行。进程内 `threading.RLock` 与 SQLite 写事务配合，
> 保证领词/换稿的"读-改-写"原子性；多 worker 进程各持一把锁会破坏该保证。

## 交稿格式

`POST /api/script` 的 body 是整份稿件，`line_no` 从 1 起连续、无重复无缺号。
每行用 `prompters` 指定归属，省略或传 `null` 即两台共用；也接受单数别名 `prompter`。

```json
{
  "lines": [
    {"line_no": 1, "text": "共用开场", "prompters": [1, 2]},
    {"line_no": 2, "text": "左台专属", "prompters": [1]},
    {"line_no": 3, "text": "右台专属", "prompters": [2]},
    {"line_no": 4, "text": "省略即共用"},
    {"line_no": 5, "text": "单数别名同样接受", "prompter": 1}
  ]
}
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/api/script` | 当前稿件行数与版本号 |
| GET | `/api/script/lines` | 当前完整稿件（含每行文字与分台归属） |
| POST | `/api/script` | 提交完整提词稿（首稿 / 校对新稿 / 稿尾续写同一接口） |
| POST | `/api/prompters/{1\|2}/lines` | 领词（body 带 `last_line_no`，开场传 0） |
| GET | `/api/prompters/{1\|2}/progress` | 查单台进度 |
| GET | `/api/progress` | 查两台进度 |

### 领词语义（核心规则）

设某台服务端进度为 `current`（已领到的最大**原稿行号**，开场为 0），请求带 `last_line_no`：

| 条件 | 行为 |
| --- | --- |
| `last_line_no > current` | **409 跳号拒绝**（`reason=gap`，含拿本台未越过的跳过行号来领），进度不变 |
| `last_line_no < current` | **重发**（含恰好落在跳过行号上的旧值）：幂等返回本台当前已领到的那行，进度不回退 |
| `last_line_no == current` 且后面还有分给本台的行 | 沿原稿行号向后取**分给本台的最小行号**（跳过非本台行），进度跳到该行号 |
| `last_line_no == current` 且后面没有本台的行 | 返回 `status=no_line`，**不推进**；换稿/续稿后同一请求即可领到新行 |

本台跳过的行号不能拿来领词：未越过时按 gap 拒绝，已越过时按重发幂等当前行，
两种情况下进度都不动。成功领词请求重发时，永远返回当初领到的那一行。

领词响应示例（注意行号可能不连续，`prompters` 标明该行归属）：

```json
{ "status": "ok", "prompter_id": 1, "last_line_no": 4,
  "line": { "line_no": 4, "text": "共用收尾", "prompters": [1, 2] } }
```

### 换稿规则（以生效时的领取状态为准）

服务端先做结构与归属校验（行号连续、`prompters` 非空且只含 1/2），再在锁内按行号
**升序**逐行比对，首处违规即返回 **409** 并在 `detail.line_no` 指出该行号，整份新稿退回，
原稿继续供词、各台进度不变：

1. **领过的行须保留原文，且仍分给领过它的设备**——某台真正领过 = 旧稿该行分给它、
   且它的进度已到该行或更后。改文字报 `line_mismatch`，撤派报 `owner_removed_taken`，
   缺行报 `missing_taken_line`；
2. **任何一行都不能补派给已越过它的设备**——旧稿该行未分给某台、该台进度却已到该行或
   更后，新稿若把它加进来报 `backfill_forbidden`；设备尚未越过该行时补派是允许的；
3. **未领过的行可以改词、改归属**，也可以追加新行（续稿）或删除尾部未领行。

全部通过后在一个 SQLite 事务内原子替换稿件并递增 `version`。

## 数据模型（SQLite）

```sql
CREATE TABLE script_lines (
  line_no INTEGER PRIMARY KEY,
  text    TEXT NOT NULL,
  owners  INTEGER NOT NULL DEFAULT 3   -- 位掩码：1=1号机，2=2号机，3=两台共用
);
CREATE TABLE prompters ( prompter_id INTEGER PRIMARY KEY, last_line_no INTEGER NOT NULL DEFAULT 0 );
CREATE TABLE meta      ( key TEXT PRIMARY KEY, value TEXT NOT NULL );  -- version
```

WAL 模式；每次请求独立连接、短事务。写操作（领词推进、换稿）由进程内 `RLock` 串行化，
读操作不加锁。旧版数据库（无 `owners` 列）启动时自动 `ALTER TABLE` 迁移，旧行全部视为
两台共用，旧进度与稿件不变。

## 在 /docs 上的试用流程

1. `POST /api/script` 提交 4 行分台稿（共用 / 仅 1 号 / 仅 2 号 / 共用）；
2. `POST /api/prompters/1/lines` 用 `{"last_line_no":0}` 领第 1 行，再带 1 领第 2 行，
   观察下一次直接跳到第 4 行（第 3 行不属于 1 号机）；
3. 用 `{"last_line_no":3}` 在越过前后各发一次：越过前 409 gap，越过后幂等返回第 4 行；
4. 两台都领到稿尾后观察 `status=no_line`，再提交追加行的完整稿，用原来的
   `last_line_no` 续领；
5. 尝试把某台已越过、原本不属于它的行改成共用，观察 409 `backfill_forbidden` 与行号；
6. `GET /api/script/lines` 查看每行文字与归属。

## 自测

```bash
pytest tests/          # 单元/接口测试
ALLOW_TEST_RESET=1 uvicorn app.main:app --port 8000   # 另一个终端：
bash scripts/e2e.sh    # 40 项 HTTP 端到端检查，脚本开头自动重置到开场状态
```

> `POST /internal/reset` 仅在环境变量 `ALLOW_TEST_RESET=1` 时存在，否则恒为 404，
> 且不出现在 `/docs`；Docker 镜像不设置该变量。

## 实测结果

测试环境：Python 3.11.2 / FastAPI 0.165.0 / uvicorn 0.54.0 / pydantic 2.14.4 /
SQLite（系统自带）。本环境未安装 Docker，容器化部分见"遗留项"。

### 1. 单元/接口测试：`pytest tests/` —— 27 passed

覆盖：开场状态、顺序领词、双机独立、重发幂等（含任意历史值与跳过行号）、跳号 409、
稿尾 `no_line` 后续写、校对冲突首处不符报行号并整份退回、缺行/重复/缺号/非法归属结构校验、
**分台归属下各领各的（跳过非本台行）、跳过行号在越过前后的两种处理、本台稿尾、
未领行改词改派、补派 409（backfill_forbidden）与未越过时允许补派的边界、
撤派已领行 409（owner_removed_taken）、首处违规取最小行号、单数别名与省略归属、
两台交错换稿、旧库无 owners 列自动迁移为共用、以及重新加载模块（模拟重启）后续领与重发**。

### 2. 真实 HTTP 端到端：`bash scripts/e2e.sh` —— PASS=40 FAIL=0（连跑两遍均通过）

对运行中的 uvicorn 进程执行完整业务流：分台交稿、跳行领词、gap 拒绝、幂等重发、
补派/改词/撤派/缺行四类换稿冲突、合规续稿、结构与归属校验。

### 3. 真实进程重启测试

同一 SQLite 文件杀掉 uvicorn 后重启：分台稿件与归属（4 行）、两台进度（p1=2、p2=3，
分别跳过对方的专属行）完整保留；p1 照原进度续领跳过第 3 行拿到第 4 行、用跳过行号 3
重发幂等返回第 4 行；p2 重发旧请求 `last_line_no=1` 幂等返回第 3 行后续领第 4 行。
生产模式（无 `ALLOW_TEST_RESET`）下 `/internal/reset` 返回 404。

### 4. 并发测试

* 20 个线程栅栏同步、对同一台发完全相同的领词请求：恰好推进一次，20 个响应返回同一行；
* 15 个可领行与 15 个跳过行交替的 30 行稿件上，多轮每轮 12 线程同发：每个归属行恰好
  推进一次，无重复、无跳号、无丢失，稿尾正确报 `no_line`。

## 遗留项 / 设计约束

1. **单 worker 约束**：原子性依赖进程内锁，水平扩容需改为多进程方案
   （如 PostgreSQL 行锁 `SELECT ... FOR UPDATE`，或为每台提词器建唯一进度行做原子 UPDATE）。
2. **重发与重复请求在协议上同形**：服务端只能凭 `last_line_no` 与当前进度的关系判断，
   无法区分网络重试与客户端重复点击；两者都按幂等返回当前行处理。客户端要领下一行时，
   应使用上次响应中返回的 `last_line_no` 作为新请求参数。
3. **无鉴权**：按题意假设内网可信环境，导演接口与提词器接口均未加认证；
   上生产前需补 API Key / 网络隔离。
4. **换稿为全量替换**：不支持 diff 式补丁，导演每次须提交整份稿件（题意如此）。
5. **本环境未安装 Docker**，`Dockerfile` 与 `docker-compose.yml` 已编写并通过 YAML/语法
   校验（沿用原镜像结构，应用代码与卷路径未变），但容器化启动未在本机实际执行；
   所有功能测试均在本机 uvicorn + SQLite 上完成。
6. 测试依赖（pytest/httpx）未写入 `requirements.txt`，运行时镜像只含生产依赖。
