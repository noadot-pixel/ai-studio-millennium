import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import stage1_notes  # noqa: E402


def test_ensure_notes_file_creates_template(tmp_path):
    p = str(tmp_path)
    path = stage1_notes.ensure_notes_file(p, "전투 시스템")
    assert os.path.isfile(path)
    text = stage1_notes.read_notes(p, "전투 시스템")
    for label in stage1_notes.CHECKLIST_LABELS:
        assert f"- [ ] {label}:" in text
    assert stage1_notes.count_done(text) == 0


def test_ensure_notes_file_does_not_overwrite_existing(tmp_path):
    p = str(tmp_path)
    path = stage1_notes.ensure_notes_file(p, "전투 시스템")
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n(갱신됨)\n")
    stage1_notes.ensure_notes_file(p, "전투 시스템")
    assert "(갱신됨)" in stage1_notes.read_notes(p, "전투 시스템")


def test_count_done_counts_checked_labels_only():
    text = (
        "# 전투 시스템\n"
        "- [x] 핵심 경험: 적을 역으로 포위했을 때\n"
        "- [x] 플레이어의 결정: 정면 돌파 vs 우회\n"
        "- [ ] 루프: \n"
        "- [x] 긴장: 체력을 걸고 공격\n"
        "- [ ] 기준점: \n"
        "\n## 열린 질문\n"
        "- [ ] 이것도 체크박스지만 레이블이 달라서 세면 안 된다\n"
    )
    assert stage1_notes.count_done(text) == 3


def test_count_done_handles_missing_or_empty():
    assert stage1_notes.count_done(None) == 0
    assert stage1_notes.count_done("") == 0


def test_count_done_all_five():
    text = "\n".join(f"- [x] {label}: 됨" for label in stage1_notes.CHECKLIST_LABELS)
    assert stage1_notes.count_done(text) == 5


def test_clear_notes_removes_file(tmp_path):
    p = str(tmp_path)
    path = stage1_notes.ensure_notes_file(p, "전투 시스템")
    assert os.path.isfile(path)
    stage1_notes.clear_notes(p, "전투 시스템")
    assert not os.path.isfile(path)


def test_clear_notes_missing_file_is_noop(tmp_path):
    p = str(tmp_path)
    stage1_notes.clear_notes(p, "존재하지 않는 시스템")  # 에러 없이 조용히 넘어가야 한다


def test_notes_path_sanitizes_system_name(tmp_path):
    p = str(tmp_path)
    path = stage1_notes.notes_path(p, "위험한/이름:*?")
    assert "/" not in os.path.basename(path).replace(".md", "")
