"""1단계(기획 봇) 브레인스토밍 체크리스트 스크래치패드.

배경: design_reference.md의 "1단계 완료 조건" 5개 항목은 매 턴 프롬프트에 주입되지만, "지금까지
몇 개나 채워졌는지"는 저장된 상태가 없어서 봇이 매번 대화 전체를 다시 보고 즉흥 판단해야 했다.
LLM은 원래 "조금 더 물어보자" 쪽이 안전한 선택이라 그리로 기우는 경향이 있는데, 판단 근거가
저장이 안 되니 이 편향을 막을 장치가 없었다 - 대화가 안 끝나고, 결국 사용자가 "이 정도면 됐다"고
직접 말해야만 정리되는 문제로 이어졌다.

그래서 기획 봇이 문서 봇에게 handoff 파일을 넘길 때와 같은 방식(파일 쓰기 도구)으로, 체크리스트
상태를 작업 폴더 파일에 매 턴 직접 갱신하게 한다. 봇은 그 파일을 1) 그대로 읽어서 다음 턴
프롬프트에 끼워 넣고(판단 보조 - 처음부터 다시 추론할 필요가 없게), 2) 체크박스 개수를 코드로
직접 세서(판단에 의존하지 않는 사실) DONE_THRESHOLD 이상이면 forum_silence_nudge의 "강제는
아니지만" 문구를 강제 지시로 바꿔치기한다 - doc_style.md 6장 "기계 점검 항목"에서 문서 봇 쪽에
이미 쓰는 "체크박스를 코드가 파싱한다" 패턴과 동일한 설계다.

저장 위치: projects/<이름>/stage1_notes/<시스템명>.md (FORUM_POST로 1단계가 끝나면 지운다)
"""

import studio_config
import os
import re

NOTES_DIR = "stage1_notes"

# design_reference.md의 "1단계 완료 조건" 5개 항목과 글자 그대로 일치해야 한다(코드가 이
# 레이블로 체크박스를 찾는다) - design_reference.md를 고치면 이 목록도 같이 고쳐야 한다.
CHECKLIST_LABELS = [
    "핵심 경험",
    "플레이어의 결정",
    "루프",
    "긴장",
    "기준점",
]

DONE_THRESHOLD = 4  # 이 개수 이상 체크되면 강제 정리 지시로 전환한다(design_reference.md와 동일 기준)


def safe_name(s):
    return re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", s).strip()[:80] or "system"


def notes_path(project_path, system_name):
    return os.path.join(project_path, NOTES_DIR, safe_name(system_name) + ".md")


def _template(system_name):
    lines = [f"# {system_name} — 1단계 진행 상태 ({studio_config.name('planner')} 매 턴 갱신)", ""]
    for label in CHECKLIST_LABELS:
        lines.append(f"- [ ] {label}: ")
    lines += ["", "## 열린 질문", "(아직 없음)", ""]
    return "\n".join(lines)


def ensure_notes_file(project_path, system_name):
    """없으면 빈 템플릿으로 만들고, 경로를 돌려준다."""
    path = notes_path(project_path, system_name)
    if not os.path.isfile(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(_template(system_name))
    return path


def read_notes(project_path, system_name):
    path = notes_path(project_path, system_name)
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def count_done(text):
    """체크된 항목 개수. 열린 질문 등 다른 곳의 체크박스는 세지 않도록, 정확히
    '- [x] <레이블>:' 형태(레이블은 CHECKLIST_LABELS 중 하나)만 찾는다."""
    if not text:
        return 0
    count = 0
    for label in CHECKLIST_LABELS:
        if re.search(r"-\s*\[[xX]\]\s*" + re.escape(label) + r"\s*:", text):
            count += 1
    return count


def clear_notes(project_path, system_name):
    """FORUM_POST로 1단계가 끝났으면 스크래치패드를 지운다 - 안 지우면 이미 올라간
    시스템인데도 '4/5 채워졌으니 정리하라'는 강제 지시가 계속 나간다."""
    path = notes_path(project_path, system_name)
    try:
        os.remove(path)
    except OSError:
        pass
