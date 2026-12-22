import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import design_docs  # noqa: E402


def test_real_reference_files_have_inject_blocks():
    # 실제 저장소 루트 파일 기준 - INJECT 구간이 실수로 깨지지 않았는지 확인
    for name in design_docs.REFERENCE_FILES:
        block = design_docs.get_inject_block(name)
        assert block, f"{name}에 INJECT:START/END 구간이 없거나 비어 있음"
        assert "INJECT" not in block  # 마커 자체가 내용물에 안 섞여야 함


def test_get_inject_block_extracts_only_marked_region(tmp_path):
    p = tmp_path / "sample.md"
    p.write_text("머리말\n<!-- INJECT:START -->\n핵심만\n<!-- INJECT:END -->\n꼬리말", encoding="utf-8")
    orig = design_docs.REPO_ROOT
    design_docs.REPO_ROOT = str(tmp_path)
    try:
        block = design_docs.get_inject_block("sample.md")
    finally:
        design_docs.REPO_ROOT = orig
    assert block == "핵심만"


def test_get_inject_block_missing_file_returns_empty(tmp_path):
    orig = design_docs.REPO_ROOT
    design_docs.REPO_ROOT = str(tmp_path)
    try:
        assert design_docs.get_inject_block("없는파일.md") == ""
    finally:
        design_docs.REPO_ROOT = orig


def test_inject_for_bot_routes_by_role(tmp_path):
    (tmp_path / "design_reference.md").write_text(
        "<!-- INJECT:START -->기획봇용<!-- INJECT:END -->", encoding="utf-8"
    )
    (tmp_path / "doc_style.md").write_text(
        "<!-- INJECT:START -->문서봇용<!-- INJECT:END -->", encoding="utf-8"
    )
    orig = design_docs.REPO_ROOT
    design_docs.REPO_ROOT = str(tmp_path)
    try:
        assert design_docs.inject_for_bot("기획봇") == "기획봇용"
        assert design_docs.inject_for_bot("문서봇") == "문서봇용"
        assert design_docs.inject_for_bot("설계봇") == ""   # 설계봇는 자동 주입 없음(파일로 직접 읽음)
        assert design_docs.inject_for_bot("운영봇") == ""
    finally:
        design_docs.REPO_ROOT = orig


def test_sync_copies_when_missing(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "design_reference.md").write_text("원본 내용", encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()

    orig = design_docs.REPO_ROOT
    design_docs.REPO_ROOT = str(repo)
    try:
        design_docs.sync_reference_files(str(project))
    finally:
        design_docs.REPO_ROOT = orig

    copied = project / "design_reference.md"
    assert copied.is_file()
    assert copied.read_text(encoding="utf-8") == "원본 내용"


def test_sync_updates_when_source_is_newer(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    old = project / "design_reference.md"
    old.write_text("옛날 내용", encoding="utf-8")

    src = repo / "design_reference.md"
    src.write_text("새 내용", encoding="utf-8")
    future = time.time() + 10
    os.utime(src, (future, future))  # 분명히 더 최신으로 만들어서 mtime 비교가 제대로 작동하는지 확인

    orig = design_docs.REPO_ROOT
    design_docs.REPO_ROOT = str(repo)
    try:
        design_docs.sync_reference_files(str(project))
    finally:
        design_docs.REPO_ROOT = orig

    assert old.read_text(encoding="utf-8") == "새 내용"


def test_sync_skips_when_destination_already_current(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    src = repo / "design_reference.md"
    src.write_text("원본", encoding="utf-8")

    orig = design_docs.REPO_ROOT
    design_docs.REPO_ROOT = str(repo)
    try:
        design_docs.sync_reference_files(str(project))  # 1차 복사
        dst = project / "design_reference.md"
        dst.write_text("사용자가 손으로 바꾼 척", encoding="utf-8")  # mtime은 그대로 최신
        os.utime(dst, (time.time() + 100, time.time() + 100))  # dst를 src보다 훨씬 미래로
        design_docs.sync_reference_files(str(project))  # 2차 - 건너뛰어야 함
    finally:
        design_docs.REPO_ROOT = orig

    assert dst.read_text(encoding="utf-8") == "사용자가 손으로 바꾼 척"


def test_sync_skips_missing_source_without_error(tmp_path):
    repo = tmp_path / "repo"  # design_reference.md/doc_style.md 둘 다 없음
    repo.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    orig = design_docs.REPO_ROOT
    design_docs.REPO_ROOT = str(repo)
    try:
        design_docs.sync_reference_files(str(project))  # 예외 없이 그냥 넘어가야 함
    finally:
        design_docs.REPO_ROOT = orig
    assert list(project.iterdir()) == []
