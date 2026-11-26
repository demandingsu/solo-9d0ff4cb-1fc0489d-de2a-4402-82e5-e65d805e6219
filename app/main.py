"""演出提词器服务 (FastAPI + SQLite) —— 左右双台分屏领词版。

业务规则
--------
* 导演通过 POST /api/script 提交完整提词稿，行号从 1 起连续。
  每行可用 ``prompters`` 指定归属（1 号机 / 2 号机 / 两台）；未标注的行视为两台共用，
  两台都要领到。亦接受单数别名 ``prompter``。
* 两台提词器 (id=1,2) 各自凭"上次领到的行号"调用 POST /api/prompters/{id}/lines，
  领词沿用原稿行号，只取分给本台的下一行（跳过不属于本台的行号）；开场 last_line_no 传 0。
* 本台跳过的行号不能拿来领词：
  - 请求的 last_line_no 大于本台进度 -> 409 跳号拒绝 (reason=gap)，进度不变；
  - 请求值小于本台进度（含恰好落在跳过行号上的旧值）-> 视为重发，
    幂等返回本台当前已领到的那行，进度不回退。
* 已到本台稿尾（后面没有再分给本台的行）时返回 status=no_line，不推进进度；
  换稿/续稿后用同一请求即可领到新行。
* 换稿以生效时的领取状态为准，逐行按行号升序校验，首处违规即报该行号并整份退回，
  继续用原稿：
  - 任一台领过的行，新稿必须保留该行号、原文，且仍分给领过它的设备；
  - 未领过的行可以改词、改归属；
  - 任何一行都不能补派给已经越过它的设备 (reason=backfill_forbidden)。
* 全部状态保存在 SQLite（含每行归属与两台进度），重启后照原进度续领、重发。
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import asynccontextmanager, contextmanager
from typing import Iterator, Literal

from fastapi import Depends, FastAPI, HTTPException, Path
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator

DB_PATH = os.environ.get("PROMPTER_DB", "/data/prompter.db")
PROMPTER_IDS = (1, 2)
OWNER_BITS = {1: 1 << 0, 2: 1 << 1}  # 1 号机 bit0，2 号机 bit1；共用 = 3
BOTH_MASK = OWNER_BITS[1] | OWNER_BITS[2]

# 同一进程内对写事务串行化，保证领词/换稿的读-改-写原子性。
_state_lock = threading.RLock()


def encode_owners(ids: list[int]) -> int:
    mask = 0
    for pid in ids:
        mask |= OWNER_BITS[pid]
    return mask


def decode_owners(mask: int) -> list[int]:
    return [pid for pid in PROMPTER_IDS if mask & OWNER_BITS[pid]]


# --------------------------------------------------------------------------- #
# 模型
# --------------------------------------------------------------------------- #
class ScriptLineIn(BaseModel):
    line_no: int = Field(..., description="行号，从 1 开始且必须连续")
    text: str = Field(..., description="提词文字（允许空字符串）")
    prompters: list[int] | None = Field(
        default=None,
        description="分给哪些提词器，取值 1/2；省略或传 null 视为两台共用。亦可用单数别名 prompter",
    )

    @model_validator(mode="before")
    @classmethod
    def _accept_singular_alias(cls, data: object) -> object:
        # 兼容 {"line_no":1,"text":"...","prompter":1} 的单数写法；
        # 单数别名可能传整数，统一归一成列表，交给后续校验。
        if isinstance(data, dict):
            data = {**data}
            if "prompters" not in data and "prompter" in data:
                data["prompters"] = data["prompter"]
            if isinstance(data.get("prompters"), int):
                data["prompters"] = [data["prompters"]]
        return data

    @field_validator("line_no")
    @classmethod
    def _check_line_no(cls, v: int) -> int:
        if v < 1:
            raise ValueError("line_no 必须从 1 开始")
        return v


class ScriptSubmit(BaseModel):
    lines: list[ScriptLineIn] = Field(..., description="完整提词稿（校对/续稿同样提交整份）")


class ScriptLineOut(BaseModel):
    line_no: int
    text: str
    prompters: list[int] = Field(..., description="该行分给的提词器；[1,2] 表示两台共用")


class FetchRequest(BaseModel):
    last_line_no: int = Field(
        ..., ge=0, description="本台上次领到的行号，开场传 0；重发已成功的请求时传同一值"
    )


class LineResponse(BaseModel):
    status: Literal["ok", "no_line"]
    prompter_id: int
    last_line_no: int = Field(..., description="处理后该台的当前进度（已领到的最大行号）")
    line: ScriptLineOut | None = None


class ProgressOut(BaseModel):
    prompter_id: int
    last_line_no: int


class ScriptInfoOut(BaseModel):
    total_lines: int
    version: int


class ScriptOut(BaseModel):
    total_lines: int
    version: int
    lines: list[ScriptLineOut]


# --------------------------------------------------------------------------- #
# 数据库
# --------------------------------------------------------------------------- #
def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS script_lines (
                line_no INTEGER PRIMARY KEY,
                text    TEXT NOT NULL,
                owners  INTEGER NOT NULL DEFAULT 3
            );
            CREATE TABLE IF NOT EXISTS prompters (
                prompter_id  INTEGER PRIMARY KEY,
                last_line_no INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        # 兼容旧库：早期表结构没有 owners 列，补列并把旧行全部视为两台共用。
        columns = {row[1] for row in conn.execute("PRAGMA table_info(script_lines)")}
        if "owners" not in columns:
            conn.execute(
                "ALTER TABLE script_lines ADD COLUMN owners INTEGER NOT NULL DEFAULT 3"
            )
        for pid in PROMPTER_IDS:
            conn.execute(
                "INSERT OR IGNORE INTO prompters(prompter_id, last_line_no) VALUES (?, 0)",
                (pid,),
            )
        conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('version', '0')")
        conn.commit()


# --------------------------------------------------------------------------- #
# 依赖
# --------------------------------------------------------------------------- #
def validate_prompter(
    prompter_id: int = Path(..., description="提词器编号，仅 1 或 2"),
) -> int:
    if prompter_id not in PROMPTER_IDS:
        raise HTTPException(status_code=404, detail="提词器不存在，仅允许 id=1 或 2")
    return prompter_id


# --------------------------------------------------------------------------- #
# 应用
# --------------------------------------------------------------------------- #
@asynccontextmanager
async def lifespan(_app: FastAPI) -> Iterator[None]:
    init_db()
    yield


app = FastAPI(
    title="演出提词器 API（左右分台领词）",
    description=(
        "两台提词器凭上次领到的行号顺序领取分给本台的台词；导演可中途提交完整新稿，"
        "每行可指定 1 号机、2 号机或两台共用。已领行保留原文与归属，"
        "且不能补派给已越过该行的设备。"
    ),
    version="2.0.0",
    lifespan=lifespan,
)


@app.get("/health", tags=["运维"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/progress", response_model=list[ProgressOut], tags=["提词器"])
def list_progress() -> list[ProgressOut]:
    """查看两台提词器当前进度（已领到的最大行号）。"""
    with db() as conn:
        rows = conn.execute(
            "SELECT prompter_id, last_line_no FROM prompters ORDER BY prompter_id"
        ).fetchall()
    return [ProgressOut(**dict(r)) for r in rows]


@app.get("/api/prompters/{prompter_id}/progress", response_model=ProgressOut, tags=["提词器"])
def get_progress(prompter_id: int = Depends(validate_prompter)) -> ProgressOut:
    with db() as conn:
        row = conn.execute(
            "SELECT prompter_id, last_line_no FROM prompters WHERE prompter_id=?",
            (prompter_id,),
        ).fetchone()
    return ProgressOut(**dict(row))


@app.post(
    "/api/prompters/{prompter_id}/lines",
    response_model=LineResponse,
    tags=["提词器"],
    responses={
        409: {
            "description": "跳号拒绝：last_line_no 超过该台当前进度（跳过的行号不能拿来领词）",
            "content": {
                "application/json": {
                    "example": {
                        "detail": {
                            "reason": "gap",
                            "prompter_id": 1,
                            "submitted_last_line_no": 5,
                            "current_last_line_no": 3,
                        }
                    }
                }
            },
        }
    },
)
def fetch_line(
    payload: FetchRequest,
    prompter_id: int = Depends(validate_prompter),
) -> LineResponse:
    """领取分给本台的下一行；重发已成功的请求时幂等返回原行。"""
    last_line_no = payload.last_line_no
    bit = OWNER_BITS[prompter_id]

    with _state_lock, db() as conn:
        row = conn.execute(
            "SELECT last_line_no FROM prompters WHERE prompter_id=?", (prompter_id,)
        ).fetchone()
        current = row["last_line_no"]

        # 跳号：提交的"上次行号"超过本台真实进度（也覆盖拿跳过行号来领词的情形）。
        if last_line_no > current:
            raise HTTPException(
                status_code=409,
                detail={
                    "reason": "gap",
                    "prompter_id": prompter_id,
                    "submitted_last_line_no": last_line_no,
                    "current_last_line_no": current,
                },
            )

        # 重发已成功的请求（last_line_no 落后于当前进度，可能恰好是被本台跳过的行号）：
        # 幂等返回本台当前已领到的那一行，进度不回退、也不会转而去领跳过的行。
        if last_line_no < current:
            line_row = conn.execute(
                "SELECT line_no, text, owners FROM script_lines WHERE line_no=?",
                (current,),
            ).fetchone()
            if line_row is None:
                # 理论上不会发生：进度指向的行必然存在于当前稿且分给本台。
                raise HTTPException(status_code=500, detail="内部错误：进度指向的行缺失")
            return LineResponse(
                status="ok",
                prompter_id=prompter_id,
                last_line_no=current,
                line=ScriptLineOut(
                    line_no=line_row["line_no"],
                    text=line_row["text"],
                    prompters=decode_owners(line_row["owners"]),
                ),
            )

        # last_line_no == current：沿原稿行号向后找分给本台的下一行（跳过非本台的行）。
        line_row = conn.execute(
            "SELECT line_no, text, owners FROM script_lines "
            "WHERE line_no > ? AND (owners & ?) != 0 ORDER BY line_no LIMIT 1",
            (current, bit),
        ).fetchone()
        if line_row is None:
            # 本台稿尾：报暂无，不推进。换稿/续稿后用同一请求即可领到新行。
            return LineResponse(
                status="no_line",
                prompter_id=prompter_id,
                last_line_no=current,
                line=None,
            )

        next_no = line_row["line_no"]
        conn.execute(
            "UPDATE prompters SET last_line_no=? WHERE prompter_id=?",
            (next_no, prompter_id),
        )
        conn.commit()
        return LineResponse(
            status="ok",
            prompter_id=prompter_id,
            last_line_no=next_no,
            line=ScriptLineOut(
                line_no=line_row["line_no"],
                text=line_row["text"],
                prompters=decode_owners(line_row["owners"]),
            ),
        )


@app.get("/api/script", response_model=ScriptInfoOut, tags=["稿件"])
def get_script_info() -> ScriptInfoOut:
    with db() as conn:
        total = conn.execute("SELECT COUNT(*) AS c FROM script_lines").fetchone()["c"]
        version = int(
            conn.execute("SELECT value FROM meta WHERE key='version'").fetchone()["value"]
        )
    return ScriptInfoOut(total_lines=total, version=version)


@app.get("/api/script/lines", response_model=ScriptOut, tags=["稿件"])
def get_script() -> ScriptOut:
    """查看当前完整稿件，含每行文字与分台归属。"""
    with db() as conn:
        rows = conn.execute(
            "SELECT line_no, text, owners FROM script_lines ORDER BY line_no"
        ).fetchall()
        version = int(
            conn.execute("SELECT value FROM meta WHERE key='version'").fetchone()["value"]
        )
    return ScriptOut(
        total_lines=len(rows),
        version=version,
        lines=[
            ScriptLineOut(
                line_no=r["line_no"], text=r["text"], prompters=decode_owners(r["owners"])
            )
            for r in rows
        ],
    )


@app.post(
    "/api/script",
    status_code=200,
    tags=["稿件"],
    responses={
        409: {
            "description": "新稿被退回：结构不连续、归属非法，或与领取状态/已越过行冲突",
            "content": {
                "application/json": {
                    "example": {
                        "detail": {
                            "reason": "backfill_forbidden",
                            "line_no": 2,
                            "message": "第 2 行不能补派给已越过该行的提词器 1，整份新稿退回",
                        }
                    }
                }
            },
        }
    },
)
def submit_script(payload: ScriptSubmit) -> JSONResponse:
    """提交完整提词稿（首稿 / 校对新稿 / 稿尾续写均走此接口）。

    每行可带 ``prompters``（如 [1]、[2]、[1,2]）；省略即为两台共用。
    校验顺序：先结构（行号连续无重复、归属合法），再在锁内按行号升序与两台领取状态
    逐行比对；首处违规即退回整份新稿，原稿继续供词、各台进度不变。
    全部通过后在一个 SQLite 事务内原子替换稿件并提升版本号。
    """
    submitted = payload.lines

    # ---- 结构校验：1..N 连续，无重复，无缺号 ----
    seen: set[int] = set()
    for expected, item in enumerate(submitted, start=1):
        if item.line_no in seen:
            return _reject(
                reason="duplicate_line_no",
                line_no=item.line_no,
                message=f"行号重复：第 {expected} 条数据的 line_no={item.line_no} 已出现过",
            )
        seen.add(item.line_no)
        if item.line_no != expected:
            return _reject(
                reason="non_consecutive_line_no",
                line_no=item.line_no,
                message=(
                    f"行号不连续：第 {expected} 条数据应为 line_no={expected}，"
                    f"实际为 {item.line_no}"
                ),
            )

    # ---- 归属校验：每行至少分给一台，且只允许 1/2；省略 -> 两台共用 ----
    new_lines: dict[int, tuple[str, int]] = {}
    for item in submitted:
        owner_ids = item.prompters
        if owner_ids is None:
            owner_mask = BOTH_MASK
        else:
            deduped = set(owner_ids)
            if not deduped or any(pid not in OWNER_BITS for pid in deduped):
                return _reject(
                    reason="invalid_owner",
                    line_no=item.line_no,
                    message=(
                        f"第 {item.line_no} 行归属非法：prompters 必须是非空数组，"
                        f"且元素只能是 1 或 2，实际为 {owner_ids}"
                    ),
                )
            owner_mask = encode_owners(list(deduped))
        new_lines[item.line_no] = (item.text, owner_mask)

    with _state_lock, db() as conn:
        progress_rows = conn.execute(
            "SELECT prompter_id, last_line_no FROM prompters"
        ).fetchall()
        progress = {r["prompter_id"]: r["last_line_no"] for r in progress_rows}

        old_rows = conn.execute(
            "SELECT line_no, text, owners FROM script_lines"
        ).fetchall()
        old_lines = {r["line_no"]: (r["text"], r["owners"]) for r in old_rows}

        # ---- 按行号升序查首处违规，保证报错行号确定且最小 ----
        for line_no in sorted(set(new_lines) | set(old_lines)):
            new_item = new_lines.get(line_no)
            old_item = old_lines.get(line_no)
            old_mask = old_item[1] if old_item is not None else 0

            # 规则一：某台真正领过该行（旧稿分给它、且它已走到该行或更后）时，
            # 新稿必须保留行号、原文，且仍分给该台。仅"越过"但从未归属的跳过行不在此列。
            for pid in PROMPTER_IDS:
                bit = OWNER_BITS[pid]
                claimed = bool(old_mask & bit) and progress[pid] >= line_no
                if not claimed:
                    continue
                if new_item is None:
                    return _reject(
                        reason="missing_taken_line",
                        line_no=line_no,
                        message=f"新稿缺少已被提词器 {pid} 领取的行 {line_no}，整份新稿退回",
                    )
                new_text, new_mask = new_item
                old_text = old_item[0]
                if new_text != old_text:
                    return _reject(
                        reason="line_mismatch",
                        line_no=line_no,
                        message=f"第 {line_no} 行文字与已领取的原文不符，整份新稿退回",
                        submitted_text=new_text,
                        existing_text=old_text,
                    )
                if not (new_mask & bit):
                    return _reject(
                        reason="owner_removed_taken",
                        line_no=line_no,
                        message=(
                            f"第 {line_no} 行已被提词器 {pid} 领取，"
                            f"新稿不得把它从该台的归属中移除，整份新稿退回"
                        ),
                    )

            # 规则二：不能补派给已越过该行的设备（旧稿该行未分给它、它却已走到该行或更后）。
            if new_item is not None and old_item is not None:
                _, new_mask = new_item
                for pid in PROMPTER_IDS:
                    bit = OWNER_BITS[pid]
                    if (
                        not (old_mask & bit)
                        and (new_mask & bit)
                        and progress[pid] >= line_no
                    ):
                        return _reject(
                            reason="backfill_forbidden",
                            line_no=line_no,
                            message=(
                                f"第 {line_no} 行不能补派给已越过该行的提词器 {pid}，"
                                f"整份新稿退回"
                            ),
                        )

        # ---- 全部通过：原子替换稿件并提升版本号 ----
        version_row = conn.execute("SELECT value FROM meta WHERE key='version'").fetchone()
        new_version = int(version_row["value"]) + 1
        conn.execute("DELETE FROM script_lines")
        conn.executemany(
            "INSERT INTO script_lines(line_no, text, owners) VALUES (?, ?, ?)",
            [(no, text, mask) for no, (text, mask) in sorted(new_lines.items())],
        )
        conn.execute("UPDATE meta SET value=? WHERE key='version'", (str(new_version),))
        conn.commit()

    return JSONResponse(
        status_code=200,
        content={
            "status": "accepted",
            "total_lines": len(new_lines),
            "version": new_version,
            "message": "新稿已生效，已领行的行号、文字与归属保持不变",
        },
    )


def _reject(reason: str, line_no: int, message: str, **extra: object) -> JSONResponse:
    detail: dict[str, object] = {"reason": reason, "line_no": line_no, "message": message}
    detail.update(extra)
    return JSONResponse(status_code=409, content={"detail": detail})


@app.post("/internal/reset", tags=["运维"], include_in_schema=False)
def reset_state() -> JSONResponse:
    """清空稿件与两台进度（仅自测用）。

    默认关闭，只有显式设置环境变量 ALLOW_TEST_RESET=1 时才生效，
    生产镜像（Dockerfile）不设置该变量，因此该接口在容器内恒为 404。
    """
    if os.environ.get("ALLOW_TEST_RESET") != "1":
        raise HTTPException(status_code=404, detail="Not Found")
    with _state_lock, db() as conn:
        conn.execute("DELETE FROM script_lines")
        conn.execute("UPDATE prompters SET last_line_no=0")
        conn.execute("UPDATE meta SET value='0' WHERE key='version'")
        conn.commit()
    return JSONResponse(status_code=200, content={"status": "reset"})
