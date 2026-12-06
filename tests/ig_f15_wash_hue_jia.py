"""inkgrind-15 红测 · 甲写法。

主链路：清洗未完成禁开下一色相。
甲口径：下一色相开磨与清洗完成戳并入同一数据库事务；
清洗未完成时，正式色相切换行（hue_switch_records）零增。
本文件只对清洗闸服务负责，不把分散釜/看板的修复塞进同一处。
"""

from __future__ import annotations

from backend.sqlite_boot import get_database

KETTLE = 3  # 试磨釜丙：种子里清洗未完成，釜壁残留上一色「紫罗兰」
RESIDUE = "紫罗兰"
NEXT_HUE = "品红"


def test_seed_kettle_c_unwashed_and_keeps_violet_residue(client, auth_headers):
    """复现种子现场：试磨釜丙清洗未完成，上一色紫罗兰仍挂在釜上。"""
    r = client.get(f"/api/kettles/{KETTLE}", headers=auth_headers)
    assert r.status_code == 200
    kettle = r.json()["kettle"]
    assert kettle["wash_complete"] is False
    assert kettle["current_hue"] == RESIDUE


def test_unwashed_switch_writes_zero_formal_hue_rows(client, auth_headers):
    """失败测甲：清洗未完成时清洗闸不得写入任何正式色相切换行。"""
    r = client.post(
        "/api/wash/switch-hue",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "next_hue": NEXT_HUE},
    )
    assert r.status_code == 422

    rows = client.get(f"/api/wash/switches/{KETTLE}", headers=auth_headers)
    assert rows.status_code == 200
    assert rows.json()["records"] == []

    kettle = client.get(f"/api/kettles/{KETTLE}", headers=auth_headers).json()["kettle"]
    assert kettle["current_hue"] == RESIDUE


def test_wash_start_never_overwrites_current_hue(client, auth_headers):
    """登记清洗/开磨意向不能提前改当前色相，紫痕必须留在釜上。"""
    r = client.post(
        "/api/wash/start",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "target_hue": NEXT_HUE},
    )
    assert r.status_code == 200
    kettle = client.get(f"/api/kettles/{KETTLE}", headers=auth_headers).json()["kettle"]
    assert kettle["wash_complete"] is False
    assert kettle["current_hue"] == RESIDUE


def test_switch_after_stamped_wash_is_one_atomic_transaction(client, auth_headers):
    """戳齐后正式切换：一条正式行、一次色相更新，且戳带完成时刻。"""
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
    assert done.status_code == 200
    completed_at = done.json()["completed_at"]
    assert completed_at  # 清洗戳必须带完成时刻，没有时刻不算完成

    switched = client.post(
        "/api/wash/switch-hue",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "next_hue": NEXT_HUE},
    )
    assert switched.status_code == 200

    records = client.get(f"/api/wash/switches/{KETTLE}", headers=auth_headers).json()["records"]
    assert len(records) == 1
    row = records[0]
    assert row["from_hue"] == RESIDUE
    assert row["to_hue"] == NEXT_HUE
    assert row["switched_at"]
    assert row["actor"] == "mixer01"  # 登录页是谁点的，正式行就记谁

    kettle = client.get(f"/api/kettles/{KETTLE}", headers=auth_headers).json()["kettle"]
    assert kettle["current_hue"] == NEXT_HUE
    assert kettle["wash_complete"] is True


def test_switch_requires_timestamp_not_verbal_complete(client, auth_headers):
    """口头说洗完不算：wash_complete=1 但清洗行没有 completed_at 时闸仍须拒绝。"""
    client.post(
        "/api/wash/start",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "target_hue": NEXT_HUE},
    )
    db = get_database()
    db.conn.execute(
        "UPDATE kettle_units SET wash_complete=1 WHERE kettle_no=?",
        (KETTLE,),
    )
    db.conn.commit()

    r = client.post(
        "/api/wash/switch-hue",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "next_hue": NEXT_HUE},
    )
    assert r.status_code == 422
    records = client.get(f"/api/wash/switches/{KETTLE}", headers=auth_headers).json()["records"]
    assert records == []


def test_failed_wash_keeps_gate_closed(client, auth_headers):
    """清洗不合格（passed=false）即便带时刻也不得放行正式切换。"""
    client.post(
        "/api/wash/start",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "target_hue": NEXT_HUE},
    )
    client.post(
        "/api/wash/complete",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "passed": False},
    )
    r = client.post(
        "/api/wash/switch-hue",
        headers=auth_headers,
        json={"kettle_no": KETTLE, "next_hue": NEXT_HUE},
    )
    assert r.status_code == 422
    records = client.get(f"/api/wash/switches/{KETTLE}", headers=auth_headers).json()["records"]
    assert records == []
