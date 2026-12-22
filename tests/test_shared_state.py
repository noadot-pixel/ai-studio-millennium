import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import shared_state as ss  # noqa: E402
import studio_publisher as pub  # noqa: E402


def test_markers_apply_and_are_stripped():
    st = ss.empty_state()
    text = ("전투는 턴제로 가요. [확정: 전투는 턴제]\n덱은 몇 장일까요? [질문: 덱 장수]\n"
            "[할일: 카드 목록 초안] [목표: 30분 한 판 덱빌딩]")
    clean, changes = ss.apply_markers(st, text, "기획봇", now=1)
    assert "[" not in clean and "전투는 턴제로 가요." in clean
    assert changes == ["확정 D1", "질문 Q1", "할 일 T1", "목표 변경"]
    assert st["goal"] == "30분 한 판 덱빌딩" and st["decided"][0]["by"] == "기획봇"


def test_resolve_retract_complete_and_ids_never_reused():
    st = ss.empty_state()
    ss.apply_markers(st, "[확정: A] [질문: 덱 장수] [할일: X]", "기획봇")
    _, ch = ss.apply_markers(st, "[해결: q1 | 20장] [철회: D1 | 사용자이 뒤집음] [완료: T1]", "설계봇")
    assert ch == ["해결 Q1→D2", "철회 D1", "완료 T1"]
    assert [d["text"] for d in st["decided"]] == ["덱 장수 → 20장"]
    assert st["questions"] == [] and st["todos"] == []
    assert st["retracted"][0]["reason"] == "사용자이 뒤집음"
    _, ch = ss.apply_markers(st, "[확정: B]", "문서봇")
    assert ch == ["확정 D3"]  # 지워진 D1을 다시 쓰지 않는다


def test_unknown_ids_are_ignored():
    st = ss.empty_state()
    clean, ch = ss.apply_markers(st, "본문 [해결: Q9 | x] [철회: D9 | y] [완료: T9]", "설계봇")
    assert ch == [] and clean == "본문" and st["updated_ts"] is None


def test_update_persists_and_renders(tmp_path):
    js, md = str(tmp_path / "s" / "c.json"), str(tmp_path / "s" / "c.md")
    clean, ch = ss.update(js, md, "좋아요 [확정: 카드 20장]", "기획봇")
    assert clean == "좋아요" and ch == ["확정 D1"]
    assert ss.load(js)["decided"][0]["text"] == "카드 20장"
    assert "- D1 카드 20장" in open(md, encoding="utf-8").read()
    # 표시 없는 답은 파일을 건드리지 않는다
    mtime = os.path.getmtime(md)
    assert ss.update(js, md, "그냥 대화", "설계봇") == ("그냥 대화", [])
    assert os.path.getmtime(md) == mtime
    assert "카드 20장" in ss.prompt_block(ss.load(js)) and not ss.prompt_block(ss.load(js)).startswith("#")


def test_paths_follow_project_tag(tmp_path, monkeypatch):
    monkeypatch.setattr(ss, "PROJECTS_DIR", str(tmp_path))
    monkeypatch.setattr(ss, "RUNTIME_STATE_DIR", str(tmp_path / "rt"))
    (tmp_path / "카드게임사이트").mkdir()
    js, md = ss.paths_for(5, "기획 대화 [프로젝트:카드게임사이트]")
    assert js == str(tmp_path / "카드게임사이트" / "state" / "channel-5.json")
    assert ss.paths_for(5, "주제 없음")[0] == str(tmp_path / "rt" / "channel-5.json")


def test_pin_text_fits_discord():
    md = "# 기획 공유 상태\n\n" + "\n".join(f"- D{i} " + "가" * 50 for i in range(100))
    t = pub.state_pin_text(md, "projects/x/state/channel-1.md")
    assert len(t) <= 2000 and t.startswith("📌") and "channel-1.md" in t
