"""清洗闸与色相切换（inkgrind-15）。

两条正确性口径并存、互不混用：
- 甲写法 switch-hue：清洗完成戳与正式色相切换并入同一数据库事务，
  清洗未完成则正式色相切换行零增；
- 乙写法 intent/promote：未清洗完只登记影子下一色相意向（边栏），
  清洗戳齐后原子升正为正式切换。
意向条永远不改分散釜当前色相。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend.auth_session import require_user
from backend.cut_stubs.wash_before_next_hue import (
    WashGateError,
    assert_hue_switch_unlocked,
    assert_intent_ready_to_promote,
    is_wash_certified,
    latest_wash_run,
)
from backend.sqlite_boot import WRITE_LOCK, Database, fetch_all, fetch_one, get_database

router = APIRouter(prefix="/api/wash", tags=["wash"])

# 色相切换是读-判-写临界区，写锁串行化所有清洗闸写请求（同时覆盖并发切换/升正）。
_HUE_LOCK = WRITE_LOCK


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _safe_rollback(conn: sqlite3.Connection) -> None:
    """共享连接下 SELECT 抛错可能没有活动事务，无事务时不回滚。"""
    if conn.in_transaction:
        conn.rollback()


def _current_hue(kettle: dict[str, Any]) -> str | None:
    return kettle.get("last_wash_hue")


class WashStartBody(BaseModel):
    kettle_no: int
    target_hue: str = Field(min_length=2, max_length=48)


@router.post("/start")
def start_wash(
    body: WashStartBody,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    kettle = fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (body.kettle_no,))
    if not kettle:
        raise HTTPException(status_code=404, detail="釜不存在")
    now = _now()
    with WRITE_LOCK:
        db.conn.execute(
            "INSERT INTO wash_runs(kettle_no,target_hue,started_at,passed) VALUES(?,?,?,0)",
            (body.kettle_no, body.target_hue, now),
        )
        # 只挂「清洗中」状态，绝不动当前色相——上一色残留要留在釜上直到戳齐。
        db.conn.execute(
            "UPDATE kettle_units SET wash_complete=0 WHERE kettle_no=?",
            (body.kettle_no,),
        )
        db.conn.commit()
    return {
        "kettle_no": body.kettle_no,
        "status": "washing",
        "current_hue": _current_hue(kettle),
    }


class WashCompleteBody(BaseModel):
    kettle_no: int
    passed: bool = True


@router.post("/complete")
def complete_wash(
    body: WashCompleteBody,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    run = latest_wash_run(db.conn, body.kettle_no)
    if not run:
        raise HTTPException(status_code=404, detail="没有进行中的清洗行")
    now = _now()
    with WRITE_LOCK:
        # 完成时刻与戳写在同一来源（同一清洗行），不接受口头完成。
        db.conn.execute(
            "UPDATE wash_runs SET completed_at=?, passed=? WHERE id=?",
            (now if body.passed else None, 1 if body.passed else 0, run["id"]),
        )
        db.conn.execute(
            "UPDATE kettle_units SET wash_complete=? WHERE kettle_no=?",
            (1 if body.passed else 0, body.kettle_no),
        )
        db.conn.commit()
    return {
        "kettle_no": body.kettle_no,
        "wash_complete": body.passed,
        "completed_at": now if body.passed else None,
        "wash_run_id": run["id"],
    }


class HueSwitchBody(BaseModel):
    kettle_no: int
    next_hue: str = Field(min_length=2, max_length=48)


@router.post("/switch-hue")
def switch_hue(
    body: HueSwitchBody,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    """甲写法：戳不齐就 422 且正式行零增；戳齐则同事务落正式行+换当前色相。"""
    kettle = fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (body.kettle_no,))
    if not kettle:
        raise HTTPException(status_code=404, detail="釜不存在")
    try:
        with _HUE_LOCK:
            run = assert_hue_switch_unlocked(db.conn, body.kettle_no)
            duplicate = fetch_one(
                db.conn,
                "SELECT id FROM hue_switch_records WHERE kettle_no=? AND to_hue=? ORDER BY id DESC LIMIT 1",
                (body.kettle_no, body.next_hue),
            )
            if duplicate:
                raise HTTPException(status_code=409, detail="该色相已有正式切换行，禁止重复切换")
            now = _now()
            from_hue = _current_hue(kettle)
            try:
                cur = db.conn.execute(
                    """
                    INSERT INTO hue_switch_records(kettle_no,from_hue,to_hue,wash_run_id,actor,switched_at)
                    VALUES(?,?,?,?,?,?)
                    """,
                    (body.kettle_no, from_hue, body.next_hue, run.get("id"), user["username"], now),
                )
            except sqlite3.IntegrityError as exc:
                _safe_rollback(db.conn)
                raise HTTPException(status_code=409, detail="并发色相切换冲突，已有一路先行提交") from exc
            record_id = cur.lastrowid
            db.conn.execute(
                "UPDATE kettle_units SET last_wash_hue=? WHERE kettle_no=?",
                (body.next_hue, body.kettle_no),
            )
            db.conn.commit()
    except WashGateError as exc:
        _safe_rollback(db.conn)
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "kettle_no": body.kettle_no,
        "next_hue": body.next_hue,
        "switch_record_id": record_id,
        "switched_at": now,
        "actor": user["username"],
    }


class HueIntentBody(BaseModel):
    kettle_no: int
    next_hue: str = Field(min_length=2, max_length=48)


@router.post("/intent", status_code=201)
def register_intent(
    body: HueIntentBody,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    """乙写法：只登记影子意向到清洗闸边栏，不触碰分散釜当前色相。"""
    kettle = fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (body.kettle_no,))
    if not kettle:
        raise HTTPException(status_code=404, detail="釜不存在")
    now = _now()
    with WRITE_LOCK:
        cur = db.conn.execute(
            """
            INSERT INTO hue_shadow_intents(kettle_no,next_hue,actor,created_at,promoted)
            VALUES(?,?,?,?,0)
            """,
            (body.kettle_no, body.next_hue, user["username"], now),
        )
        db.conn.commit()
    return {
        "intent_id": cur.lastrowid,
        "kettle_no": body.kettle_no,
        "next_hue": body.next_hue,
        "status": "shadow",
        "promoted": False,
        "current_hue": _current_hue(kettle),
    }


@router.post("/promote")
def promote_intent(
    body: HueIntentBody,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    """乙写法：戳齐后把影子意向原子升正为正式色相切换。"""
    kettle = fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (body.kettle_no,))
    if not kettle:
        raise HTTPException(status_code=404, detail="釜不存在")
    try:
        with _HUE_LOCK:
            intent = assert_intent_ready_to_promote(db.conn, body.kettle_no, body.next_hue)
            run = latest_wash_run(db.conn, body.kettle_no)
            now = _now()
            # 先原子占位：只有仍处于影子态（promoted=0）的意向能更新成功，
            # 并发另一路拿到 rowcount=0，干净地以 409 失败而不是撞约束。
            placeholder = db.conn.execute(
                "UPDATE hue_shadow_intents SET promoted_at=? WHERE id=? AND promoted=0",
                (now, intent["id"]),
            )
            if placeholder.rowcount == 0:
                _safe_rollback(db.conn)
                raise HTTPException(status_code=409, detail="影子意向已升正，禁止重复切换色相")
            try:
                cur = db.conn.execute(
                    """
                    INSERT INTO hue_switch_records(kettle_no,from_hue,to_hue,wash_run_id,actor,switched_at)
                    VALUES(?,?,?,?,?,?)
                    """,
                    (
                        body.kettle_no,
                        _current_hue(kettle),
                        body.next_hue,
                        run["id"] if run else None,
                        user["username"],
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                _safe_rollback(db.conn)
                raise HTTPException(status_code=409, detail="并发色相切换冲突，已有一路先行提交") from exc
            record_id = cur.lastrowid
            db.conn.execute(
                "UPDATE hue_shadow_intents SET promoted=1, switch_record_id=? WHERE id=?",
                (record_id, intent["id"]),
            )
            db.conn.execute(
                "UPDATE kettle_units SET last_wash_hue=? WHERE kettle_no=?",
                (body.next_hue, body.kettle_no),
            )
            db.conn.commit()
    except WashGateError as exc:
        _safe_rollback(db.conn)
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "kettle_no": body.kettle_no,
        "next_hue": body.next_hue,
        "status": "promoted",
        "switch_record_id": record_id,
        "switched_at": now,
        "actor": user["username"],
    }


@router.get("/switches/{kettle_no}")
def list_switches(
    kettle_no: int,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    return {
        "records": fetch_all(
            db.conn,
            "SELECT * FROM hue_switch_records WHERE kettle_no=? ORDER BY id",
            (kettle_no,),
        )
    }


@router.get("/intents/{kettle_no}")
def list_intents(
    kettle_no: int,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    return {
        "intents": fetch_all(
            db.conn,
            "SELECT * FROM hue_shadow_intents WHERE kettle_no=? ORDER BY id",
            (kettle_no,),
        )
    }


@router.get("/history/{kettle_no}")
def wash_history(
    kettle_no: int,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    return {
        "runs": fetch_all(
            db.conn,
            "SELECT * FROM wash_runs WHERE kettle_no=? ORDER BY id DESC LIMIT 20",
            (kettle_no,),
        ),
        "certified": is_wash_certified(db.conn, kettle_no),
    }
