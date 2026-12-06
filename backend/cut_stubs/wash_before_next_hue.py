"""清洗未完成禁开下一色相（inkgrind-15）。

正确性口径：
- 清洗戳必须带完成时刻（wash_runs.completed_at 非空）且 passed=1，
  完成时刻与戳来自同一行，口头说洗完（只翻 kettle_units.wash_complete）不算；
- 未清洗完只允许登记影子下一色相意向，意向不得改分散釜当前色相；
- 清洗戳齐后意向才可原子升正为正式色相切换。
"""

from __future__ import annotations

from typing import Any


class WashGateError(RuntimeError):
    pass


def latest_wash_run(conn: Any, kettle_no: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM wash_runs WHERE kettle_no=? ORDER BY id DESC LIMIT 1",
        (kettle_no,),
    ).fetchone()
    if row is None:
        return None
    return {k: row[k] for k in row.keys()}


def _kettle_flag(conn: Any, kettle_no: int) -> int:
    row = conn.execute(
        "SELECT wash_complete FROM kettle_units WHERE kettle_no=?",
        (kettle_no,),
    ).fetchone()
    return int(row["wash_complete"]) if row is not None else 0


def is_wash_certified(conn: Any, kettle_no: int) -> bool:
    """读侧闸（实验室开卡、调度入队）：清洗行合格，或历史干净釜无清洗行。

    没有任何清洗行的历史干净釜（种子即 wash_complete=1）视为已认证；
    一旦开过清洗（/wash/start），就必须等带完成时刻的合格戳才算完。
    口头把 wash_complete 翻回 1 而无 completed_at 不算。
    """
    run = latest_wash_run(conn, kettle_no)
    if not run:
        return _kettle_flag(conn, kettle_no) == 1
    return bool(run.get("completed_at")) and bool(run.get("passed"))


def is_hue_switch_unlocked(conn: Any, kettle_no: int) -> bool:
    """写侧闸（正式色相切换/升正/开磨）：必须存在带完成时刻的合格清洗戳。"""
    run = latest_wash_run(conn, kettle_no)
    return bool(run) and bool(run.get("completed_at")) and bool(run.get("passed"))


def assert_wash_certified(conn: Any, kettle_no: int) -> dict[str, Any]:
    """读侧校验：实验室/调度用，历史干净釜放行。"""
    run = latest_wash_run(conn, kettle_no)
    if not run:
        if _kettle_flag(conn, kettle_no) == 1:
            return {}
        raise WashGateError("清洗未完成，禁止切换下一色相")
    if not run.get("completed_at"):
        raise WashGateError("清洗戳缺少完成时刻，禁止切换下一色相")
    if not run.get("passed"):
        raise WashGateError("清洗不合格，禁止切换下一色相")
    return run


def assert_hue_switch_unlocked(conn: Any, kettle_no: int) -> dict[str, Any]:
    """写侧校验：没有带完成时刻的合格清洗戳，一律不得动当前色相。"""
    run = latest_wash_run(conn, kettle_no)
    if not run:
        raise WashGateError("清洗未完成，禁止切换下一色相")
    if not run.get("completed_at"):
        raise WashGateError("清洗戳缺少完成时刻，禁止切换下一色相")
    if not run.get("passed"):
        raise WashGateError("清洗不合格，禁止切换下一色相")
    return run


def assert_wash_before_hue_switch(kettle: dict[str, Any], next_hue: str) -> None:
    """兼容旧入口的字典级校验；正式链路以带连接的 assert_wash_certified 为准。"""
    if not kettle.get("wash_complete"):
        raise WashGateError("清洗未完成，禁止切换下一色相")
    last = kettle.get("current_hue") or kettle.get("last_wash_hue")
    if last and last != next_hue and not kettle.get("wash_complete"):
        raise WashGateError(f"上一色相 {last} 清洗未完成")


def find_pending_intent(conn: Any, kettle_no: int, next_hue: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT * FROM hue_shadow_intents
        WHERE kettle_no=? AND next_hue=? AND promoted=0
        ORDER BY id DESC LIMIT 1
        """,
        (kettle_no, next_hue),
    ).fetchone()
    if row is None:
        return None
    return {k: row[k] for k in row.keys()}


def assert_intent_ready_to_promote(conn: Any, kettle_no: int, next_hue: str) -> dict[str, Any]:
    intent = find_pending_intent(conn, kettle_no, next_hue)
    if not intent:
        raise WashGateError("没有待升正的影子色相意向")
    assert_hue_switch_unlocked(conn, kettle_no)
    return intent


def wash_complete_payload(kettle_no: int, hue: str) -> dict[str, Any]:
    return {"kettle_no": kettle_no, "target_hue": hue, "wash_complete": True}
