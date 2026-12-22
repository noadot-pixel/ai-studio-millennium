import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import worklog  # noqa: E402


def test_turn_ids_and_fold(tmp_path):
    p = str(tmp_path)
    a = worklog.start_turn(p, "기획봇", "일반", "전투 시스템 만들어줘")
    b = worklog.start_turn(p, "설계봇", "일반", "골조 짜줘")
    assert (a, b) == (1, 2)
    worklog.end_turn(p, a, "done", reply="정리했어요", files=["+a.md"])
    turns = worklog.load_turns(p)
    assert turns[0]["status"] == "done" and turns[1]["status"] == "running"
    assert worklog.is_item(turns[0])
    assert not worklog.is_item(turns[1])


def test_chat_only_turn_is_not_item(tmp_path):
    p = str(tmp_path)
    t = worklog.start_turn(p, "기획봇", "일반", "안녕")
    worklog.end_turn(p, t, "done", reply="네")
    assert not worklog.is_item(worklog.load_turns(p)[0])


def test_sweep_marks_only_own_running_turns_aborted(tmp_path):
    p = str(tmp_path)
    mine = worklog.start_turn(p, "기획봇", "일반", "a")
    other = worklog.start_turn(p, "설계봇", "일반", "b")
    assert worklog.sweep_stale(p, "기획봇") == 1
    by_id = {t["id"]: t for t in worklog.load_turns(p)}
    assert by_id[mine]["status"] == "aborted"
    assert by_id[other]["status"] == "running"


def test_open_items_and_close(tmp_path):
    p = str(tmp_path)
    t = worklog.start_turn(p, "기획봇", "일반", "전부 만들어줘")
    worklog.end_turn(p, t, "aborted", note="시간 초과")
    running, aborted = worklog.open_items(p)
    assert [x["id"] for x in aborted] == [t]
    ctx = worklog.build_context(p)
    assert "중단됨" in ctx and "ITEM_DONE" in ctx and "첫 단위만" in ctx
    worklog.close_item(p, t, "설계봇")
    assert worklog.open_items(p)[1] == []


def test_old_aborted_and_dead_running_drop_out_of_prompt(tmp_path):
    p = str(tmp_path)
    t = worklog.start_turn(p, "기획봇", "일반", "x")
    worklog.end_turn(p, t, "aborted")
    r = worklog.start_turn(p, "설계봇", "일반", "y")
    later = time.time() + worklog.ABORTED_MAX_AGE + 10
    running, aborted = worklog.open_items(p, now=later)
    assert running == [] and aborted == []


def test_running_turn_of_other_bot_is_shown(tmp_path):
    p = str(tmp_path)
    worklog.start_turn(p, "설계봇", "일반", "골조 작업 중")
    ctx = worklog.build_context(p)
    running, _ = worklog.open_items(p)
    assert len(running) == 1
    assert "진행 중" in ctx


def test_snapshot_diff_ignores_runtime_dirs(tmp_path):
    p = str(tmp_path)
    (tmp_path / "a.md").write_text("1")
    (tmp_path / "forum").mkdir()
    (tmp_path / "forum" / "x.md").write_text("1")
    before = worklog.snapshot(p)
    (tmp_path / "a.md").write_text("22")
    (tmp_path / "b.md").write_text("1")
    (tmp_path / "forum" / "x.md").write_text("changed")
    worklog.start_turn(p, "설계봇", "일반", "z")  # .worklog 생성도 변경으로 잡히면 안 됨
    (tmp_path / "STATUS.md").write_text("s")
    diff = worklog.diff_snapshots(before, worklog.snapshot(p))
    assert diff == ["~a.md", "+b.md"]


def test_owner_default_and_override(tmp_path):
    p = str(tmp_path)
    assert worklog.get_owner(p, dev_unlocked=False) == "기획봇"
    assert worklog.get_owner(p, dev_unlocked=True) == "설계봇"
    worklog.set_owner(p, "문서봇")
    assert worklog.get_owner(p, dev_unlocked=True) == "문서봇"
    worklog.set_owner(p, "자동")
    assert worklog.get_owner(p, dev_unlocked=True) == "설계봇"


def test_read_paths_do_not_create_dirs(tmp_path):
    p = str(tmp_path)
    worklog.load_turns(p)
    worklog.get_owner(p, False)
    worklog.pending_turns(p)
    worklog.open_items(p)
    assert not (tmp_path / ".worklog").exists()


def test_summary_due_rules(tmp_path):
    p = str(tmp_path)
    assert not worklog.summary_due(p)
    t = worklog.start_turn(p, "기획봇", "일반", "q")
    worklog.end_turn(p, t, "done", reply="a")
    assert not worklog.summary_due(p)  # 방금 끝남 - 아직 대화 중일 수 있다
    assert worklog.summary_due(p, now=time.time() + worklog.IDLE_SECONDS + 5)
    worklog.mark_summarized(p, t)
    assert not worklog.summary_due(p, now=time.time() + 10 * 3600)


def test_summary_due_when_many_pending(tmp_path):
    p = str(tmp_path)
    for i in range(worklog.FORCE_BATCH):
        t = worklog.start_turn(p, "기획봇", "일반", f"q{i}")
        worklog.end_turn(p, t, "done", reply="a")
    assert worklog.summary_due(p)


def test_skip_turns_never_summarized(tmp_path):
    p = str(tmp_path)
    t = worklog.start_turn(p, "기획봇", "일반", "잡담")
    worklog.end_turn(p, t, "skip")
    assert worklog.pending_turns(p) == []


GOOD = "## 현재 단계\n기획\n## 확정된 것\n- a\n## 진행 중\n- b\n## 다음 할 일\n- c\n## 열린 질문\n- d\n"


def test_extract_status_doc_validation():
    assert worklog.extract_status_doc(GOOD).startswith("## 현재 단계")
    assert worklog.extract_status_doc("```markdown\n# 제목\n" + GOOD + "```") is not None
    assert worklog.extract_status_doc("(응답 생성에 실패했습니다. exit=1)") is None
    assert worklog.extract_status_doc("STATUS.md를 수정했습니다.") is None
    assert worklog.extract_status_doc("## 현재 단계\n일부만") is None


def test_write_status_keeps_backup(tmp_path):
    p = str(tmp_path)
    worklog.write_status(p, GOOD, "프로젝트", "기획봇")
    worklog.write_status(p, GOOD.replace("기획", "개발"), "프로젝트", "설계봇")
    assert "개발" in worklog.read_status(p)
    assert "기획" in (tmp_path / ".worklog" / "STATUS.prev.md").read_text()
    assert "STATUS.md" in worklog.build_summary_prompt("프로젝트", p, [])
    assert "프로젝트 상태 - STATUS.md 요약" in worklog.build_context(p)


def test_summary_prompt_carries_chat_content(tmp_path):
    p = str(tmp_path)
    t = worklog.start_turn(p, "기획봇", "일반", "골드 획득량은 던전 층수에 비례로 하자")
    worklog.end_turn(p, t, "done", reply="좋아요, 층수 비례로 확정")
    prompt = worklog.build_summary_prompt("d", p, worklog.pending_turns(p))
    assert "층수에 비례" in prompt and "층수 비례로 확정" in prompt


def test_item_done_regex():
    assert worklog.ITEM_DONE_RE.findall("끝. [ITEM_DONE 3] 그리고 [ITEM_DONE #5]") == ["3", "5"]


def test_due_nudges_timing_and_cooldown(tmp_path):
    p = str(tmp_path)
    t = worklog.start_turn(p, "기획봇", "일반", "전투 만들어줘")
    worklog.end_turn(p, t, "aborted", note="시간 초과")
    now = time.time()
    assert worklog.due_nudges(p, now=now) == []  # 방금 끝남 - 아직 여쭤볼 때 아님
    later = now + worklog.NUDGE_AFTER_SECONDS + 10
    due = worklog.due_nudges(p, now=later)
    assert [x["id"] for x in due] == [t]
    worklog.mark_nudged(p, t)
    assert worklog.due_nudges(p, now=later + 10) == []  # 방금 물어봤으니 쿨다운 중
    cooled = later + worklog.NUDGE_COOLDOWN_SECONDS + 10
    assert [x["id"] for x in worklog.due_nudges(p, now=cooled)] == [t]
    worklog.close_item(p, t, "설계봇")
    assert worklog.due_nudges(p, now=cooled + 100) == []  # 닫혔으면 더는 안 물어봄


def test_decisions_counted_as_item_and_shown_in_line(tmp_path):
    p = str(tmp_path)
    t = worklog.start_turn(p, "설계봇", "일반", "골드 획득량 어떻게 할까?")
    worklog.end_turn(p, t, "done", reply="층수 비례로 하자", decisions=["골드 획득량은 층수 비례"])
    turn = worklog.load_turns(p)[0]
    assert worklog.is_item(turn)
    assert "결정 1건" in worklog.turn_line(turn)


def test_build_summary_prompt_includes_decisions_text(tmp_path):
    p = str(tmp_path)
    prompt = worklog.build_summary_prompt("d", p, [], decisions_text="## 09/25 00:00\n결정: 층수 비례")
    assert "DECISIONS.md" in prompt and "층수 비례" in prompt
    assert "절대 지우거나 고치지 않는" in prompt


def test_forum_silence_nudge_fires_after_threshold(tmp_path):
    p = str(tmp_path)
    for i in range(worklog.NO_FORUM_NUDGE_AFTER):
        t = worklog.start_turn(p, "기획봇", "일반", f"잡담 {i}")
        worklog.end_turn(p, t, "done", reply="그냥 대화")
    assert worklog.forum_silence_nudge(p) == worklog.NO_FORUM_NUDGE_AFTER


def test_forum_silence_nudge_resets_on_forum_post(tmp_path):
    p = str(tmp_path)
    for i in range(worklog.NO_FORUM_NUDGE_AFTER):
        t = worklog.start_turn(p, "기획봇", "일반", f"잡담 {i}")
        worklog.end_turn(p, t, "done", reply="그냥 대화")
    t = worklog.start_turn(p, "기획봇", "일반", "정리해서 올림")
    worklog.end_turn(p, t, "done", reply="올렸어요", forum=["시스템명"])
    assert worklog.forum_silence_nudge(p) is None  # 바로 직전에 올렸으니 스트릭 0


def test_forum_silence_nudge_resets_on_decision_too(tmp_path):
    p = str(tmp_path)
    for i in range(worklog.NO_FORUM_NUDGE_AFTER):
        t = worklog.start_turn(p, "기획봇", "일반", f"잡담 {i}")
        worklog.end_turn(p, t, "done", reply="그냥 대화")
    t = worklog.start_turn(p, "기획봇", "일반", "결정남")
    worklog.end_turn(p, t, "done", reply="결정했어요", decisions=["요약"])
    assert worklog.forum_silence_nudge(p) is None


def test_forum_silence_nudge_cooldown_after_marking(tmp_path):
    p = str(tmp_path)
    for i in range(worklog.NO_FORUM_NUDGE_AFTER):
        t = worklog.start_turn(p, "기획봇", "일반", f"잡담 {i}")
        worklog.end_turn(p, t, "done", reply="그냥 대화")
    streak = worklog.forum_silence_nudge(p)
    worklog.mark_forum_silence_nudged(p, streak)
    assert worklog.forum_silence_nudge(p) is None  # 방금 알렸으니 쿨다운
    for i in range(worklog.NO_FORUM_NUDGE_COOLDOWN - 1):
        t = worklog.start_turn(p, "기획봇", "일반", f"추가 {i}")
        worklog.end_turn(p, t, "done", reply="계속 대화")
    assert worklog.forum_silence_nudge(p) is None  # 쿨다운 턴 수를 아직 못 채움
    t = worklog.start_turn(p, "기획봇", "일반", "마지막 한 턴 더")
    worklog.end_turn(p, t, "done", reply="계속 대화")
    assert worklog.forum_silence_nudge(p) == streak + worklog.NO_FORUM_NUDGE_COOLDOWN


def test_forum_silence_nudge_ignores_aborted_and_skip_turns(tmp_path):
    p = str(tmp_path)
    for i in range(worklog.NO_FORUM_NUDGE_AFTER):
        t = worklog.start_turn(p, "기획봇", "일반", f"잡담 {i}")
        worklog.end_turn(p, t, "done", reply="그냥 대화")
    t = worklog.start_turn(p, "기획봇", "일반", "끊김")
    worklog.end_turn(p, t, "aborted")
    t2 = worklog.start_turn(p, "기획봇", "일반", "자동응답 아님")
    worklog.end_turn(p, t2, "skip")
    assert worklog.forum_silence_nudge(p) == worklog.NO_FORUM_NUDGE_AFTER  # 안 끊기고 그대로


def test_forum_silence_nudge_below_threshold_is_none(tmp_path):
    p = str(tmp_path)
    t = worklog.start_turn(p, "기획봇", "일반", "한 번뿐")
    worklog.end_turn(p, t, "done", reply="그냥 대화")
    assert worklog.forum_silence_nudge(p) is None
