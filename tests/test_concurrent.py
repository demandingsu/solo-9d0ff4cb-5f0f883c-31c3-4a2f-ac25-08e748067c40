"""并发与事务保障测试。

旧实现用 threading.Lock 串行化，跨进程完全失效。新实现依靠 SQLite 写事务
（BEGIN IMMEDIATE），因此同进程多线程也要能正确串行：
- 同杯并发报错必须只开出一张补冲单，两个请求拿到同一个 id；
- 报错与用豆登记并发：报错先办成则旧码作废，登记必须 409，不能写进旧码；
- 报错与交杯并发：两种先后次序都不能出现中间态；
- 补冲写入失败时整体回滚，原杯码与组状态照旧。
"""
import os
import tempfile
import threading

import pytest
from fastapi.testclient import TestClient

_TEST_DIR = tempfile.mkdtemp(prefix="cupping-conc-")
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DIR}/test.db"

from app.main import app  # noqa: E402
from app import services  # noqa: E402


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def fresh_db(client):
    r = client.post("/admin/reset")
    assert r.status_code == 200
    yield


def _first_group(client):
    g = [g for g in client.get("/groups").json()
         if g["status"] == "open" and g["taster"]][0]
    return g


def _mispour(client, gid, position=1):
    sheet = client.get(f"/groups/{gid}").json()
    cup = next(c for c in sheet["cups"] if c["position"] == position and c["status"] == "valid")
    other = next(b["id"] for b in client.get("/bean-batches").json()
                 if b["id"] != cup["planned_batch_id"])
    r = client.post(f"/cups/{cup['code']}/pour", json={"batch_id": other})
    assert r.status_code == 200
    return cup


def _run_concurrently(fn, n):
    results, errors = [None] * n, []

    def worker(i):
        try:
            results[i] = fn()
        except Exception as e:  # pragma: no cover - 测试失败时给出线索
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    return results


def test_concurrent_report_same_cup_one_sheet(client):
    g = _first_group(client)
    cup = _mispour(client, g["id"])

    results = _run_concurrently(
        lambda: client.post(f"/cups/{cup['code']}/report"), 5
    )
    assert all(r.status_code == 200 for r in results)
    sheet_ids = {r.json()["id"] for r in results}
    assert sheet_ids == {results[0].json()["id"]}, "并发重报必须返回同一张补冲单"

    sheets = client.get("/repour-sheets").json()
    assert len(sheets) == 1
    detail = client.get(f"/groups/{g['id']}").json()
    old = next(c for c in detail["cups"] if c["code"] == cup["code"])
    assert old["status"] == "voided"


def test_concurrent_report_and_pour_old_code_rejected(client):
    """报错先作废杯码后，并发到达的用豆登记不能写进旧码。"""
    g = _first_group(client)
    cup = _mispour(client, g["id"])
    planned = cup["planned_batch_id"]
    outcomes = {}

    def report():
        outcomes["report"] = client.post(f"/cups/{cup['code']}/report").status_code

    def pour():
        outcomes["pour"] = client.post(
            f"/cups/{cup['code']}/pour", json={"batch_id": planned}
        ).status_code

    threads = [threading.Thread(target=report), threading.Thread(target=pour)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    detail = client.get(f"/groups/{g['id']}").json()
    old = next(c for c in detail["cups"] if c["code"] == cup["code"])
    if outcomes["report"] == 200:
        # 报错先办成：旧码作废，并发的登记必须被 409 拒掉，不能写进旧码
        assert outcomes["pour"] == 409
        assert old["status"] == "voided"
        assert old["actual_batch_id"] != planned
    else:
        # 登记先办成：错杯被改回计划豆批，报错以"不属于配错"拒绝，杯码仍有效
        assert outcomes["pour"] == 200
        assert outcomes["report"] == 409
        assert old["status"] == "valid"
        assert old["actual_batch_id"] == planned


def test_concurrent_report_and_submit_no_inconsistent_state(client):
    g = _first_group(client)
    cup = _mispour(client, g["id"])
    codes = g["current_codes"]
    outcomes = {}

    def submit():
        outcomes["submit"] = client.post(
            "/submissions", json={"cup_codes": codes}
        ).status_code

    def report():
        outcomes["report"] = client.post(f"/cups/{cup['code']}/report").status_code

    threads = [threading.Thread(target=submit), threading.Thread(target=report)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert outcomes["report"] == 200
    assert outcomes["submit"] in (200, 409)
    detail = client.get(f"/groups/{g['id']}").json()
    if outcomes["submit"] == 200:
        # 交杯先办成 -> 报错按已交杯处理，整组撤回
        assert detail["status"] == "withdrawn"
        sheet = client.get("/repour-sheets").json()[0]
        assert sheet["kind"] == "full"
    else:
        # 报错先办成 -> 旧码作废，交杯被拒，组仍 open
        assert detail["status"] == "open"
        sheet = client.get("/repour-sheets").json()[0]
        assert sheet["kind"] == "single"


def test_repour_write_failure_rolls_back_everything(client, monkeypatch):
    """补冲写入中途失败：原杯码保持 valid、组状态照旧、不留补冲单。"""
    g = _first_group(client)
    cup = _mispour(client, g["id"])

    real_make_cup = services.make_cup

    def failing_make_cup(db, group_id, position, planned_batch_id, actual_batch_id=None):
        # 旧杯已在 single_repour 内被标记作废，建杯前模拟写入失败
        raise RuntimeError("simulated repour write failure")

    monkeypatch.setattr(services, "make_cup", failing_make_cup)
    with pytest.raises(RuntimeError, match="simulated repour write failure"):
        client.post(f"/cups/{cup['code']}/report")
    monkeypatch.setattr(services, "make_cup", real_make_cup)

    # 一切照旧：杯码仍 valid、组仍 open、没有补冲单
    detail = client.get(f"/groups/{g['id']}").json()
    old = next(c for c in detail["cups"] if c["code"] == cup["code"])
    assert old["status"] == "valid"
    assert old["voided_at"] is None
    assert detail["status"] == "open"
    assert client.get("/repour-sheets").json() == []

    # 回滚后同一杯仍可正常报错，补冲单正常开出
    r = client.post(f"/cups/{cup['code']}/report")
    assert r.status_code == 200
    assert len(client.get("/repour-sheets").json()) == 1


def test_full_withdrawal_failure_rolls_back(client, monkeypatch):
    g = _first_group(client)
    cup = _mispour(client, g["id"])
    assert client.post("/submissions", json={"cup_codes": g["current_codes"]}).status_code == 200

    def failing_make_cup(db, group_id, position, planned_batch_id, actual_batch_id=None):
        raise RuntimeError("simulated full withdrawal failure")

    monkeypatch.setattr(services, "make_cup", failing_make_cup)
    with pytest.raises(RuntimeError, match="simulated full withdrawal failure"):
        client.post(f"/cups/{cup['code']}/report")

    detail = client.get(f"/groups/{g['id']}").json()
    assert detail["status"] == "submitted", "撤回失败时组状态必须照旧"
    assert all(c["status"] == "valid" for c in detail["cups"])
    assert client.get("/repour-sheets").json() == []
    # 杯码照旧就能再交杯（重复交杯被业务规则拦截即可，而非作废 409）
    again = client.post("/submissions", json={"cup_codes": g["current_codes"]})
    assert again.status_code == 409
    assert "已交杯" in again.json()["detail"]
