import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import studio_events as ev  # noqa: E402
import studio_publisher as pub  # noqa: E402


def mk(**kw):
    e = {"id": 1, "ts": time.time(), "source": "오케스트레이터", "kind": "harness.step", "severity": "info",
         "project": None, "ref": None, "text": "구현 시작", "data": None, "fingerprint": None}
    e.update(kw)
    return e


def test_format_line_is_one_line_and_long_text_goes_to_attachment():
    long = "검사 실패\n" + "x" * 3000
    e = mk(text=long, project="카드게임사이트", ref="T-012", severity="warn",
           data=json.dumps({"output": "pytest output"}))
    line = pub.format_line(e)
    assert "\n" not in line and "카드게임사이트" in line and "`T-012`" in line and line.endswith("검사 실패")
    att = pub.attachment_text(e)
    assert "x" * 100 in att and "pytest output" in att
    assert pub.attachment_text(mk()) is None


def test_anomaly_text_counts():
    e = mk(kind="anomaly.error", severity="error", text="KeyError")
    assert "회" not in pub.anomaly_text(e, 1, e["ts"])
    assert "× **3회**" in pub.anomaly_text(e, 3, e["ts"] - 600)


def test_dashboard_counts_latest_card_state(tmp_path):
    db = str(tmp_path / "s.db")
    for ref, st in [("T-1", "running"), ("T-1", "done"), ("T-2", "blocked"), ("T-3", "queued")]:
        ev.emit("card.state", f"{ref} {st}", source="o", project="카드게임사이트", ref=ref,
                data={"state": st}, db_path=db)
    ev.request_approval("G3", "M1 검수", source="o", db_path=db)
    conn = ev.connect(db)
    text = pub.render_dashboard({"기획봇": "active", "설계봇": "failed"}, conn)
    conn.close()
    assert "🟢 기획봇" in text and "🔴 설계봇" in text
    assert "카드게임사이트: 완료 1/3" in text and "막힘 1" in text and "대기 1" in text
    assert "**승인 대기** 1건" in text


def test_service_watch_emits_only_on_change(tmp_path, monkeypatch):
    db = str(tmp_path / "s.db")
    p = pub.Publisher(client=None, guild_id=1, db_path=db)
    p._watch_services({"설계봇": "active", "기획봇": "active"})
    assert ev.fetch_after("x", db_path=db) == []           # 처음, 정상 -> 기록 없음
    p._watch_services({"설계봇": "failed", "기획봇": "active"})
    p._watch_services({"설계봇": "failed", "기획봇": "active"})  # 그대로 -> 추가 없음
    p._watch_services({"설계봇": "active", "기획봇": "active"})
    evs = ev.fetch_after("x", db_path=db)
    assert [e["severity"] for e in evs] == ["error", "notice"]
    assert "중단" in evs[0]["text"] and "복구" in evs[1]["text"]


def test_repeated_anomaly_notifies_only_first_and_milestones(tmp_path):
    import asyncio
    db = str(tmp_path / "s.db")
    p = pub.Publisher(client=None, guild_id=1, db_path=db)
    sent = []

    class Msg:
        jump_url = "u"

    async def fake_send(key, content, attach=None, view=None):
        sent.append(key)
        return Msg()

    counts = {"n": 0}

    async def fake_anomaly(e):
        counts["n"] += 1
        p._repeat_count = counts["n"]
        return Msg()

    p._send = fake_send
    p._publish_anomaly = fake_anomaly
    for _ in range(12):
        asyncio.run(p.publish(mk(kind="anomaly.error", severity="error", text="같은 오류", fingerprint="f")))
    assert sent.count("notify") == 2  # 1번째와 10번째만
