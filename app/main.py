from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .database import begin_write, get_db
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
from .schemas import (
    ArrangementOut,
    BeanBatchIn,
    BeanBatchOut,
    ClaimIn,
    GroupOut,
    GroupSummary,
    PourIn,
    RepourSheetOut,
    SubmitIn,
    TasterIn,
    TasterOut,
)
from .services import (
    batch_names,
    cup_out,
    full_withdrawal,
    group_out,
    reset_and_seed,
    seed_if_empty,
    sheet_out,
    single_repour,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db = next(get_db())
    try:
        # 建表+种子整体放在写事务内：多个服务进程同时启动时，后到者等写锁，
        # 拿到锁后表与种子都已存在，checkfirst/空检查使其安全跳过。
        # DDL 必须走当前会话的连接，另开引擎连接会自己等自己的写锁。
        begin_write(db)
        Base.metadata.create_all(db.connection(), checkfirst=True)
        try:
            seed_if_empty(db)
        except IntegrityError:
            db.rollback()
    finally:
        db.close()
    yield


app = FastAPI(
    title="三杯盲品出杯单",
    description="两批豆 x 三种杯位 = 六种摆法，每种发一组；按杯码登记实际用豆、交杯、报错补冲。",
    version="1.0.0",
    lifespan=lifespan,
)


def norm(code: str) -> str:
    return code.strip().upper()


def get_cup_or_404(db: Session, code: str) -> Cup:
    cup = db.scalar(select(Cup).where(Cup.code == norm(code)))
    if cup is None:
        raise HTTPException(404, f"杯码 {norm(code)} 不存在")
    return cup


@app.get("/", include_in_schema=False)
def index():
    return RedirectResponse("/docs")


@app.post("/admin/reset", summary="清空并重新种子（演示用）")
def admin_reset(db: Session = Depends(get_db)):
    reset_and_seed(db)
    return {"ok": True}


# ---------- 录入 ----------

@app.post("/bean-batches", response_model=BeanBatchOut, status_code=201, summary="录入豆批")
def create_batch(payload: BeanBatchIn, db: Session = Depends(get_db)):
    if db.scalar(select(BeanBatch).where(BeanBatch.name == payload.name)):
        raise HTTPException(409, f"豆批 {payload.name} 已存在")
    b = BeanBatch(name=payload.name)
    db.add(b)
    db.commit()
    return b


@app.get("/bean-batches", response_model=list[BeanBatchOut])
def list_batches(db: Session = Depends(get_db)):
    return db.scalars(select(BeanBatch)).all()


@app.post("/tasters", response_model=TasterOut, status_code=201, summary="录入评员")
def create_taster(payload: TasterIn, db: Session = Depends(get_db)):
    if db.scalar(select(Taster).where(Taster.name == payload.name)):
        raise HTTPException(409, f"评员 {payload.name} 已存在")
    t = Taster(name=payload.name)
    db.add(t)
    db.commit()
    return t


@app.get("/tasters", response_model=list[TasterOut])
def list_tasters(db: Session = Depends(get_db)):
    return db.scalars(select(Taster)).all()


@app.get("/arrangements", response_model=list[ArrangementOut], summary="六种摆法")
def list_arrangements(db: Session = Depends(get_db)):
    batches = batch_names(db)
    arrs = db.scalars(select(Arrangement).order_by(Arrangement.id)).all()
    return [
        {
            "id": a.id,
            "label": a.label,
            "odd_batch_id": a.odd_batch_id,
            "odd_batch": batches[a.odd_batch_id],
            "odd_position": a.odd_position,
        }
        for a in arrs
    ]


# ---------- 出杯单 ----------

@app.get("/groups", response_model=list[GroupSummary], summary="各组当前状态")
def list_groups(db: Session = Depends(get_db)):
    groups = db.scalars(select(Group).order_by(Group.id)).all()
    return [
        {
            "id": g.id,
            "status": g.status,
            "origin": g.origin,
            "arrangement": g.arrangement.label,
            "taster": g.taster.name if g.taster else None,
            "current_codes": [c.code for c in g.cups if c.status == "valid"],
        }
        for g in groups
    ]


@app.get("/groups/{group_id}", response_model=GroupOut, summary="出杯单明细")
def get_group(group_id: int, db: Session = Depends(get_db)):
    group = db.get(Group, group_id)
    if group is None:
        raise HTTPException(404, f"组 {group_id} 不存在")
    return group_out(group, batch_names(db))


@app.post("/cups/{code}/pour", summary="按杯码登记实际用豆")
def register_pour(code: str, payload: PourIn, db: Session = Depends(get_db)):
    # 写事务串行：拿到锁后按库里最新状态判断，作废旧码不可能再被登记
    begin_write(db)
    cup = get_cup_or_404(db, code)
    if cup.status == "voided":
        db.rollback()
        raise HTTPException(409, f"杯码 {cup.code} 已作废，不能登记")
    batch = db.get(BeanBatch, payload.batch_id)
    if batch is None:
        db.rollback()
        raise HTTPException(404, f"豆批 {payload.batch_id} 不存在")
    cup.actual_batch_id = batch.id
    db.commit()
    return cup_out(cup, batch_names(db))


# ---------- 交杯 ----------

@app.post("/submissions", response_model=GroupOut, summary="凭当前三个杯码交杯")
def submit(payload: SubmitIn, db: Session = Depends(get_db)):
    # 写事务跨进程串行：锁内按最新状态办成，报错先办成则这里必见 voided/组撤回
    begin_write(db)
    codes = [norm(c) for c in payload.cup_codes]
    if len(set(codes)) != 3:
        db.rollback()
        raise HTTPException(409, "三个杯码必须互不相同")

    cups = {c.code: c for c in db.scalars(select(Cup).where(Cup.code.in_(codes)))}
    missing = [c for c in codes if c not in cups]
    if missing:
        db.rollback()
        raise HTTPException(404, f"杯码不存在: {missing}")
    voided = [c.code for c in cups.values() if c.status == "voided"]
    if voided:
        db.rollback()
        raise HTTPException(409, f"杯码已作废/撤下，不能再交杯: {voided}")

    group_ids = {c.group_id for c in cups.values()}
    if len(group_ids) != 1:
        db.rollback()
        raise HTTPException(409, "三个杯码不属于同一组")
    group = db.get(Group, group_ids.pop())
    if group.status == "withdrawn":
        db.rollback()
        raise HTTPException(409, f"组 {group.id} 已撤回，撤下的杯码不能再交杯")
    if group.status == "submitted":
        db.rollback()
        raise HTTPException(409, f"组 {group.id} 已交杯，请勿重复提交")

    current = {c.code for c in group.cups if c.status == "valid"}
    if set(codes) != current:
        db.rollback()
        raise HTTPException(
            409,
            f"与出杯单不符：组 {group.id} 当前有效杯码为 {sorted(current)}",
        )
    unpoured = sorted(c.code for c in cups.values() if c.actual_batch_id is None)
    if unpoured:
        db.rollback()
        raise HTTPException(409, f"以下杯码尚未登记实际用豆: {unpoured}")

    group.status = "submitted"
    group.submitted_at = utcnow()
    db.commit()
    return group_out(group, batch_names(db))


# ---------- 报错补冲 ----------

@app.post("/cups/{code}/report", response_model=RepourSheetOut, summary="按杯码报错配错")
def report_error(code: str, db: Session = Depends(get_db)):
    # 写事务跨进程串行：同杯并发报错时，后到者在锁内必能查到先办成的补冲单
    begin_write(db)
    cup = get_cup_or_404(db, code)

    # 同一错杯重报 -> 返回原补冲单
    rep = db.scalar(select(ErrorReport).where(ErrorReport.cup_id == cup.id))
    if rep is not None:
        sheet = db.get(RepourSheet, rep.sheet_id)
        db.rollback()
        return sheet_out(sheet, note="该杯已报过错，返回原补冲单")

    # 杯已作废（整组撤回时被连带作废）-> 指向同一张补冲单
    if cup.status == "voided":
        item = db.scalar(select(RepourItem).where(RepourItem.old_cup_id == cup.id))
        if item is not None:
            sheet = db.get(RepourSheet, item.sheet_id)
            db.rollback()
            return sheet_out(sheet, note="该杯已作废，返回对应补冲单")
        db.rollback()
        raise HTTPException(409, f"杯码 {cup.code} 已作废且无补冲记录")

    if cup.actual_batch_id is None:
        db.rollback()
        raise HTTPException(409, f"杯码 {cup.code} 尚未登记实际用豆，无法判定配错")
    if cup.actual_batch_id == cup.planned_batch_id:
        db.rollback()
        raise HTTPException(409, f"杯码 {cup.code} 实际用豆与出杯单一致，不属于配错")

    group = db.get(Group, cup.group_id)
    batch_ids = list(batch_names(db).keys())
    if group.status == "submitted":
        sheet = full_withdrawal(db, group, cup, batch_ids)
        note = "该组已交杯：撤回整组，三杯换码重冲；原摆法新组留给没领过杯的评员"
    elif group.status == "open":
        sheet = single_repour(db, group, cup)
        note = "该组未交杯：只给错杯换码并按原位补冲，其余照旧"
    else:
        db.rollback()
        raise HTTPException(409, f"组 {group.id} 已撤回，不能报错")

    db.add(ErrorReport(cup_id=cup.id, sheet_id=sheet.id))
    try:
        db.commit()
    except IntegrityError:
        # 唯一约束兜底：极端情况下两个事务同时为同一杯建单，败者回滚并返回原单，
        # 绝不留下第二张补冲单
        db.rollback()
        rep = db.scalar(select(ErrorReport).where(ErrorReport.cup_id == cup.id))
        sheet = db.get(RepourSheet, rep.sheet_id)
        return sheet_out(sheet, note="该杯已报过错，返回原补冲单")
    return sheet_out(sheet, note=note)


@app.get("/repour-sheets", response_model=list[RepourSheetOut], summary="补冲单列表")
def list_sheets(db: Session = Depends(get_db)):
    sheets = db.scalars(select(RepourSheet).order_by(RepourSheet.id)).all()
    return [sheet_out(s) for s in sheets]


@app.get("/repour-sheets/{sheet_id}", response_model=RepourSheetOut, summary="补冲单明细")
def get_sheet(sheet_id: int, db: Session = Depends(get_db)):
    sheet = db.get(RepourSheet, sheet_id)
    if sheet is None:
        raise HTTPException(404, f"补冲单 {sheet_id} 不存在")
    return sheet_out(sheet)


# ---------- 领取补冲新组 ----------

@app.post("/groups/{group_id}/claim", response_model=GroupOut,
          summary="没领过杯的评员领取补冲新组")
def claim_group(group_id: int, payload: ClaimIn, db: Session = Depends(get_db)):
    begin_write(db)
    group = db.get(Group, group_id)
    if group is None:
        db.rollback()
        raise HTTPException(404, f"组 {group_id} 不存在")
    if group.taster_id is not None:
        db.rollback()
        raise HTTPException(409, f"组 {group.id} 已指派给评员 {group.taster.name}")
    if group.status != "open":
        db.rollback()
        raise HTTPException(409, f"组 {group.id} 状态为 {group.status}，不能领取")
    taster = db.get(Taster, payload.taster_id)
    if taster is None:
        db.rollback()
        raise HTTPException(404, f"评员 {payload.taster_id} 不存在")
    received = db.scalar(
        select(func.count(Cup.id)).join(Group).where(Group.taster_id == taster.id)
    )
    if received:
        db.rollback()
        raise HTTPException(409, f"评员 {taster.name} 已领过杯，原摆法留给没领过杯的评员")
    group.taster_id = taster.id
    db.commit()
    return group_out(group, batch_names(db))
