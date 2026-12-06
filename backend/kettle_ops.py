"""分散釜投料与占用。"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend.auth_session import require_user
from backend.cut_stubs.dual_feed_race import DualFeedRaceError, assert_single_channel_feed
from backend.cut_stubs.dual_grind_kettle_claim import KettleClaimError, assert_kettle_not_double_claimed
from backend.cut_stubs.feed_solvent_same_pen import SamePenAlignError, assert_wet_and_solvent_same_pen
from backend.cut_stubs.kettle_align_feed import KettleAlignError, assert_kettle_aligned_for_feed
from backend.cut_stubs.solvent_valve_grind_timer import SolventValveTimerError, assert_valve_before_grind_timer
from backend.cut_stubs.wash_before_next_hue import WashGateError, assert_hue_switch_unlocked
from backend.sqlite_boot import WRITE_LOCK, Database, fetch_all, fetch_one, get_database

router = APIRouter(tags=["kettles"])

# 开磨临界区复用进程级写锁：并发点开磨只允许一路成功。
_GRIND_LOCK = WRITE_LOCK


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _safe_rollback(conn: sqlite3.Connection) -> None:
    """共享连接下 SELECT 抛错可能没有活动事务，无事务时不回滚。"""
    if conn.in_transaction:
        conn.rollback()


def kettle_dict(row: dict[str, Any] | None) -> dict[str, Any]:
    if not row:
        return {}
    wash_complete = bool(row["wash_complete"])
    return {
        "kettle_no": row["kettle_no"],
        "label": row["label"],
        "aligned": bool(row["aligned"]),
        "occupied_lot_id": row["occupied_lot_id"],
        "channel_a_open": bool(row["channel_a_open"]),
        "channel_b_open": bool(row["channel_b_open"]),
        "solvent_valve_ok": bool(row["solvent_valve_ok"]),
        # 当前色相即釜壁残留色相；影子意向不得改它，只有正式切换能改。
        "current_hue": row["last_wash_hue"],
        "last_wash_hue": row["last_wash_hue"],
        "wash_complete": wash_complete,
        # 釜壁还挂上一色时开磨按钮保持灰。
        "grind_enabled": wash_complete,
    }


@router.get("/api/kettles")
def list_kettles(
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    rows = fetch_all(db.conn, "SELECT * FROM kettle_units ORDER BY kettle_no")
    return {"kettles": [kettle_dict(r) for r in rows]}


@router.get("/api/kettles/{kettle_no}")
def get_kettle(
    kettle_no: int,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    row = fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
    if not row:
        raise HTTPException(status_code=404, detail="釜不存在")
    feeds = fetch_all(
        db.conn,
        "SELECT * FROM feed_registrations WHERE kettle_no=? ORDER BY id DESC LIMIT 10",
        (kettle_no,),
    )
    return {"kettle": kettle_dict(row), "recent_feeds": feeds}


class FeedBody(BaseModel):
    lot_id: int
    channel: str = Field(pattern="^[ABab]$")
    wet_weight_g: float = Field(gt=0)
    solvent_reduction_g: float = Field(ge=0)
    same_pen_aligned: bool = True


@router.post("/api/kettles/{kettle_no}/feed")
def register_feed(
    kettle_no: int,
    body: FeedBody,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    kettle = fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
    if not kettle:
        raise HTTPException(status_code=404, detail="釜不存在")
    lot = fetch_one(db.conn, "SELECT * FROM ink_lots WHERE id=?", (body.lot_id,))
    if not lot:
        raise HTTPException(status_code=404, detail="批次不存在")
    try:
        assert_kettle_aligned_for_feed(kettle)
        assert_single_channel_feed(kettle, body.channel)
        assert_wet_and_solvent_same_pen(
            body.wet_weight_g, body.solvent_reduction_g, body.same_pen_aligned
        )
        assert_kettle_not_double_claimed(kettle, body.lot_id)
    except (KettleAlignError, DualFeedRaceError, SamePenAlignError, KettleClaimError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    ch = body.channel.upper()
    ch_field = "channel_a_open" if ch == "A" else "channel_b_open"
    now = _now()
    with WRITE_LOCK:
        db.conn.execute(
            """
            INSERT INTO feed_registrations(
                kettle_no,lot_id,channel,wet_weight_g,solvent_reduction_g,recorded_at,same_pen_aligned
            ) VALUES(?,?,?,?,?,?,?)
            """,
            (
                kettle_no,
                body.lot_id,
                ch,
                body.wet_weight_g,
                body.solvent_reduction_g,
                now,
                1 if body.same_pen_aligned else 0,
            ),
        )
        db.conn.execute(
            f"UPDATE kettle_units SET {ch_field}=0, occupied_lot_id=? WHERE kettle_no=?",
            (body.lot_id, kettle_no),
        )
        db.conn.execute(
            "UPDATE ink_lots SET kettle_no=?, updated_at=? WHERE id=?",
            (kettle_no, now, body.lot_id),
        )
        db.conn.commit()
    return {"status": "recorded", "kettle": kettle_dict(fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,)))}


class AlignBody(BaseModel):
    aligned: bool


@router.post("/api/kettles/{kettle_no}/align")
def set_alignment(
    kettle_no: int,
    body: AlignBody,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    with WRITE_LOCK:
        db.conn.execute(
            "UPDATE kettle_units SET aligned=? WHERE kettle_no=?",
            (1 if body.aligned else 0, kettle_no),
        )
        db.conn.commit()
    row = fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
    return {"kettle": kettle_dict(row)}


class ValveBody(BaseModel):
    ok: bool


@router.post("/api/kettles/{kettle_no}/valve")
def set_valve(
    kettle_no: int,
    body: ValveBody,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    with WRITE_LOCK:
        db.conn.execute(
            "UPDATE kettle_units SET solvent_valve_ok=? WHERE kettle_no=?",
            (1 if body.ok else 0, kettle_no),
        )
        db.conn.commit()
    return {"kettle": kettle_dict(fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,)))}


@router.post("/api/kettles/{kettle_no}/grind-timer")
def start_grind_timer(
    kettle_no: int,
    lot_id: int,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    kettle = fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
    lot = fetch_one(db.conn, "SELECT * FROM ink_lots WHERE id=?", (lot_id,))
    if not kettle or not lot:
        raise HTTPException(status_code=404, detail="釜或批次不存在")
    try:
        assert_valve_before_grind_timer(kettle)
    except SolventValveTimerError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    with WRITE_LOCK:
        db.conn.execute(
            "UPDATE ink_lots SET grind_timer_started=1, updated_at=? WHERE id=?",
            (_now(), lot_id),
        )
        db.conn.commit()
    return {"lot_id": lot_id, "grind_timer_started": True}


class GrindStartBody(BaseModel):
    next_hue: str = Field(min_length=2, max_length=48)


@router.post("/api/kettles/{kettle_no}/grind-start")
def start_grind(
    kettle_no: int,
    body: GrindStartBody,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    """开磨：清洗未完成（无完成时刻戳）一律灰掉拒绝；成功则留登录人审计。"""
    kettle = fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
    if not kettle:
        raise HTTPException(status_code=404, detail="釜不存在")
    try:
        with _GRIND_LOCK:
            run = assert_hue_switch_unlocked(db.conn, kettle_no)
            switch = fetch_one(
                db.conn,
                "SELECT * FROM hue_switch_records WHERE kettle_no=? AND to_hue=? ORDER BY id DESC LIMIT 1",
                (kettle_no, body.next_hue),
            )
            if not switch:
                # 甲口径：开磨与正式色相切换同一事务，戳齐此刻落正式行。
                now = _now()
                try:
                    cur = db.conn.execute(
                        """
                        INSERT INTO hue_switch_records(kettle_no,from_hue,to_hue,wash_run_id,actor,switched_at)
                        VALUES(?,?,?,?,?,?)
                        """,
                        (
                            kettle_no,
                            kettle["last_wash_hue"],
                            body.next_hue,
                            run.get("id"),
                            user["username"],
                            now,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    _safe_rollback(db.conn)
                    raise HTTPException(status_code=409, detail="并发色相切换冲突，已有一路先行提交") from exc
                switch_id = cur.lastrowid
                db.conn.execute(
                    "UPDATE kettle_units SET last_wash_hue=? WHERE kettle_no=?",
                    (body.next_hue, kettle_no),
                )
                switched_at = now
            else:
                switch_id = switch["id"]
                switched_at = switch["switched_at"]
            started_at = _now()
            db.conn.execute(
                """
                INSERT INTO grind_start_events(kettle_no,next_hue,switch_record_id,actor,started_at)
                VALUES(?,?,?,?,?)
                """,
                (kettle_no, body.next_hue, switch_id, user["username"], started_at),
            )
            db.conn.commit()
    except WashGateError as exc:
        _safe_rollback(db.conn)
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "kettle_no": kettle_no,
        "next_hue": body.next_hue,
        "switch_record_id": switch_id,
        "actor": user["username"],
        "started_at": started_at,
        "switched_at": switched_at,
    }


@router.post("/api/kettles/{kettle_no}/release-channel")
def release_channel(
    kettle_no: int,
    channel: str,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    ch = channel.upper()
    field = "channel_a_open" if ch == "A" else "channel_b_open"
    with WRITE_LOCK:
        db.conn.execute(f"UPDATE kettle_units SET {field}=1 WHERE kettle_no=?", (kettle_no,))
        db.conn.commit()
    return {"kettle": kettle_dict(fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,)))}