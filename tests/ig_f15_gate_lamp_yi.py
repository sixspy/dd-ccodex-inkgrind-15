"""inkgrind-15 红测 · 乙写法 + 五页确认。

乙口径：未清洗完只登记「影子下一色相意向」，清洗戳齐后原子升正切换色相。
意向条写在清洗闸边栏，绝不改分散釜当前色相；影子意向不能显示成当前色。
分散釜服务、研磨看板服务、色样实验室服务各自负责本服务的红，
禁止单点救齐三红。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.sqlite_boot import get_database

KETTLE = 3
RESIDUE = "紫罗兰"
NEXT_HUE = "品红"
FRONTEND = Path(__file__).resolve().parents[1] / "frontend"


def test_unwashed_intent_is_shadow_only(client, auth_headers):
    """失败测乙：未清洗完只登记影子意向，分散釜当前色相保持紫罗兰。"""
    r = client.post(
        "/api/wash/intent",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "next_hue": NEXT_HUE},
    )
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == "shadow"
    assert body["promoted"] is False
    assert body["next_hue"] == NEXT_HUE

    kettle = client.get(f"/api/kettles/{KETTLE}", headers=auth_headers).json()["kettle"]
    assert kettle["current_hue"] == RESIDUE  # 意向单不能提前改当前色相
    assert kettle["wash_complete"] is False


def test_shadow_intent_lives_in_gate_sidebar_not_on_board(client, auth_headers):
    """意向条在清洗闸边栏可见；研磨看板不得把意向显示成当前色相。"""
    client.post(
        "/api/wash/intent",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "next_hue": NEXT_HUE},
    )
    sidebar = client.get(f"/api/wash/intents/{KETTLE}", headers=auth_headers)
    assert sidebar.status_code == 200
    intents = sidebar.json()["intents"]
    assert len(intents) == 1
    assert intents[0]["next_hue"] == NEXT_HUE
    assert intents[0]["promoted"] == 0

    kettle = client.get(f"/api/kettles/{KETTLE}", headers=auth_headers).json()["kettle"]
    assert kettle["current_hue"] == RESIDUE

    board = client.get("/api/board", headers=auth_headers).json()
    hues = [c["hue_name"] for col in board["columns"] for c in col["cards"]]
    assert NEXT_HUE not in hues  # 新色卡片在戳齐之前不得出现


def test_kettle_page_shows_violet_residue_and_gray_grind_button(client, auth_headers):
    """釜壁紫痕要在分散釜页看见；开磨按钮在未清洗时保持灰态。"""
    kettle = client.get(f"/api/kettles/{KETTLE}", headers=auth_headers).json()["kettle"]
    assert kettle["current_hue"] == RESIDUE
    assert kettle["grind_enabled"] is False
    assert kettle["wash_complete"] is False

    panel = (FRONTEND / "views" / "KettlePanel.js").read_text(encoding="utf-8")
    assert "开磨" in panel
    assert ":disabled" in panel  # 灰态要能在分散釜页直接看见
    assert "grind_enabled" in panel


def test_lab_rejects_swatch_driven_by_shadow_intent(client, auth_headers):
    """色样实验室不能凭意向单开比对，收到意向单应退回。"""
    intent = client.post(
        "/api/wash/intent",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "next_hue": NEXT_HUE},
    ).json()
    lot = client.post(
        "/api/lots",
        headers=auth_headers,
        json={"lot_code": "IG-SHADOW-01", "hue_name": NEXT_HUE, "kettle_no": KETTLE},
    ).json()

    r = client.post(
        "/api/lab/swatch",
        headers=auth_headers,
        json={
            "lot_id": lot["id"],
            "target_l": 48.0,
            "target_a": 58.0,
            "target_b": 12.0,
            "measured_l": 48.1,
            "measured_a": 57.8,
            "measured_b": 12.2,
        },
    )
    assert r.status_code == 422

    db = get_database()
    row = db.conn.execute(
        "SELECT COUNT(*) AS c FROM swatch_board WHERE lot_id=?",
        (lot["id"],),
    ).fetchone()
    assert row["c"] == 0  # 没有为新色开卡
    assert intent["promoted"] is False


def test_dispatch_queue_excludes_unwashed_new_hue(client, auth_headers):
    """调度队列不能收未清洗的新色：即便被标成可调度也要被清洗闸挡下。"""
    lot = client.post(
        "/api/lots",
        headers=auth_headers,
        json={"lot_code": "IG-SHADOW-02", "hue_name": NEXT_HUE, "kettle_no": KETTLE},
    ).json()
    client.post(
        "/api/wash/intent",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "next_hue": NEXT_HUE},
    )
    db = get_database()
    db.conn.execute(
        "UPDATE dispatch_slots SET schedulable=1 WHERE lot_id=?",
        (lot["id"],),
    )
    db.conn.commit()

    queue = client.get("/api/dispatch/queue", headers=auth_headers).json()["queue"]
    assert all(item["lot_id"] != lot["id"] for item in queue)
    assert all(item["hue_name"] != NEXT_HUE for item in queue)


def test_intent_promotes_atomically_only_after_wash_stamp(client, auth_headers):
    """清洗戳齐后意向原子升正：意向转正式 + 当前色相切换同笔完成。"""
    client.post(
        "/api/wash/intent",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "next_hue": NEXT_HUE},
    )
    early = client.post(
        "/api/wash/promote",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "next_hue": NEXT_HUE},
    )
    assert early.status_code == 422

    client.post(
        "/api/wash/start",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "target_hue": NEXT_HUE},
    )
    done = client.post(
        "/api/wash/complete",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "passed": True},
    )
    assert done.json()["completed_at"]

    promoted = client.post(
        "/api/wash/promote",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "next_hue": NEXT_HUE},
    )
    assert promoted.status_code == 200
    assert promoted.json()["status"] == "promoted"

    kettle = client.get(f"/api/kettles/{KETTLE}", headers=auth_headers).json()["kettle"]
    assert kettle["current_hue"] == NEXT_HUE
    assert kettle["grind_enabled"] is True

    intents = client.get(f"/api/wash/intents/{KETTLE}", headers=auth_headers).json()["intents"]
    assert intents[0]["promoted"] == 1
    records = client.get(f"/api/wash/switches/{KETTLE}", headers=auth_headers).json()["records"]
    assert len(records) == 1
    assert records[0]["to_hue"] == NEXT_HUE


def test_completion_timestamp_and_stamp_share_one_source(client, auth_headers):
    """完成时刻和戳要同一来源：边栏意向再整齐，没有完成时刻也不算洗完。"""
    client.post(
        "/api/wash/intent",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "next_hue": NEXT_HUE},
    )
    db = get_database()
    db.conn.execute(
        "UPDATE kettle_units SET wash_complete=1 WHERE kettle_no=?",
        (KETTLE,),
    )
    db.conn.commit()

    r = client.post(
        "/api/wash/promote",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "next_hue": NEXT_HUE},
    )
    assert r.status_code == 422
    kettle = client.get(f"/api/kettles/{KETTLE}", headers=auth_headers).json()["kettle"]
    assert kettle["current_hue"] == RESIDUE


def test_grind_start_is_blocked_while_unwashed_and_audits_actor(client, auth_headers):
    """釜壁还挂紫痕时开磨按钮保持灰（接口同样拒绝），开磨须留登录人审计。"""
    blocked = client.post(
        f"/api/kettles/{KETTLE}/grind-start",
        headers=auth_headers,
        json={"next_hue": NEXT_HUE},
    )
    assert blocked.status_code == 422

    client.post(
        "/api/wash/start",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "target_hue": NEXT_HUE},
    )
    client.post(
        "/api/wash/complete",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "passed": True},
    )
    ok = client.post(
        f"/api/kettles/{KETTLE}/grind-start",
        headers=auth_headers,
        json={"next_hue": NEXT_HUE},
    )
    assert ok.status_code == 200
    assert ok.json()["actor"] == "mixer01"  # 登录页是谁点的开磨
    assert ok.json()["next_hue"] == NEXT_HUE
    assert ok.json()["started_at"]


@pytest.mark.parametrize("hue", [NEXT_HUE, RESIDUE])
def test_lab_still_serves_washed_kettle_after_promotion(client, auth_headers, hue):
    """升正后新色可正常开比对（对照：未清洗时被退回）。"""
    client.post(
        "/api/wash/intent",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "next_hue": NEXT_HUE},
    )
    client.post(
        "/api/wash/start",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "target_hue": NEXT_HUE},
    )
    client.post(
        "/api/wash/complete",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "passed": True},
    )
    client.post(
        "/api/wash/promote",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "next_hue": NEXT_HUE},
    )
    kettle = client.get(f"/api/kettles/{KETTLE}", headers=auth_headers).json()["kettle"]
    assert kettle["current_hue"] == NEXT_HUE  # 戳齐升正后新色才是当前色相
    lot = client.post(
        "/api/lots",
        headers=auth_headers,
        json={"lot_code": f"IG-OK-{hue}", "hue_name": hue, "kettle_no": KETTLE},
    ).json()
    r = client.post(
        "/api/lab/swatch",
        headers=auth_headers,
        json={
            "lot_id": lot["id"],
            "target_l": 48.0,
            "target_a": 58.0,
            "target_b": 12.0,
            "measured_l": 48.1,
            "measured_a": 57.8,
            "measured_b": 12.2,
        },
    )
    assert r.status_code == 200
