"""projects/<이름>/data/*.json|*.csv 파일에 '목적(purpose)'이 적혀 있는지 검증한다.

배경: 2단계(설계 봇)의 핵심은 "이 데이터가 어떤 재미를 위해 존재하는가"를 역추적하는 것인데,
정작 데이터 파일 자체엔 그 근거가 안 남는다. 형식을 하나 강제해서, 데이터 테이블이 쌓일수록
"이게 왜 있었지"를 코드/CI가 대신 기억하게 한다 - 이번에도 프롬프트 다짐이 아니라 코드로
막는 방식(FORUM_POST/DECISION 마커, worklog와 같은 철학).

JSON: 최상위가 object면 "_purpose" 키(빈 문자열 아님) 필수. 최상위가 array면 그 자체로는
키를 못 다니 {"_purpose": "...", "items": [...]} 형태로 감싸라고 안내한다.
CSV: 첫 줄이 "# purpose: ..." 로 시작해야 한다(내용도 비어있으면 안 됨).

둘 다, 파일 스키마 자체를 못 건드리는 경우(예: 실제로 돌아가는 앱이 그 파일을 원래 형식
그대로 읽는 런타임 저장소 - travel-community/data/posts.json처럼)를 위해 같은 이름 +
".purpose.txt" 사이드카 파일로 대신 적어도 된다. 파일 내용을 안 건드리고 옆에 설명만
둘 수 있게 하기 위함."""

import json
import os

DATA_SUBDIR = "data"
JSON_KEY = "_purpose"
CSV_PREFIX = "# purpose:"


def _has_sidecar_purpose(path):
    sidecar = path + ".purpose.txt"
    if not os.path.isfile(sidecar):
        return False
    try:
        with open(sidecar, encoding="utf-8") as f:
            return bool(f.read().strip())
    except OSError:
        return False


def _check_json(path):
    if _has_sidecar_purpose(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        return f"JSON 파싱 실패: {e}"
    if isinstance(doc, dict):
        purpose = doc.get(JSON_KEY)
        if not isinstance(purpose, str) or not purpose.strip():
            return (f'최상위에 "{JSON_KEY}" 키(이 데이터가 왜 있는지 한 줄)가 없거나 비어 있음 '
                    f"(또는 {os.path.basename(path)}.purpose.txt로 옆에 적어도 됨)")
        return None
    if isinstance(doc, list):
        return (f'배열이 최상위라 "{JSON_KEY}"를 못 넣음 - {{"{JSON_KEY}": "...", "items": [...]}} 형태로 감싸거나, '
                f"스키마를 못 바꾸면 {os.path.basename(path)}.purpose.txt를 옆에 만들어주세요")
    return "최상위가 object/array가 아님(지원 안 함)"


def _check_csv(path):
    if _has_sidecar_purpose(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            first = f.readline()
    except OSError as e:
        return f"파일을 못 읽음: {e}"
    stripped = first.strip()
    if not stripped.lower().startswith(CSV_PREFIX):
        return (f'첫 줄이 "{CSV_PREFIX} ..." 형식이어야 함(이 데이터가 왜 있는지 한 줄) '
                f"(또는 {os.path.basename(path)}.purpose.txt로 옆에 적어도 됨)")
    if len(stripped) <= len(CSV_PREFIX):
        return "purpose 내용이 비어 있음"
    return None


def find_data_files(project_path):
    data_dir = os.path.join(project_path, DATA_SUBDIR)
    if not os.path.isdir(data_dir):
        return []
    out = []
    for root, _, files in os.walk(data_dir):
        for name in files:
            if os.path.splitext(name)[1].lower() in (".json", ".csv"):
                out.append(os.path.join(root, name))
    return out


def validate_project(project_path):
    """반환: [(project_path 기준 상대경로, 문제 설명), ...] - 비어 있으면 전부 통과."""
    problems = []
    for path in find_data_files(project_path):
        ext = os.path.splitext(path)[1].lower()
        reason = _check_json(path) if ext == ".json" else _check_csv(path)
        if reason:
            problems.append((os.path.relpath(path, project_path), reason))
    return problems
