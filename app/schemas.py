from datetime import datetime

from pydantic import BaseModel, Field


class BeanBatchIn(BaseModel):
    name: str


class BeanBatchOut(BaseModel):
    id: int
    name: str


class TasterIn(BaseModel):
    name: str


class TasterOut(BaseModel):
    id: int
    name: str


class ArrangementOut(BaseModel):
    id: int
    label: str
    odd_batch_id: int
    odd_batch: str
    odd_position: int


class PourIn(BaseModel):
    """按杯码登记实际用豆"""

    batch_id: int


class SubmitIn(BaseModel):
    """凭当前三个杯码交杯"""

    cup_codes: list[str] = Field(min_length=3, max_length=3)


class ClaimIn(BaseModel):
    taster_id: int


class CupOut(BaseModel):
    code: str
    position: int
    planned_batch_id: int
    planned_batch: str
    actual_batch_id: int | None
    actual_batch: str | None
    status: str
    voided_at: datetime | None


class GroupOut(BaseModel):
    id: int
    status: str
    origin: str
    arrangement: ArrangementOut
    taster_id: int | None
    taster: str | None
    cups: list[CupOut]
    created_at: datetime
    submitted_at: datetime | None
    withdrawn_at: datetime | None


class GroupSummary(BaseModel):
    id: int
    status: str
    origin: str
    arrangement: str
    taster: str | None
    current_codes: list[str]


class RepourItemOut(BaseModel):
    old_code: str
    new_code: str
    position: int
    batch_id: int
    batch: str


class RepourSheetOut(BaseModel):
    id: int
    kind: str
    group_id: int
    new_group_id: int | None
    voided_codes: list[str]
    items: list[RepourItemOut]
    created_at: datetime
    note: str | None = None
