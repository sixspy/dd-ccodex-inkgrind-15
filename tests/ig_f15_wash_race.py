"""inkgrind-15 红测 · 争用。

两路同时在未清洗时请求切换色相，不允许两路都成功：
- 未清洗：两路都必须被闸回，正式色相切换行零增；
- 戳齐后并发正式切换：只允许一路提交，另一路冲突失败，正式行只增一条。
对应并发脚本：race_ig_f15_wash_duel.py。
"""

from __future__ import annotations

import threading

import pytest

from backend.sqlite_boot import get_database

KETTLE = 3
RESIDUE = "紫罗兰"
NEXT_HUE = "品红"


def _concurrent(client, auth_headers, path: str, payload: dict, times: int):
    barrier = threading.Barrier(times)
    results: list = []
    errors: list = []

    def hit():
        try:
            barrier.wait()
            results.append(client.post(path, headers=auth_headers, json=payload))
        except Exception as exc:  # pragma: no cover - 并发异常也算失败证据
            errors.append(exc)

    threads = [threading.Thread(target=hit) for _ in range(times)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results, errors


def test_dual_unwashed_switch_requests_both_rejected(client, auth_headers):
    """争用失败测：两路同时在未清洗时切换色相，必须双双失败、零正式行。"""
    results, errors = _concurrent(
        client,
        auth_headers,
        "/api/wash/switch-hue",
        {"kettle_no": KETTLE, "next_hue": NEXT_HUE},
        2,
    )
    assert not errors
    assert len(results) == 2
    assert sorted(r.status_code for r in results) == [422, 422]

    records = client.get(f"/api/wash/switches/{KETTLE}", headers=auth_headers).json()["records"]
    assert records == []
    kettle = client.get(f"/api/kettles/{KETTLE}", headers=auth_headers).json()["kettle"]
    assert kettle["current_hue"] == RESIDUE


def test_dual_unwashed_intents_never_touch_current_hue(client, auth_headers):
    """并发影子意向可以各登记一条边栏意向，但当前色相一律不动。"""
    results, errors = _concurrent(
        client,
        auth_headers,
        "/api/wash/intent",
        {"kettle_no": KETTLE, "next_hue": NEXT_HUE},
        2,
    )
    assert not errors
    assert all(r.status_code == 201 for r in results)

    intents = client.get(f"/api/wash/intents/{KETTLE}", headers=auth_headers).json()["intents"]
    assert len(intents) == 2
    assert all(i["promoted"] == 0 for i in intents)

    kettle = client.get(f"/api/kettles/{KETTLE}", headers=auth_headers).json()["kettle"]
    assert kettle["current_hue"] == RESIDUE


def test_concurrent_promotion_after_stamp_allows_only_one(client, auth_headers):
    """戳齐后两路并发升正：只准一路成功，正式色相切换行恰好一条。"""
    for _ in range(2):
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

    results, errors = _concurrent(
        client,
        auth_headers,
        "/api/wash/promote",
        {"kettle_no": KETTLE, "next_hue": NEXT_HUE},
        2,
    )
    assert not errors
    codes = sorted(r.status_code for r in results)
    assert codes == [200, 409]

    records = client.get(f"/api/wash/switches/{KETTLE}", headers=auth_headers).json()["records"]
    assert len(records) == 1
    kettle = client.get(f"/api/kettles/{KETTLE}", headers=auth_headers).json()["kettle"]
    assert kettle["current_hue"] == NEXT_HUE


@pytest.mark.parametrize("times", [2, 4])
def test_grind_start_storm_while_unwashed_all_blocked(client, auth_headers, times):
    """未清洗时并发点开磨：全部保持灰，无一成功。"""
    results, errors = _concurrent(
        client,
        auth_headers,
        f"/api/kettles/{KETTLE}/grind-start",
        {"next_hue": NEXT_HUE},
        times,
    )
    assert not errors
    assert len(results) == times
    assert all(r.status_code == 422 for r in results)

    db = get_database()
    row = db.conn.execute(
        "SELECT COUNT(*) AS c FROM grind_start_events WHERE kettle_no=?",
        (KETTLE,),
    ).fetchone()
    assert row["c"] == 0
    kettle = client.get(f"/api/kettles/{KETTLE}", headers=auth_headers).json()["kettle"]
    assert kettle["current_hue"] == RESIDUE
    assert kettle["grind_enabled"] is False
