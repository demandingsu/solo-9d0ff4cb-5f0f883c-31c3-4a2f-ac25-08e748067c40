"""领域逻辑：种子数据、补冲操作、序列化。报错与交杯共用 STATE_LOCK 串行化，
保证"按办成的先后处理"——锁内完成即办成，时间戳在完成时写入。"""

import threading

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import (
    Arrangement,
    Base,
    BeanBatch,
    Cup,
    ErrorReport,
    Group,
    RepourItem,
    RepourSheet,
    Taster,
    utcnow,
)

STATE_LOCK = threading.Lock()

SEED_BATCHES = ["豆批A", "豆批B"]
SEED_TASTERS = [f"评员{i}" for i in range(1, 7)]


# ---------- 序列化 ----------

def arrangement_out(arr: Arrangement, batches: dict[int, str]) -> dict:
    return {
        "id": arr.id,
        "label": arr.label,
        "odd_batch_id": arr.odd_batch_id,
        "odd_batch": batches[arr.odd_batch_id],
        "odd_position": arr.odd_position,
    }


def cup_out(cup: Cup, batches: dict[int, str]) -> dict:
    return {
        "code": cup.code,
        "position": cup.position,
        "planned_batch_id": cup.planned_batch_id,
        "planned_batch": batches[cup.planned_batch_id],
        "actual_batch_id": cup.actual_batch_id,
        "actual_batch": batches.get(cup.actual_batch_id) if cup.actual_batch_id else None,
        "status": cup.status,
        "voided_at": cup.voided_at,
    }


def group_out(group: Group, batches: dict[int, str]) -> dict:
    return {
        "id": group.id,
        "status": group.status,
        "origin": group.origin,
        "arrangement": arrangement_out(group.arrangement, batches),
        "taster_id": group.taster_id,
        "taster": group.taster.name if group.taster else None,
        "cups": [cup_out(c, batches) for c in group.cups],
        "created_at": group.created_at,
        "submitted_at": group.submitted_at,
        "withdrawn_at": group.withdrawn_at,
    }


def sheet_out(sheet: RepourSheet, note: str | None = None) -> dict:
    items = sorted(sheet.items, key=lambda i: i.position)
    return {
        "id": sheet.id,
        "kind": sheet.kind,
        "group_id": sheet.group_id,
        "new_group_id": sheet.new_group_id,
        "voided_codes": [i.old_cup.code for i in items],
        "items": [
            {
                "old_code": i.old_cup.code,
                "new_code": i.new_cup.code,
                "position": i.position,
                "batch_id": i.batch_id,
                "batch": i.batch.name,
            }
            for i in items
        ],
        "created_at": sheet.created_at,
        "note": note,
    }


def batch_names(db: Session) -> dict[int, str]:
    return {b.id: b.name for b in db.scalars(select(BeanBatch))}


# ---------- 建杯 ----------

def make_cup(db: Session, group_id: int, position: int, planned_batch_id: int,
             actual_batch_id: int | None = None) -> Cup:
    cup = Cup(
        group_id=group_id,
        code="",
        position=position,
        planned_batch_id=planned_batch_id,
        actual_batch_id=actual_batch_id,
    )
    db.add(cup)
    db.flush()  # 拿到自增 id 后生成杯码
    cup.code = f"C{cup.id:04d}"
    return cup


def planned_batches(arr: Arrangement, batch_ids: list[int]) -> dict[int, int]:
    """摆法 -> 每个杯位的计划豆批。单杯杯位用 odd_batch，其余杯位用另一批。"""
    (other,) = [b for b in batch_ids if b != arr.odd_batch_id]
    return {
        pos: (arr.odd_batch_id if pos == arr.odd_position else other)
        for pos in (1, 2, 3)
    }


def make_group_cups(db: Session, group: Group, arr: Arrangement,
                    batch_ids: list[int], with_actual: bool) -> list[Cup]:
    cups = []
    for pos, batch_id in planned_batches(arr, batch_ids).items():
        cups.append(make_cup(db, group.id, pos, batch_id,
                             actual_batch_id=batch_id if with_actual else None))
    return cups


# ---------- 种子数据：两批豆、六名评员、六种摆法各发一组 ----------

def seed_if_empty(db: Session) -> bool:
    if db.scalar(select(func.count(BeanBatch.id))):
        return False
    batches = [BeanBatch(name=n) for n in SEED_BATCHES]
    db.add_all(batches)
    db.flush()
    batch_ids = [b.id for b in batches]

    tasters = [Taster(name=n) for n in SEED_TASTERS]
    db.add_all(tasters)
    db.flush()

    arrangements = []
    for b in batches:
        for pos in (1, 2, 3):
            arrangements.append(Arrangement(
                odd_batch_id=b.id, odd_position=pos,
                label=f"单杯={b.name}@杯位{pos}",
            ))
    db.add_all(arrangements)
    db.flush()

    # 每种摆法发一组，六名评员一人一组；初始实际用豆按计划登记
    for arr, taster in zip(arrangements, tasters):
        group = Group(arrangement_id=arr.id, taster_id=taster.id, origin="initial")
        db.add(group)
        db.flush()
        make_group_cups(db, group, arr, batch_ids, with_actual=True)

    db.commit()
    return True


def reset_and_seed(db: Session, engine) -> None:
    with STATE_LOCK:
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
        seed_if_empty(db)


# ---------- 补冲 ----------

def single_repour(db: Session, group: Group, cup: Cup) -> RepourSheet:
    """未交杯：只给错杯换码，按原位补冲，其余照旧。"""
    now = utcnow()
    cup.status = "voided"
    cup.voided_at = now
    new_cup = make_cup(db, group.id, cup.position, cup.planned_batch_id)
    sheet = RepourSheet(kind="single", group_id=group.id, trigger_cup_id=cup.id)
    db.add(sheet)
    db.flush()
    db.add(RepourItem(sheet_id=sheet.id, old_cup_id=cup.id, new_cup_id=new_cup.id,
                      position=cup.position, batch_id=cup.planned_batch_id))
    return sheet


def full_withdrawal(db: Session, group: Group, trigger: Cup,
                    batch_ids: list[int]) -> RepourSheet:
    """已交杯：撤回整组，三杯换码重冲；新组按原摆法，暂不指派评员，
    留给没领过杯的评员。"""
    now = utcnow()
    group.status = "withdrawn"
    group.withdrawn_at = now

    new_group = Group(arrangement_id=group.arrangement_id, taster_id=None, origin="repour")
    db.add(new_group)
    db.flush()

    sheet = RepourSheet(kind="full", group_id=group.id, trigger_cup_id=trigger.id,
                        new_group_id=new_group.id)
    db.add(sheet)
    db.flush()

    valid_cups = [c for c in group.cups if c.status == "valid"]
    for old in valid_cups:
        old.status = "voided"
        old.voided_at = now
        new_cup = make_cup(db, new_group.id, old.position, old.planned_batch_id)
        db.add(RepourItem(sheet_id=sheet.id, old_cup_id=old.id, new_cup_id=new_cup.id,
                          position=old.position, batch_id=old.planned_batch_id))
    return sheet
