import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import conductor as c  # noqa: E402


def test_parse_footer_variants():
    assert c.parse_footer("본문\n[다음: 설계봇 | 화면 흐름은 설계봇가]") == ("본문", "설계봇", "화면 흐름은 설계봇가")
    assert c.parse_footer("본문\n[다음: @문서봇]") == ("본문", "문서봇", None)
    assert c.parse_footer("본문\n[다음: 사용자 | 턴제로 갈까요?]  \n") == ("본문", "사용자", "턴제로 갈까요?")
    assert c.parse_footer("본문\n[끝]") == ("본문", "끝", None)
    assert c.parse_footer("본문만 있음") == ("본문만 있음", None, None)
    # 본문 중간의 대괄호는 건드리지 않는다
    assert c.parse_footer("[다음: 설계봇] 라고 쓰면 됨\n마지막 줄") == ("[다음: 설계봇] 라고 쓰면 됨\n마지막 줄", None, None)


def test_decide_next_rules():
    assert c.decide_next("기획봇", "설계봇", 1, 3) == ("grant", "설계봇")
    assert c.decide_next("기획봇", "기획봇", 1, 3) == ("end", "same_speaker")
    assert c.decide_next("기획봇", "설계봇", 3, 3) == ("end", "budget")
    assert c.decide_next("기획봇", None, 1, 3) == ("end", "handoff")
    assert c.decide_next("기획봇", "사용자", 1, 3) == ("end", "handoff")
    assert c.decide_next("기획봇", "끝", 1, 3) == ("end", "handoff")
    assert c.decide_next("기획봇", "운영봇", 1, 3) == ("end", "invalid_next")
    assert c.decide_next("기획봇", "설계봇", 1, 3, failed=True) == ("end", "failed")


def test_pick_first_speaker():
    assert c.pick_first_speaker("아무 말", []) == "기획봇"
    assert c.pick_first_speaker("설계봇, 이거 봐줘", []) == "설계봇"
    assert c.pick_first_speaker("이거 봐줘", ["문서봇"]) == "문서봇"


def test_full_round_runs_to_budget_and_stops(tmp_path):
    db = str(tmp_path / "s.db")
    rid = c.start_round(10, 100, "기획봇", db_path=db)
    assert c.claim_grant("설계봇", db_path=db) is None
    g = c.claim_grant("기획봇", db_path=db)
    assert g["seq"] == 1 and g["is_last"] == 0 and g["trigger_message_id"] == 100
    assert c.claim_grant("기획봇", db_path=db) is None  # 두 번 못 가져감
    assert c.turn_active(g["id"], db_path=db)
    c.finish_turn(g["id"], True, 201, "설계봇", "설계", db_path=db)
    assert c.step(db_path=db)[0]["type"] == "granted"
    g2 = c.claim_grant("설계봇", db_path=db)
    assert g2["seq"] == 2 and g2["trigger_message_id"] == 201
    c.finish_turn(g2["id"], True, 202, "문서봇", None, db_path=db)
    c.step(db_path=db)
    g3 = c.claim_grant("문서봇", db_path=db)
    assert g3["is_last"] == 1
    c.finish_turn(g3["id"], True, 203, "기획봇", None, db_path=db)  # 예산 소진
    acts = c.step(db_path=db)
    assert acts == [{"type": "ended", "round_id": rid, "reason": "budget", "speaker": "문서봇", "channel_id": 10}]
    assert c.claim_grant("기획봇", db_path=db) is None


def test_human_interrupt_cancels_and_late_reply_is_dropped(tmp_path):
    db = str(tmp_path / "s.db")
    c.start_round(10, 100, "기획봇", db_path=db)
    g = c.claim_grant("기획봇", db_path=db)
    c.start_round(10, 150, "설계봇", db_path=db)            # 사용자이 끼어듦
    assert not c.turn_active(g["id"], db_path=db)         # 기획봇의 늦은 답은 버려진다
    c.finish_turn(g["id"], True, 201, "문서봇", None, db_path=db)
    assert c.step(db_path=db) == []                       # 끊긴 라운드에서 다음 발언권이 나오지 않음
    assert c.claim_grant("문서봇", db_path=db) is None
    assert c.claim_grant("설계봇", db_path=db)["trigger_message_id"] == 150


def test_set_budget_current_and_next(tmp_path):
    db = str(tmp_path / "s.db")
    assert c.set_budget(10, 5, db_path=db) == ("next", 5)
    c.start_round(10, 100, "기획봇", db_path=db)
    g = c.claim_grant("기획봇", db_path=db)
    assert g["budget"] == 5
    assert c.set_budget(10, 99, db_path=db) == ("current", c.MAX_BUDGET)
    c.finish_turn(g["id"], True, 1, None, None, db_path=db)
    c.step(db_path=db)
    c.start_round(10, 200, "기획봇", db_path=db)
    assert c.claim_grant("기획봇", db_path=db)["budget"] == c.DEFAULT_BUDGET  # 일회성


def test_stuck_turn_times_out(tmp_path):
    db = str(tmp_path / "s.db")
    c.start_round(10, 100, "기획봇", db_path=db, now=1000)
    acts = c.step(db_path=db, now=1000 + c.TURN_TIMEOUT + 1)
    assert acts[0]["type"] == "ended" and acts[0]["reason"] == "failed"


class _Tag:
    def __init__(self, name):
        self.name = name


class _Ch:
    def __init__(self, id, parent=None, tags=None, name="x", topic=None):
        self.id, self.parent, self.name, self.topic = id, parent, name, topic
        if tags is not None:
            self.available_tags = [_Tag(t) for t in tags]


def test_is_conducted_covers_project_forum_threads_only():
    project_forum = _Ch(1, tags=c.PROJECT_TAG_NAMES + ["기타"], name="카드게임사이트")
    other_forum = _Ch(2, tags=["공지"])
    text_channel = _Ch(3)
    assert c.is_conducted(_Ch(10), {10})                          # 선언된 #기획
    assert c.is_conducted(_Ch(11, parent=project_forum), set())   # 프로젝트 포럼 스레드
    assert not c.is_conducted(_Ch(12, parent=other_forum), set())  # 일반 포럼 스레드
    assert not c.is_conducted(_Ch(13, parent=text_channel), set())  # 텍스트 채널의 스레드
    assert not c.is_conducted(_Ch(14), {10})


def test_state_paths_for_thread_and_channel(tmp_path, monkeypatch):
    import shared_state as ss
    monkeypatch.setattr(ss, "PROJECTS_DIR", str(tmp_path))
    (tmp_path / "카드게임사이트").mkdir()
    forum = _Ch(1, tags=c.PROJECT_TAG_NAMES, name="카드게임사이트")
    js, md = ss.paths_for_channel(_Ch(77, parent=forum))
    assert js == str(tmp_path / "카드게임사이트" / "state" / "thread-77.json")
    js2, _ = ss.paths_for_channel(_Ch(10, topic="기획 [프로젝트:카드게임사이트]"))
    assert js2 == str(tmp_path / "카드게임사이트" / "state" / "channel-10.json")
