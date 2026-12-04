import os
import tempfile

os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mkdtemp(prefix='cupping-test-')}/test.db"

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def fresh_db(client):
    r = client.post("/admin/reset")
    assert r.status_code == 200
    yield


def groups(client):
    return client.get("/groups").json()


def group(client, gid):
    return client.get(f"/groups/{gid}").json()


def open_groups(client):
    return [g for g in groups(client) if g["status"] == "open" and g["taster"]]


def other_batch_id(client, batch_id):
    batches = client.get("/bean-batches").json()
    (other,) = [b for b in batches if b["id"] != batch_id]
    return other["id"]


def mispour_cup(client, gid, position=1):
    """把指定组某杯位的实际用豆登记成另一批，返回该杯"""
    sheet = group(client, gid)
    cup = next(c for c in sheet["cups"] if c["position"] == position and c["status"] == "valid")
    wrong = other_batch_id(client, cup["planned_batch_id"])
    r = client.post(f"/cups/{cup['code']}/pour", json={"batch_id": wrong})
    assert r.status_code == 200
    return cup


def pour_correct(client, gid):
    """给组内所有未登记实际用豆的有效杯按计划登记"""
    sheet = group(client, gid)
    for c in sheet["cups"]:
        if c["status"] == "valid" and c["actual_batch_id"] is None:
            r = client.post(f"/cups/{c['code']}/pour", json={"batch_id": c["planned_batch_id"]})
            assert r.status_code == 200
    return group(client, gid)


# ---------- 种子 ----------

def test_seed(client):
    batches = client.get("/bean-batches").json()
    assert len(batches) == 2
    tasters = client.get("/tasters").json()
    assert len(tasters) == 6
    arrangements = client.get("/arrangements").json()
    assert len(arrangements) == 6
    # 六种摆法 = 2 豆批 x 3 杯位
    combos = {(a["odd_batch_id"], a["odd_position"]) for a in arrangements}
    assert len(combos) == 6
    gs = groups(client)
    assert len(gs) == 6
    assert all(g["status"] == "open" for g in gs)
    # 每种摆法各发一组
    assert {g["arrangement"] for g in gs} == {a["label"] for a in arrangements}
    for g in gs:
        sheet = group(client, g["id"])
        assert len(sheet["cups"]) == 3
        # 每组只有一杯用不同的豆批
        planned = [c["planned_batch_id"] for c in sheet["cups"]]
        odd = [p for p in planned if planned.count(p) == 1]
        assert len(odd) == 1
        odd_cup = next(c for c in sheet["cups"] if c["planned_batch_id"] == odd[0])
        assert odd_cup["position"] == sheet["arrangement"]["odd_position"]
        assert odd_cup["planned_batch_id"] == sheet["arrangement"]["odd_batch_id"]


# ---------- 交杯前：只补错杯 ----------

def test_single_repour_before_submission(client):
    g = open_groups(client)[0]
    cup = mispour_cup(client, g["id"], position=1)

    r = client.post(f"/cups/{cup['code']}/report")
    assert r.status_code == 200
    sheet = r.json()
    assert sheet["kind"] == "single"
    assert sheet["group_id"] == g["id"]
    assert sheet["new_group_id"] is None
    assert sheet["voided_codes"] == [cup["code"]]
    (item,) = sheet["items"]
    assert item["old_code"] == cup["code"]
    assert item["position"] == 1
    assert item["batch_id"] == cup["planned_batch_id"]
    assert item["new_code"] != cup["code"]

    # 旧码作废，新码按原位补上，其余照旧
    after = group(client, g["id"])
    by_code = {c["code"]: c for c in after["cups"]}
    assert by_code[cup["code"]]["status"] == "voided"
    new_cup = by_code[item["new_code"]]
    assert new_cup["status"] == "valid"
    assert new_cup["position"] == 1
    assert new_cup["planned_batch_id"] == cup["planned_batch_id"]
    assert new_cup["actual_batch_id"] is None  # 补冲后需重新登记实际用豆
    others = [c for c in after["cups"] if c["position"] != 1]
    assert all(c["status"] == "valid" for c in others)
    assert g["id"] in [x["id"] for x in open_groups(client)]


def test_rereport_same_cup_returns_original_sheet(client):
    g = open_groups(client)[0]
    cup = mispour_cup(client, g["id"], position=2)
    first = client.post(f"/cups/{cup['code']}/report").json()
    second = client.post(f"/cups/{cup['code']}/report")
    assert second.status_code == 200
    assert second.json()["id"] == first["id"]
    assert second.json()["items"] == first["items"]
    assert len(client.get("/repour-sheets").json()) == 1


def test_submit_after_single_repour(client):
    g = open_groups(client)[0]
    cup = mispour_cup(client, g["id"], position=1)
    sheet = client.post(f"/cups/{cup['code']}/report").json()
    new_code = sheet["items"][0]["new_code"]

    # 撤下的旧码不能再交杯
    old_codes = g["current_codes"]
    r = client.post("/submissions", json={"cup_codes": old_codes})
    assert r.status_code == 409
    assert "作废" in r.json()["detail"]

    # 新杯未登记实际用豆也不能交杯
    current = group(client, g["id"])
    new_codes = [c["code"] for c in current["cups"] if c["status"] == "valid"]
    r = client.post("/submissions", json={"cup_codes": new_codes})
    assert r.status_code == 409
    assert "尚未登记实际用豆" in r.json()["detail"]

    # 补冲杯登记后，凭当前三个杯码交杯成功
    client.post(f"/cups/{new_code}/pour", json={"batch_id": cup["planned_batch_id"]})
    r = client.post("/submissions", json={"cup_codes": new_codes})
    assert r.status_code == 200
    assert r.json()["status"] == "submitted"
    assert r.json()["submitted_at"]

    # 重复交杯被拒
    r = client.post("/submissions", json={"cup_codes": new_codes})
    assert r.status_code == 409


# ---------- 交杯后：撤回整组 ----------

def test_full_withdrawal_after_submission(client):
    g = open_groups(client)[0]
    cup = mispour_cup(client, g["id"], position=3)

    # 先交杯（配错未被发现），再报错
    r = client.post("/submissions", json={"cup_codes": g["current_codes"]})
    assert r.status_code == 200

    r = client.post(f"/cups/{cup['code']}/report")
    assert r.status_code == 200
    sheet = r.json()
    assert sheet["kind"] == "full"
    assert sheet["group_id"] == g["id"]
    assert sheet["new_group_id"] is not None
    # 补冲单列出三个作废旧码，每杯标出新码、豆批、杯位
    assert sorted(sheet["voided_codes"]) == sorted(g["current_codes"])
    assert len(sheet["items"]) == 3
    old_sheet = group(client, g["id"])
    planned_by_pos = {c["position"]: c["planned_batch_id"] for c in old_sheet["cups"]}
    for item in sheet["items"]:
        assert item["old_code"] in g["current_codes"]
        assert item["new_code"] not in g["current_codes"]
        assert item["batch_id"] == planned_by_pos[item["position"]]

    # 原组撤回，三杯全部作废
    old = group(client, g["id"])
    assert old["status"] == "withdrawn"
    assert old["withdrawn_at"]
    assert all(c["status"] == "voided" for c in old["cups"])

    # 撤下的杯码不能再交杯
    r = client.post("/submissions", json={"cup_codes": g["current_codes"]})
    assert r.status_code == 409

    # 新组沿用原摆法，未指派评员，留给没领过杯的评员
    new = group(client, sheet["new_group_id"])
    assert new["status"] == "open"
    assert new["origin"] == "repour"
    assert new["taster"] is None
    assert new["arrangement"]["id"] == old["arrangement"]["id"]
    assert len(new["cups"]) == 3
    assert all(c["status"] == "valid" for c in new["cups"])

    # 同一错杯重报 -> 原补冲单
    again = client.post(f"/cups/{cup['code']}/report")
    assert again.status_code == 200
    assert again.json()["id"] == sheet["id"]
    # 被连带作废的杯再报，也指向同一张补冲单
    other_code = next(c for c in g["current_codes"] if c != cup["code"])
    again2 = client.post(f"/cups/{other_code}/report")
    assert again2.status_code == 200
    assert again2.json()["id"] == sheet["id"]
    assert len(client.get("/repour-sheets").json()) == 1


def test_claim_rules(client):
    g = open_groups(client)[0]
    cup = mispour_cup(client, g["id"], position=1)
    client.post("/submissions", json={"cup_codes": g["current_codes"]})
    sheet = client.post(f"/cups/{cup['code']}/report").json()
    new_gid = sheet["new_group_id"]

    # 领过杯的评员不能领取
    old_taster_id = group(client, g["id"])["taster_id"]
    r = client.post(f"/groups/{new_gid}/claim", json={"taster_id": old_taster_id})
    assert r.status_code == 409
    assert "没领过杯" in r.json()["detail"]

    # 新评员（没领过杯）可以领取
    t = client.post("/tasters", json={"name": "评员7"}).json()
    r = client.post(f"/groups/{new_gid}/claim", json={"taster_id": t["id"]})
    assert r.status_code == 200
    assert r.json()["taster"] == "评员7"

    # 已指派的组不能重复领取
    t2 = client.post("/tasters", json={"name": "评员8"}).json()
    r = client.post(f"/groups/{new_gid}/claim", json={"taster_id": t2["id"]})
    assert r.status_code == 409


# ---------- 校验与顺序 ----------

def test_submit_validation(client):
    g = open_groups(client)[0]
    codes = g["current_codes"]
    # 杯码不足/重复
    assert client.post("/submissions", json={"cup_codes": codes[:2]}).status_code == 422
    assert client.post("/submissions", json={"cup_codes": [codes[0]] * 3}).status_code == 409
    # 不存在的杯码
    r = client.post("/submissions", json={"cup_codes": [codes[0], codes[1], "C9999"]})
    assert r.status_code == 404
    # 混入别组杯码
    g2 = open_groups(client)[1]
    r = client.post("/submissions", json={"cup_codes": codes[:2] + g2["current_codes"][:1]})
    assert r.status_code == 409
    assert "同一组" in r.json()["detail"]
    # 正常交杯
    assert client.post("/submissions", json={"cup_codes": codes}).status_code == 200


def test_report_rejects_non_mispour(client):
    g = open_groups(client)[0]
    sheet = group(client, g["id"])
    good = sheet["cups"][0]
    # 实际=计划，不算配错
    r = client.post(f"/cups/{good['code']}/report")
    assert r.status_code == 409
    assert "不属于配错" in r.json()["detail"]


def test_report_rejects_unpoured_cup(client):
    g = open_groups(client)[0]
    cup = mispour_cup(client, g["id"], position=1)
    sheet = client.post(f"/cups/{cup['code']}/report").json()
    new_code = sheet["items"][0]["new_code"]
    # 补冲新杯还没登记实际用豆，不能报错
    r = client.post(f"/cups/{new_code}/report")
    assert r.status_code == 409
    assert "尚未登记实际用豆" in r.json()["detail"]


def test_ordering_report_then_submit(client):
    """报错先办成：旧码作废，交杯必须用新码"""
    g = open_groups(client)[0]
    cup = mispour_cup(client, g["id"], position=2)
    client.post(f"/cups/{cup['code']}/report")
    r = client.post("/submissions", json={"cup_codes": g["current_codes"]})
    assert r.status_code == 409
    current = pour_correct(client, g["id"])
    new_codes = [c["code"] for c in current["cups"] if c["status"] == "valid"]
    assert client.post("/submissions", json={"cup_codes": new_codes}).status_code == 200


def test_ordering_submit_then_report(client):
    """交杯先办成：之后报错按已交杯处理，整组撤回"""
    g = open_groups(client)[0]
    cup = mispour_cup(client, g["id"], position=1)
    assert client.post("/submissions", json={"cup_codes": g["current_codes"]}).status_code == 200
    sheet = client.post(f"/cups/{cup['code']}/report").json()
    assert sheet["kind"] == "full"
    assert group(client, g["id"])["status"] == "withdrawn"


def test_voided_cup_cannot_register_pour(client):
    g = open_groups(client)[0]
    cup = mispour_cup(client, g["id"], position=1)
    client.post(f"/cups/{cup['code']}/report")
    r = client.post(f"/cups/{cup['code']}/pour", json={"batch_id": cup["planned_batch_id"]})
    assert r.status_code == 409
