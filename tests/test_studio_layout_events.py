import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import discord_layout as dl  # noqa: E402
import studio_events as ev  # noqa: E402

LAYOUT = [
    ("a", "00 현황", [dl.ch("dash", "대시보드", ro=True, topic="t")]),
    ("b", "10 기획", [dl.ch("general", "일반", topic="기획"),
                      dl.ch("forum", "카드게임", dl.FORUM)]),
]
KNOWN = {"general": 111, "forum": 222}  # 지난 적용에서 기억한 키 -> id


def test_plan_moves_known_channels_without_deleting():
    current = [
        {"id": "111", "name": "일반", "type": 0, "parent_id": "900", "topic": None},
        {"id": "222", "name": "카드게임", "type": 15, "parent_id": None},
        {"id": "900", "name": "채팅 채널", "type": 4},
    ]
    ops = [(a["op"], a["key"]) for a in dl.plan(current, LAYOUT, known=KNOWN)]
    assert ("create_category", "a") in ops and ("create_category", "b") in ops
    assert ("create", "dash") in ops
    assert ("move", "general") in ops and ("move", "forum") in ops
    assert ("topic", "general") in ops
    assert all(op in {"create_category", "create", "move", "topic", "rename"} for op, _ in ops)


def test_plan_on_a_fresh_server_creates_everything():
    ops = [(a["op"], a["key"]) for a in dl.plan([], LAYOUT, known={})]
    assert ops == [("create_category", "a"), ("create", "dash"), ("create_category", "b"),
                   ("create", "general"), ("create", "forum")]


def test_real_layout_has_no_hardcoded_ids_and_creates_all_on_fresh_server():
    acts = dl.plan([], known={})
    assert all(a["op"] in ("create_category", "create") for a in acts)
    assert {a["key"] for a in acts if a["op"] == "create"} >= {"general", "casual", "dashboard", "git"}
    assert dl.channel_ids("conducted", known={}) == set()
    assert dl.channel_ids("conducted", known={"general": 5}) == {5}
    assert dl.channel_ids("human_only", known={"casual": 6, "general": 5}) == {6}


def test_plan_is_empty_when_already_applied():
    current = [
        {"id": "1", "name": "00 현황", "type": 4},
        {"id": "2", "name": "10 기획", "type": 4},
        {"id": "50", "name": "대시보드", "type": 0, "parent_id": "1", "topic": "t"},
        {"id": "111", "name": "일반", "type": 0, "parent_id": "2", "topic": "기획", "position": 7},
        {"id": "222", "name": "카드게임", "type": 15, "parent_id": "2"},
    ]
    assert dl.plan(current, LAYOUT, known=KNOWN) == []
    assert dl.plan(current, LAYOUT, known={}) == []  # 기억이 없어도 이름으로 찾는다


def test_plan_renames_known_channel_and_recreates_deleted_one():
    current = [{"id": "2", "name": "10 기획", "type": 4},
               {"id": "111", "name": "옛이름", "type": 0, "parent_id": "2", "topic": "기획"}]
    acts = dl.plan(current, LAYOUT, known=KNOWN)
    assert {"op": "rename", "key": "general", "id": 111, "old": "옛이름", "name": "일반"} in acts
    assert any(a["op"] == "create" and a["key"] == "forum" for a in acts)  # 기억한 222가 없으면 새로


def test_events_roundtrip_and_cursor(tmp_path):
    db = str(tmp_path / "s.db")
    i1 = ev.emit("harness.step", "구현 시작", source="t", db_path=db)
    i2 = ev.emit("anomaly.exception", "KeyError", source="t", severity="error", db_path=db)
    assert [e["id"] for e in ev.fetch_after("pub", db_path=db)] == [i1, i2]
    ev.advance("pub", i1, db_path=db)
    assert [e["id"] for e in ev.fetch_after("pub", db_path=db)] == [i2]
    ev.advance("pub", 0, db_path=db)  # 커서는 뒤로 가지 않는다
    assert [e["id"] for e in ev.fetch_after("pub", db_path=db)] == [i2]


def test_routes():
    assert ev.routes_for("harness.step", "info") == ["harness-log"]
    assert ev.routes_for("anomaly.exception", "error") == ["anomalies", "notify"]
    assert ev.routes_for("approval.g2", "action") == ["approvals", "notify"]
    assert ev.routes_for("harness.step", "debug") == []
    assert ev.routes_for("unknown.x", "info") == []


def test_emit_rejects_bad_input(tmp_path):
    import pytest
    with pytest.raises(ValueError):
        ev.emit("nodot", "x", source="t", db_path=str(tmp_path / "s.db"))
    with pytest.raises(ValueError):
        ev.emit("a.b", "x", source="t", severity="loud", db_path=str(tmp_path / "s.db"))


def test_topic_keeps_project_tag():
    current = [{"id": "2", "name": "10 기획", "type": 4},
               {"id": "111", "name": "일반", "type": 0, "parent_id": "2", "topic": "옛 주제 [프로젝트:카드게임]"},
               {"id": "222", "name": "카드게임", "type": 15, "parent_id": "2"}]
    acts = [a for a in dl.plan(current, LAYOUT, known=KNOWN) if a["op"] == "topic"]
    assert acts == [{"op": "topic", "key": "general", "id": 111, "topic": "기획 [프로젝트:카드게임]"}]
    current[1]["topic"] = "기획 [프로젝트:카드게임]"
    assert not [a for a in dl.plan(current, LAYOUT, known=KNOWN) if a["op"] == "topic"]


def test_error_handler_never_forwards_body_or_long_exception(tmp_path):
    import json
    import logging
    db = str(tmp_path / "s.db")
    lg = logging.getLogger("t-handler")
    lg.addHandler(ev.EventLogHandler(source="기획봇", db_path=db))
    lg.error("[기획봇] codex CLI 실패 (exit=1)\n--- stderr ---\nSYSTEM PROMPT " + "SEC" + "RET")
    body = "short head\nSTDERR PROMPT " + "SEC" + "RET"  # 소스 줄(스택 프레임)에 그대로 안 보이게
    try:
        raise RuntimeError(body)
    except RuntimeError:
        lg.exception("처리 중 예외")
    evs = ev.fetch_after("x", db_path=db)
    blob = json.dumps(evs, ensure_ascii=False)
    assert "SECRET" not in blob
    assert evs[0]["text"] == "[기획봇] codex CLI 실패 (exit=1)"
    assert "RuntimeError: short head" in evs[1]["text"]
    assert all(e["kind"] == "anomaly.error" and e["fingerprint"] for e in evs)


def test_approval_decided_once(tmp_path):
    db = str(tmp_path / "s.db")
    aid = ev.request_approval("G2", "카드게임 설계서 v1", source="t", project="카드게임사이트",
                              content_hash="abc", db_path=db)
    assert ev.get_approval(aid, db_path=db)["status"] == "pending"
    assert ev.decide_approval(aid, "approved", 42, db_path=db) is True
    assert ev.decide_approval(aid, "rejected", 42, db_path=db) is False
    a = ev.get_approval(aid, db_path=db)
    assert a["status"] == "approved" and a["decided_by"] == "42"
    e = ev.fetch_after("x", db_path=db)[-1]
    assert e["kind"] == "approval.g2" and ev.routes_for(e["kind"], e["severity"]) == ["approvals", "notify"]
