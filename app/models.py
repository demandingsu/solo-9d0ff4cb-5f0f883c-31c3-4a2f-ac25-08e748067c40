from datetime import datetime, timezone

from sqlalchemy import ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class BeanBatch(Base):
    """豆批（两批）"""

    __tablename__ = "bean_batches"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Taster(Base):
    """评员（六名）"""

    __tablename__ = "tasters"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Arrangement(Base):
    """摆法：单杯（与众不同的那杯）的豆批 x 杯位，共 2 x 3 = 6 种"""

    __tablename__ = "arrangements"
    __table_args__ = (UniqueConstraint("odd_batch_id", "odd_position"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    odd_batch_id: Mapped[int] = mapped_column(ForeignKey("bean_batches.id"))
    odd_position: Mapped[int] = mapped_column()  # 杯位 1..3
    label: Mapped[str] = mapped_column(String(100), unique=True)


class Group(Base):
    """一组三杯。状态：open(已发未交) / submitted(已交杯) / withdrawn(已撤回)"""

    __tablename__ = "groups"

    id: Mapped[int] = mapped_column(primary_key=True)
    arrangement_id: Mapped[int] = mapped_column(ForeignKey("arrangements.id"))
    taster_id: Mapped[int | None] = mapped_column(ForeignKey("tasters.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="open")
    origin: Mapped[str] = mapped_column(String(20), default="initial")  # initial / repour
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    submitted_at: Mapped[datetime | None] = mapped_column(nullable=True)
    withdrawn_at: Mapped[datetime | None] = mapped_column(nullable=True)

    arrangement: Mapped[Arrangement] = relationship()
    taster: Mapped[Taster | None] = relationship()
    cups: Mapped[list["Cup"]] = relationship(back_populates="group", order_by="Cup.position")


class Cup(Base):
    """一杯。planned = 出杯单计划用豆，actual = 按杯码登记的实际用豆"""

    __tablename__ = "cups"

    id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id"))
    code: Mapped[str] = mapped_column(String(20), unique=True)
    position: Mapped[int] = mapped_column()  # 杯位 1..3
    planned_batch_id: Mapped[int] = mapped_column(ForeignKey("bean_batches.id"))
    actual_batch_id: Mapped[int | None] = mapped_column(ForeignKey("bean_batches.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="valid")  # valid / voided
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    voided_at: Mapped[datetime | None] = mapped_column(nullable=True)

    group: Mapped[Group] = relationship(back_populates="cups")
    planned_batch: Mapped[BeanBatch] = relationship(foreign_keys=[planned_batch_id])
    actual_batch: Mapped[BeanBatch | None] = relationship(foreign_keys=[actual_batch_id])


class RepourSheet(Base):
    """补冲单。kind: single(只补错杯) / full(整组撤回重冲)"""

    __tablename__ = "repour_sheets"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id"))  # 受影响的组
    trigger_cup_id: Mapped[int] = mapped_column(ForeignKey("cups.id"))  # 被报错的杯
    new_group_id: Mapped[int | None] = mapped_column(ForeignKey("groups.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    items: Mapped[list["RepourItem"]] = relationship(back_populates="sheet")


class RepourItem(Base):
    """补冲明细：作废旧杯 -> 新杯（新码、豆批、杯位）"""

    __tablename__ = "repour_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    sheet_id: Mapped[int] = mapped_column(ForeignKey("repour_sheets.id"))
    old_cup_id: Mapped[int] = mapped_column(ForeignKey("cups.id"))
    new_cup_id: Mapped[int] = mapped_column(ForeignKey("cups.id"))
    position: Mapped[int] = mapped_column()
    batch_id: Mapped[int] = mapped_column(ForeignKey("bean_batches.id"))

    sheet: Mapped[RepourSheet] = relationship(back_populates="items")
    old_cup: Mapped[Cup] = relationship(foreign_keys=[old_cup_id])
    new_cup: Mapped[Cup] = relationship(foreign_keys=[new_cup_id])
    batch: Mapped[BeanBatch] = relationship()


class ErrorReport(Base):
    """报错记录。cup_id 唯一 -> 同一错杯重报时找回原补冲单"""

    __tablename__ = "error_reports"

    id: Mapped[int] = mapped_column(primary_key=True)
    cup_id: Mapped[int] = mapped_column(ForeignKey("cups.id"), unique=True)
    sheet_id: Mapped[int] = mapped_column(ForeignKey("repour_sheets.id"))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
