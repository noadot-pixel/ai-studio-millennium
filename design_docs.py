"""프로젝트 공유 설계/문서 작성 참고 자료 (design_reference.md, doc_style.md).

배경: 게임 디자인 이론(design_reference.md)과 문서 작성 규칙(doc_style.md)은 프로젝트마다
다른 내용이 아니라 모든 프로젝트가 같이 쓰는 범용 자료라서, 저장소 루트에 원본 하나만 두고
(고치면 한 곳만 고치면 됨), 각 프로젝트 폴더엔 복사본을 둔다 - 에이전트 하네스가 cwd(프로젝트
폴더) 밖을 못 읽으므로(resolve_cwd와 같은 이유), 봇이 자기 파일 도구로 전체 내용을 읽으려면
cwd 안에 실물이 있어야 한다.

각 파일 맨 위의 <!-- INJECT:START -->...<!-- INJECT:END --> 구간은 매 턴 프롬프트에 자동으로
끼워 넣는 짧은 핵심 요약이고, 그 아래 본문은 필요할 때 봇이 직접 파일로 읽는 전체 참고자료다 -
매번 전부 주입하면 토큰이 아깝고, 안 주입하고 판단에만 맡기면(예전 기획 봇의 "포럼에 올릴 때"
판단처럼) 실제로는 거의 안 읽히는 위험이 있어서 절충한 설계. 봇 역할별로 주입하는 파일도 다르다 -
기획 봇(1단계)는 design_reference.md, 문서 봇(서식)는 doc_style.md. 설계 봇은 2단계 역추적과 문서 봇
문서 구조 확인에 둘 다 관여하므로 어느 한쪽에 고정하지 않고 필요할 때 파일로 직접 읽는다.
"""

import os
import re

import studio_config

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
REFERENCE_FILES = ["design_reference.md", "doc_style.md"]
# 역할별로 매 턴 프롬프트에 넣을 핵심 요약(파일의 INJECT 구간)
INJECT_FOR_ROLE = {
    "planner": "design_reference.md",
    "docs": "doc_style.md",
}

INJECT_RE = re.compile(r"<!--\s*INJECT:START\s*-->(.*?)<!--\s*INJECT:END\s*-->", re.DOTALL)


def sync_reference_files(project_path):
    """원본(저장소 루트)이 프로젝트 폴더의 복사본보다 최신이면 이름 자리표시자({planner} 등)를 채워서
    복사한다. 스튜디오 설정(이름)이 복사본보다 최신이어도 다시 만든다. 매 턴 호출해도 안전하도록
    (불필요한 디스크 쓰기 방지) mtime 비교로 건너뛸지 판단한다."""
    cfg = studio_config.config_path()
    cfg_mtime = os.path.getmtime(cfg) if os.path.isfile(cfg) else 0
    for name in REFERENCE_FILES:
        src = os.path.join(REPO_ROOT, name)
        if not os.path.isfile(src):
            continue
        dst = os.path.join(project_path, name)
        try:
            if os.path.isfile(dst) and os.path.getmtime(dst) >= max(os.path.getmtime(src), cfg_mtime):
                continue
            with open(src, encoding="utf-8") as f:
                text = studio_config.fill(f.read())
            with open(dst, "w", encoding="utf-8") as f:
                f.write(text)
        except OSError as e:
            print(f"[design_docs] {name} 복사 실패: {e}", flush=True)


def get_inject_block(filename):
    """저장소 루트 원본에서 INJECT 구간 텍스트만 뽑아온다. 없거나 못 읽으면 빈 문자열."""
    path = os.path.join(REPO_ROOT, filename)
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return ""
    m = INJECT_RE.search(text)
    return studio_config.fill(m.group(1).strip()) if m else ""


def inject_for_bot(bot_name):
    """이 봇이 매 턴 자동으로 받을 핵심 요약 블록. 해당 없으면 빈 문자열."""
    filename = INJECT_FOR_ROLE.get(studio_config.role_of_name(bot_name))
    if not filename:
        return ""
    return get_inject_block(filename)
