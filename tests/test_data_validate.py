import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import data_validate  # noqa: E402


def _write(tmp_path, rel, content):
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_no_data_dir_is_fine(tmp_path):
    assert data_validate.validate_project(str(tmp_path)) == []


def test_json_object_with_purpose_passes(tmp_path):
    _write(tmp_path, "data/items.json", json.dumps({"_purpose": "던전 보상 테이블", "rows": []}))
    assert data_validate.validate_project(str(tmp_path)) == []


def test_json_object_missing_purpose_fails(tmp_path):
    _write(tmp_path, "data/items.json", json.dumps({"rows": []}))
    problems = data_validate.validate_project(str(tmp_path))
    assert len(problems) == 1
    rel, reason = problems[0]
    assert rel == os.path.join("data", "items.json")
    assert "_purpose" in reason


def test_json_empty_purpose_fails(tmp_path):
    _write(tmp_path, "data/items.json", json.dumps({"_purpose": "   "}))
    assert data_validate.validate_project(str(tmp_path))


def test_json_array_top_level_fails_with_guidance(tmp_path):
    _write(tmp_path, "data/items.json", json.dumps([1, 2, 3]))
    _, reason = data_validate.validate_project(str(tmp_path))[0]
    assert "_purpose" in reason and "items" in reason


def test_json_parse_error_reported(tmp_path):
    _write(tmp_path, "data/broken.json", "{not valid json")
    _, reason = data_validate.validate_project(str(tmp_path))[0]
    assert "파싱 실패" in reason


def test_csv_with_purpose_header_passes(tmp_path):
    _write(tmp_path, "data/drops.csv", "# purpose: 몬스터별 드랍률\nname,rate\nslime,0.1\n")
    assert data_validate.validate_project(str(tmp_path)) == []


def test_csv_missing_purpose_header_fails(tmp_path):
    _write(tmp_path, "data/drops.csv", "name,rate\nslime,0.1\n")
    _, reason = data_validate.validate_project(str(tmp_path))[0]
    assert "purpose" in reason


def test_csv_empty_purpose_fails(tmp_path):
    _write(tmp_path, "data/drops.csv", "# purpose:\nname,rate\n")
    assert data_validate.validate_project(str(tmp_path))


def test_non_data_files_and_subdirs_ignored(tmp_path):
    _write(tmp_path, "notes.json", json.dumps({}))  # data/ 밖 - 검사 대상 아님
    _write(tmp_path, "data/sub/deep.json", json.dumps({"_purpose": "중첩 폴더도 검사"}))
    assert data_validate.validate_project(str(tmp_path)) == []


def test_multiple_problems_all_reported(tmp_path):
    _write(tmp_path, "data/a.json", json.dumps({}))
    _write(tmp_path, "data/b.csv", "x,y\n1,2\n")
    problems = data_validate.validate_project(str(tmp_path))
    assert len(problems) == 2


def test_json_sidecar_purpose_passes_without_touching_schema(tmp_path):
    _write(tmp_path, "data/posts.json", json.dumps([{"id": 1}]))  # 배열 그대로 - 앱이 이 스키마를 그대로 읽음
    _write(tmp_path, "data/posts.json.purpose.txt", "여행 커뮤니티 게시글 저장소")
    assert data_validate.validate_project(str(tmp_path)) == []


def test_csv_sidecar_purpose_passes(tmp_path):
    _write(tmp_path, "data/drops.csv", "name,rate\nslime,0.1\n")
    _write(tmp_path, "data/drops.csv.purpose.txt", "몬스터 드랍률")
    assert data_validate.validate_project(str(tmp_path)) == []


def test_empty_sidecar_does_not_count(tmp_path):
    _write(tmp_path, "data/items.json", json.dumps({}))
    _write(tmp_path, "data/items.json.purpose.txt", "   ")
    assert data_validate.validate_project(str(tmp_path))
