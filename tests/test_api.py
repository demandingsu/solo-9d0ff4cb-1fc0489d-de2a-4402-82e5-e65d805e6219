"""提词器 API 业务规则测试（左右分台领词版）。

每个测试使用独立的临时 SQLite 文件，并通过重建 app 连接模拟"重启"。
"""

from __future__ import annotations

import importlib
import os
import tempfile

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    tmpdir = tempfile.mkdtemp()
    db_path = os.path.join(tmpdir, "prompter.db")
    monkeypatch.setenv("PROMPTER_DB", db_path)

    import app.main as main

    importlib.reload(main)
    main.init_db()
    with TestClient(main.app) as c:
        c.db_path = db_path  # type: ignore[attr-defined]
        c.main = main  # type: ignore[attr-defined]
        yield c


def script(lines):
    """lines 元素可为字符串（默认两台共用）或 (text, [owners]) 元组。"""
    out = []
    for i, item in enumerate(lines, start=1):
        if isinstance(item, str):
            out.append({"line_no": i, "text": item})
        else:
            text, owners = item
            out.append({"line_no": i, "text": text, "prompters": owners})
    return {"lines": out}


def fetch(client, pid, last):
    return client.post(f"/api/prompters/{pid}/lines", json={"last_line_no": last})


# --------------------------------------------------------------------------- #
def test_health_and_empty_state(client):
    assert client.get("/health").json() == {"status": "ok"}
    info = client.get("/api/script").json()
    assert info == {"total_lines": 0, "version": 0}
    progress = client.get("/api/progress").json()
    assert progress == [
        {"prompter_id": 1, "last_line_no": 0},
        {"prompter_id": 2, "last_line_no": 0},
    ]


def test_initial_submit_and_sequential_fetch(client):
    r = client.post("/api/script", json=script(["开场白", "第二句", "第三句"]))
    assert r.status_code == 200
    assert r.json()["total_lines"] == 3

    # 开场传 0，两台提词器各自独立领词；未标注归属的行视为两台共用。
    r1 = fetch(client, 1, 0)
    assert r1.status_code == 200
    assert r1.json() == {
        "status": "ok",
        "prompter_id": 1,
        "last_line_no": 1,
        "line": {"line_no": 1, "text": "开场白", "prompters": [1, 2]},
    }
    r2 = fetch(client, 2, 0)
    assert r2.json()["line"]["line_no"] == 1
    assert r2.json()["line"]["prompters"] == [1, 2]

    r1 = fetch(client, 1, 1)
    assert r1.json()["last_line_no"] == 2
    assert r1.json()["line"]["text"] == "第二句"


def test_resend_same_request_is_idempotent(client):
    client.post("/api/script", json=script(["甲", "乙", "丙"]))
    first = fetch(client, 1, 0).json()
    # 网络重试：同样的 last_line_no=0 再发一次。
    again = fetch(client, 1, 0).json()
    assert again == first
    # 进度没有被重复推进。
    assert client.get("/api/prompters/1/progress").json()["last_line_no"] == 1
    third = fetch(client, 1, 0).json()
    assert third == first


def test_gap_request_rejected(client):
    client.post("/api/script", json=script(["甲", "乙", "丙"]))
    # 凭空跳号：还没领过第 1 行就声称 last_line_no=2。
    r = fetch(client, 1, 2)
    assert r.status_code == 409
    assert r.json()["detail"]["reason"] == "gap"
    assert r.json()["detail"]["current_last_line_no"] == 0
    # 被拒绝后进度不变，仍可正常领第 1 行。
    ok = fetch(client, 1, 0)
    assert ok.json()["line"]["line_no"] == 1
    # 已领到第 1 行后，跳号到 3 同样拒绝。
    r = fetch(client, 1, 3)
    assert r.status_code == 409
    assert r.json()["detail"]["submitted_last_line_no"] == 3


def test_end_of_script_no_line_then_continue(client):
    client.post("/api/script", json=script(["仅一句"]))
    fetch(client, 1, 0)
    # 到稿尾：先报暂无，进度不动。
    tail = fetch(client, 1, 1)
    assert tail.status_code == 200
    assert tail.json()["status"] == "no_line"
    assert tail.json()["line"] is None
    assert tail.json()["last_line_no"] == 1
    # 再请求仍是暂无。
    assert fetch(client, 1, 1).json()["status"] == "no_line"

    # 导演续稿（前缀完全一致），换稿成功。
    r = client.post("/api/script", json=script(["仅一句", "续写第二句", "第三句"]))
    assert r.status_code == 200
    # 用原来的请求（last_line_no=1）即可领到下一行。
    resumed = fetch(client, 1, 1)
    assert resumed.json() == {
        "status": "ok",
        "prompter_id": 1,
        "last_line_no": 2,
        "line": {"line_no": 2, "text": "续写第二句", "prompters": [1, 2]},
    }


def test_proofreading_keeps_serving_old_script(client):
    client.post("/api/script", json=script(["原1", "原2", "原3"]))
    fetch(client, 1, 0)  # 提词器 1 已领第 1 行
    # 导演提交与已领行冲突的新稿：首处不符即整份退回。
    r = client.post("/api/script", json=script(["改了的第一行", "新2"]))
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["reason"] == "line_mismatch"
    assert detail["line_no"] == 1
    assert detail["existing_text"] == "原1"
    assert detail["submitted_text"] == "改了的第一行"
    # 原稿与进度都不变，继续用原稿供词。
    assert client.get("/api/script").json()["total_lines"] == 3
    nxt = fetch(client, 1, 1)
    assert nxt.json()["line"]["line_no"] == 2
    assert nxt.json()["line"]["text"] == "原2"

    # 首处不符定位：第 1 行一致、第 2 行不符，应报行号 2。
    r = client.post("/api/script", json=script(["原1", "改动第二行", "原3", "新增4"]))
    assert r.status_code == 409
    assert r.json()["detail"]["line_no"] == 2

    # 缺少已领行也拒绝：先把 p1 领到第 2 行，再提交只有 1 行的新稿。
    fetch(client, 1, 2)  # p1 已领至第 2 行
    r = client.post("/api/script", json=script(["原1"]))
    assert r.status_code == 409
    assert r.json()["detail"]["reason"] == "missing_taken_line"
    assert r.json()["detail"]["line_no"] == 2
    # 退回后原稿仍是 3 行。
    assert client.get("/api/script").json()["total_lines"] == 3


def test_interleaved_switch_preserves_taken_lines(client):
    """两台提词器交错领词、中途换稿：任一台领过的行都保留原行号与文字。"""
    client.post("/api/script", json=script(["A1", "A2", "A3"]))
    fetch(client, 1, 0)   # p1 -> 1
    fetch(client, 2, 0)   # p2 -> 1
    fetch(client, 1, 1)   # p1 -> 2
    fetch(client, 2, 1)   # p2 -> 2
    fetch(client, 1, 2)   # p1 -> 3（p1 比 p2 多领一行）

    # 新稿保留 1..3 的文字，追加 4、5 行 —— 两台已领行全部兼容。
    r = client.post(
        "/api/script",
        json=script(["A1", "A2", "A3", "B4", "B5"]),
    )
    assert r.status_code == 200
    assert r.json()["version"] == 2

    # p2 当前进度为 2。模拟它重发"已成功过的"旧请求 last_line_no=1，
    # 服务端幂等返回它上次领到的第 2 行，进度不变。
    again = fetch(client, 2, 1)
    assert again.json()["line"]["line_no"] == 2
    assert again.json()["line"]["text"] == "A2"
    assert again.json()["last_line_no"] == 2
    # 再重发一次结果完全一致（可安全重试）。
    assert fetch(client, 2, 1).json() == again.json()
    # p2 带着最新进度 2 正常续领，行号在原稿之后延续，拿到新稿第 3 行。
    nxt = fetch(client, 2, 2)
    assert nxt.json()["line"] == {
        "line_no": 3, "text": "A3", "prompters": [1, 2]
    }
    assert nxt.json()["last_line_no"] == 3
    nxt = fetch(client, 2, 3)
    assert nxt.json()["line"]["line_no"] == 4
    assert nxt.json()["line"]["text"] == "B4"

    # p1（进度 3）继续领新稿追加的行。
    nxt = fetch(client, 1, 3)
    assert nxt.json()["line"]["line_no"] == 4
    assert nxt.json()["line"]["text"] == "B4"

    # 新稿若改动 p1 已领的第 3 行，即使 p2 没领到也必须拒绝（首处不符报行号 3）。
    r = client.post("/api/script", json=script(["A1", "A2", "被篡改的3", "B4"]))
    assert r.status_code == 409
    assert r.json()["detail"]["line_no"] == 3
    # 被退回后当前稿仍是 5 行的版本。
    assert client.get("/api/script").json()["total_lines"] == 5


def test_switch_then_prompter_continues(client):
    """换稿后提词器带着最新进度继续领词，行号在原稿之后延续。"""
    client.post("/api/script", json=script(["A1", "A2"]))
    fetch(client, 1, 0)
    fetch(client, 1, 1)  # p1 -> 2
    r = client.post("/api/script", json=script(["A1", "A2", "A3", "A4"]))
    assert r.status_code == 200
    r = fetch(client, 1, 2)
    assert r.json()["line"]["line_no"] == 3
    assert r.json()["line"]["text"] == "A3"
    r = fetch(client, 1, 3)
    assert r.json()["line"]["line_no"] == 4
    assert r.json()["line"]["text"] == "A4"
    assert fetch(client, 1, 4).json()["status"] == "no_line"


def test_structure_validation(client):
    # 行号重复。
    r = client.post(
        "/api/script",
        json={"lines": [{"line_no": 1, "text": "x"}, {"line_no": 1, "text": "y"}]},
    )
    assert r.status_code == 409
    assert r.json()["detail"]["reason"] == "duplicate_line_no"
    # 不从 1 开始。
    r = client.post("/api/script", json={"lines": [{"line_no": 2, "text": "x"}]})
    assert r.status_code == 409
    assert r.json()["detail"]["reason"] == "non_consecutive_line_no"
    assert r.json()["detail"]["line_no"] == 2
    # 缺号：1, 3。
    r = client.post(
        "/api/script",
        json={"lines": [{"line_no": 1, "text": "x"}, {"line_no": 3, "text": "y"}]},
    )
    assert r.status_code == 409
    assert r.json()["detail"]["line_no"] == 3
    # 原稿仍为空，结构错误没有污染数据。
    assert client.get("/api/script").json()["total_lines"] == 0


def test_invalid_prompter_id(client):
    assert fetch(client, 3, 0).status_code == 404
    r = client.post("/api/prompters/1/lines", json={"last_line_no": -1})
    assert r.status_code == 422


def test_empty_script_and_blank_lines(client):
    # 空稿允许提交：结构合法，此时领词一律 no_line。
    r = client.post("/api/script", json={"lines": []})
    assert r.status_code == 200
    assert r.json()["total_lines"] == 0
    r = fetch(client, 1, 0)
    assert r.json()["status"] == "no_line"
    assert r.json()["last_line_no"] == 0
    # 空字符串文字也是合法行。
    r = client.post("/api/script", json=script(["", "第二行"]))
    assert r.status_code == 200
    r = fetch(client, 1, 0)
    assert r.json()["line"] == {"line_no": 1, "text": "", "prompters": [1, 2]}


def test_resend_any_historical_value_returns_current_line(client):
    client.post("/api/script", json=script(["甲", "乙", "丙", "丁"]))
    for n in range(4):
        fetch(client, 1, n)  # 领到第 4 行
    # 任意落后的历史值都幂等返回"当前已领到的那一行"（第 4 行）。
    for stale in (0, 1, 2, 3):
        r = fetch(client, 1, stale)
        assert r.status_code == 200
        assert r.json()["line"]["line_no"] == 4
        assert r.json()["line"]["text"] == "丁"
        assert r.json()["last_line_no"] == 4
    assert client.get("/api/prompters/1/progress").json()["last_line_no"] == 4


def test_switch_does_not_touch_other_prompter(client):
    client.post("/api/script", json=script(["A1", "A2", "A3"]))
    fetch(client, 1, 0)
    fetch(client, 1, 1)  # p1 -> 2
    fetch(client, 2, 0)  # p2 -> 1
    client.post("/api/script", json=script(["A1", "A2", "A3", "A4"]))
    # 两台进度互不影响。
    progress = {p["prompter_id"]: p["last_line_no"] for p in client.get("/api/progress").json()}
    assert progress == {1: 2, 2: 1}
    # p2 续领。
    r = fetch(client, 2, 1)
    assert r.json()["line"]["line_no"] == 2
    assert r.json()["line"]["text"] == "A2"


def test_restart_persists_script_and_progress(client):
    """模拟进程重启：数据库文件不变，重新初始化后沿用稿件、归属与各台进度。"""
    client.post("/api/script", json=script(["持久1", "持久2", "持久3"]))
    fetch(client, 1, 0)
    fetch(client, 1, 1)  # p1 -> 2
    fetch(client, 2, 0)  # p2 -> 1

    main = client.main  # type: ignore[attr-defined]
    db_path = client.db_path  # type: ignore[attr-defined]
    del client

    importlib.reload(main)
    assert main.DB_PATH == db_path
    main.init_db()
    with TestClient(main.app) as restarted:
        # 稿件还在，归属也保留。
        info = restarted.get("/api/script/lines").json()
        assert info["total_lines"] == 3
        assert info["lines"][0]["prompters"] == [1, 2]
        # 两台进度沿用。
        progress = {p["prompter_id"]: p["last_line_no"] for p in restarted.get("/api/progress").json()}
        assert progress == {1: 2, 2: 1}
        # p1 用重启前的最后行号继续领词。
        r = restarted.post("/api/prompters/1/lines", json={"last_line_no": 2})
        assert r.json()["line"]["line_no"] == 3
        assert r.json()["line"]["text"] == "持久3"
        # p2 重发旧请求，幂等返回原来那一行。
        r = restarted.post("/api/prompters/2/lines", json={"last_line_no": 0})
        assert r.json()["line"]["line_no"] == 1
        assert r.json()["line"]["text"] == "持久1"
        assert r.json()["last_line_no"] == 1


# --------------------------------------------------------------------------- #
# 分台归属相关新增用例
# --------------------------------------------------------------------------- #
def test_split_owners_each_prompter_gets_own_lines(client):
    """1 号、2 号各领各的台词；共用行两台都要领到。"""
    r = client.post(
        "/api/script",
        json={
            "lines": [
                {"line_no": 1, "text": "共用开场", "prompters": [1, 2]},
                {"line_no": 2, "text": "左台专属", "prompters": [1]},
                {"line_no": 3, "text": "右台专属", "prompters": [2]},
                {"line_no": 4, "text": "共用结尾", "prompters": [1, 2]},
            ]
        },
    )
    assert r.status_code == 200

    # 全稿查询能看到每行归属。
    full = client.get("/api/script/lines").json()
    assert [ln["prompters"] for ln in full["lines"]] == [[1, 2], [1], [2], [1, 2]]

    # p1：1（共用）-> 2（跳过 3）-> 4
    r = fetch(client, 1, 0)
    assert r.json()["line"] == {"line_no": 1, "text": "共用开场", "prompters": [1, 2]}
    r = fetch(client, 1, 1)
    assert r.json()["line"] == {"line_no": 2, "text": "左台专属", "prompters": [1]}
    assert r.json()["last_line_no"] == 2
    r = fetch(client, 1, 2)
    assert r.json()["line"] == {"line_no": 4, "text": "共用结尾", "prompters": [1, 2]}
    assert r.json()["last_line_no"] == 4
    assert fetch(client, 1, 4).json()["status"] == "no_line"

    # p2：1（共用）-> 3（跳过 2）-> 4
    r = fetch(client, 2, 0)
    assert r.json()["line"]["line_no"] == 1
    r = fetch(client, 2, 1)
    assert r.json()["line"] == {"line_no": 3, "text": "右台专属", "prompters": [2]}
    assert r.json()["last_line_no"] == 3
    r = fetch(client, 2, 3)
    assert r.json()["line"]["line_no"] == 4
    assert fetch(client, 2, 4).json()["status"] == "no_line"


def test_omitted_prompters_defaults_to_both_and_singular_alias(client):
    """省略归属 -> 两台共用；单数别名 prompter 也被接受。"""
    r = client.post(
        "/api/script",
        json={
            "lines": [
                {"line_no": 1, "text": "省略=共用"},
                {"line_no": 2, "text": "左台", "prompter": 1},
                {"line_no": 3, "text": "右台", "prompters": None},
            ]
        },
    )
    assert r.status_code == 200
    full = client.get("/api/script/lines").json()
    assert full["lines"][0]["prompters"] == [1, 2]
    assert full["lines"][1]["prompters"] == [1]
    assert full["lines"][2]["prompters"] == [1, 2]

    # p2 跳过第 2 行直接到第 3 行。
    r = fetch(client, 2, 0)
    assert r.json()["line"]["line_no"] == 1
    r = fetch(client, 2, 1)
    assert r.json()["line"]["line_no"] == 3


def test_invalid_owner_rejected(client):
    r = client.post(
        "/api/script",
        json={"lines": [{"line_no": 1, "text": "x", "prompters": []}]},
    )
    assert r.status_code == 409
    assert r.json()["detail"]["reason"] == "invalid_owner"
    assert r.json()["detail"]["line_no"] == 1

    r = client.post(
        "/api/script",
        json={"lines": [{"line_no": 1, "text": "x", "prompters": [3]}]},
    )
    assert r.status_code == 409
    assert r.json()["detail"]["reason"] == "invalid_owner"
    # 被退回后没有稿件生效。
    assert client.get("/api/script").json()["total_lines"] == 0


def test_skipped_line_no_cannot_be_used_to_fetch(client):
    """本台跳过的行号不能拿来领词：gap 拒绝 / 落后值幂等当前行，进度都不动。"""
    client.post(
        "/api/script",
        json=script([("共用", [1, 2]), ("左台", [1]), ("右台", [2]), ("共用尾", [1, 2])]),
    )
    # p1 领到第 2 行（跳过了将来才会出现的 3 号行位置）。
    fetch(client, 1, 0)
    r = fetch(client, 1, 1)
    assert r.json()["line"]["line_no"] == 2

    # 拿还没越过、但不属于本台的行号 3 来领 -> gap 409，进度不动。
    r = fetch(client, 1, 3)
    assert r.status_code == 409
    assert r.json()["detail"]["reason"] == "gap"
    assert r.json()["detail"]["current_last_line_no"] == 2
    assert client.get("/api/prompters/1/progress").json()["last_line_no"] == 2

    # p1 继续正常领，越过第 3 行到第 4 行。
    r = fetch(client, 1, 2)
    assert r.json()["line"]["line_no"] == 4

    # 越过之后再拿跳过的行号 3 领 -> 重发语义，幂等返回当前行（第 4 行），不回退。
    r = fetch(client, 1, 3)
    assert r.status_code == 200
    assert r.json()["line"]["line_no"] == 4
    assert r.json()["last_line_no"] == 4
    assert client.get("/api/prompters/1/progress").json()["last_line_no"] == 4


def test_prompter_tail_when_no_owned_lines_ahead(client):
    """后面没有再分给本台的行时即报暂无，另一台仍可继续。"""
    client.post(
        "/api/script",
        json=script([("共用开场", [1, 2]), ("左台独幕", [1]), ("右台独幕一", [2]), ("右台独幕二", [2])]),
    )
    fetch(client, 1, 0)  # p1 -> 1
    fetch(client, 1, 1)  # p1 -> 2，之后只剩 p2 的行
    tail = fetch(client, 1, 2)
    assert tail.json()["status"] == "no_line"
    assert tail.json()["last_line_no"] == 2

    # p2 不受影响，一路领到第 4 行。
    fetch(client, 2, 0)  # -> 1
    r = fetch(client, 2, 1)
    assert r.json()["line"]["line_no"] == 3
    r = fetch(client, 2, 3)
    assert r.json()["line"]["line_no"] == 4


def test_switch_can_edit_and_reassign_unclaimed_lines(client):
    """未领过的行可以改词、改归属；换稿以生效时领取状态为准。"""
    client.post(
        "/api/script",
        json=script([("共用1", [1, 2]), ("原左台词", [1]), ("原右台词", [2]), ("共用4", [1, 2])]),
    )
    fetch(client, 1, 0)  # p1 -> 1
    fetch(client, 2, 0)  # p2 -> 1

    # 两台都只领过第 1 行：第 2、3 行允许改词并交换归属，第 4 行改词也允许（未领）。
    r = client.post(
        "/api/script",
        json=script(
            [
                ("共用1", [1, 2]),       # 已领：原文、原归属
                ("改给右台的新词", [2]),
                ("改给左台的新词", [1]),
                ("共用4改词", [1, 2]),
                ("追加第5行", [1, 2]),
            ]
        ),
    )
    assert r.status_code == 200
    assert r.json()["version"] == 2

    full = client.get("/api/script/lines").json()
    assert full["lines"][1] == {"line_no": 2, "text": "改给右台的新词", "prompters": [2]}
    assert full["lines"][2] == {"line_no": 3, "text": "改给左台的新词", "prompters": [1]}

    # p1 续领：跳过第 2 行（现在归 p2），拿到第 3 行。
    r = fetch(client, 1, 1)
    assert r.json()["line"] == {"line_no": 3, "text": "改给左台的新词", "prompters": [1]}
    # p2 续领：拿到第 2 行。
    r = fetch(client, 2, 1)
    assert r.json()["line"] == {"line_no": 2, "text": "改给右台的新词", "prompters": [2]}


def test_switch_backfill_forbidden_reports_first_line(client):
    """任何一行都不能补派给已越过它的设备；首处违规报行号，原稿继续。"""
    client.post(
        "/api/script",
        json=script([("共用1", [1, 2]), ("左台2", [1]), ("右台3", [2]), ("共用4", [1, 2])]),
    )
    # p1 领 1 -> 2（进度 2）；p2 领 1 -> 3 -> 4（跳过第 2 行，进度 4）。
    fetch(client, 1, 0)
    fetch(client, 1, 1)
    fetch(client, 2, 0)
    fetch(client, 2, 1)  # 跳过 2 拿到 3
    fetch(client, 2, 3)  # -> 4

    # 新稿把第 2 行补派给 p2（[1] -> [1,2]）：p2 已越过 2 且旧稿未分给它 -> 违规，报行号 2。
    r = client.post(
        "/api/script",
        json=script(
            [("共用1", [1, 2]), ("左台2", [1, 2]), ("右台3", [2]), ("共用4", [1, 2])]
        ),
    )
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["reason"] == "backfill_forbidden"
    assert detail["line_no"] == 2

    # 整份退回：原稿归属不变，进度不变。
    full = client.get("/api/script/lines").json()
    assert full["lines"][1]["prompters"] == [1]
    assert client.get("/api/prompters/2/progress").json()["last_line_no"] == 4

def test_switch_backfill_allowed_when_line_not_yet_passed(client):
    """边界：设备尚未越过该行时，补派允许（换稿以生效时领取状态为准）。"""
    client.post(
        "/api/script",
        json=script([("开场", [1, 2]), ("左台专属", [1]), ("右台专属", [2])]),
    )
    fetch(client, 1, 0)
    fetch(client, 2, 0)  # p2 进度 1，尚未越过第 2 行
    r = client.post(
        "/api/script",
        json=script([("开场", [1, 2]), ("左台专属改共用", [1, 2]), ("右台专属", [2])]),
    )
    assert r.status_code == 200
    # 生效后 p2 续领即可拿到新分给它的第 2 行。
    r = fetch(client, 2, 1)
    assert r.json()["line"] == {"line_no": 2, "text": "左台专属改共用", "prompters": [1, 2]}


def test_switch_cannot_remove_owner_of_taken_line(client):
    """领过的行仍须分给领过它的设备（撤派也算违规）。"""
    client.post(
        "/api/script",
        json=script([("共用1", [1, 2]), ("左台2", [1])]),
    )
    fetch(client, 1, 0)
    fetch(client, 1, 1)  # p1 已领第 2 行
    # 新稿把第 2 行改成只归 p2 —— p1 领过，拒绝。
    r = client.post(
        "/api/script",
        json=script([("共用1", [1, 2]), ("左台2", [2])]),
    )
    assert r.status_code == 409
    assert r.json()["detail"]["reason"] == "owner_removed_taken"
    assert r.json()["detail"]["line_no"] == 2


def test_switch_first_violation_is_smallest_line_no(client):
    """多处违规时报行号最小的那一处。"""
    client.post(
        "/api/script",
        json=script([("共用1", [1, 2]), ("左台2", [1]), ("左台3", [1])]),
    )
    fetch(client, 1, 0)
    fetch(client, 1, 1)
    fetch(client, 1, 2)  # p1 越过 2、3
    # 第 2 行改词（line_mismatch）且第 3 行补派 p2（backfill）-> 首处报行号 2。
    r = client.post(
        "/api/script",
        json=script([("共用1", [1, 2]), ("被改的2", [1]), ("左台3", [1, 2])]),
    )
    assert r.status_code == 409
    assert r.json()["detail"]["line_no"] == 2
    assert r.json()["detail"]["reason"] == "line_mismatch"


def test_resend_after_switch_returns_original_line(client):
    """换稿后重发历史请求，仍返回当初领到的那行，进度不回退。"""
    client.post(
        "/api/script",
        json=script([("共用1", [1, 2]), ("左台2", [1]), ("右台3", [2]), ("共用4", [1, 2])]),
    )
    fetch(client, 1, 0)  # -> 1
    fetch(client, 1, 1)  # -> 2（跳过 3）
    fetch(client, 1, 2)  # -> 4
    # 合规换稿：未领行（3 对 p1 未领）改词，已领行不动。
    r = client.post(
        "/api/script",
        json=script(
            [("共用1", [1, 2]), ("左台2", [1]), ("右台3新词", [2]), ("共用4", [1, 2])]
        ),
    )
    assert r.status_code == 200
    # 重发当初成功过的请求 last=0 / 1 / 2，全部幂等返回当前行第 4 行。
    for stale in (0, 1, 2, 3):
        r = fetch(client, 1, stale)
        assert r.status_code == 200
        assert r.json()["line"]["line_no"] == 4
        assert r.json()["line"]["text"] == "共用4"
        assert r.json()["last_line_no"] == 4


def test_restart_after_split_and_resume(client):
    """分台领词中途重启：进度、归属沿用，续领与重发均正常。"""
    client.post(
        "/api/script",
        json=script([("共用1", [1, 2]), ("左台2", [1]), ("右台3", [2]), ("共用4", [1, 2])]),
    )
    fetch(client, 1, 0)  # p1 -> 1
    fetch(client, 1, 1)  # p1 -> 2（跳过 3）
    fetch(client, 2, 0)  # p2 -> 1

    main = client.main  # type: ignore[attr-defined]
    db_path = client.db_path  # type: ignore[attr-defined]
    del client

    importlib.reload(main)
    main.init_db()
    with TestClient(main.app) as restarted:
        progress = {p["prompter_id"]: p["last_line_no"] for p in restarted.get("/api/progress").json()}
        assert progress == {1: 2, 2: 1}
        # p1 照原进度续领：跳过 3 拿到第 4 行。
        r = restarted.post("/api/prompters/1/lines", json={"last_line_no": 2})
        assert r.json()["line"]["line_no"] == 4
        # p1 重发跳过行号 3 -> 幂等当前行 4。
        r = restarted.post("/api/prompters/1/lines", json={"last_line_no": 3})
        assert r.json()["line"]["line_no"] == 4
        assert r.json()["last_line_no"] == 4
        # p2 重发旧请求 -> 原行 1；再续领拿到第 3 行。
        r = restarted.post("/api/prompters/2/lines", json={"last_line_no": 0})
        assert r.json()["line"]["line_no"] == 1
        r = restarted.post("/api/prompters/2/lines", json={"last_line_no": 1})
        assert r.json()["line"]["line_no"] == 3


def test_legacy_db_without_owners_column_migrates_to_shared(client):
    """旧版数据库（无 owners 列）启动时自动迁移，旧行全部视为两台共用。"""
    import sqlite3

    db_path = client.db_path  # type: ignore[attr-defined]
    main = client.main  # type: ignore[attr-defined]
    del client

    # 用旧版表结构造一份库。
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        DROP TABLE script_lines;
        CREATE TABLE script_lines (line_no INTEGER PRIMARY KEY, text TEXT NOT NULL);
        INSERT INTO script_lines(line_no, text) VALUES (1, '旧稿第一行'), (2, '旧稿第二行');
        """
    )
    conn.commit()
    conn.close()

    importlib.reload(main)
    main.init_db()  # 触发 ALTER TABLE 迁移
    with TestClient(main.app) as migrated:
        full = migrated.get("/api/script/lines").json()
        assert full["total_lines"] == 2
        assert all(ln["prompters"] == [1, 2] for ln in full["lines"])
        # 两台都能按旧稿行号领词。
        r = migrated.post("/api/prompters/1/lines", json={"last_line_no": 0})
        assert r.json()["line"] == {
            "line_no": 1, "text": "旧稿第一行", "prompters": [1, 2]
        }
        r = migrated.post("/api/prompters/2/lines", json={"last_line_no": 0})
        assert r.json()["line"]["line_no"] == 1
