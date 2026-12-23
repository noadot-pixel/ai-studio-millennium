import asyncio
import datetime
import logging
import os
import re
import shutil
import tempfile
import time
from logging.handlers import RotatingFileHandler

import discord
from dotenv import load_dotenv

import data_validate
import design_docs
import conductor
import discord_layout
import shared_state
import stage1_notes
import quota_status
import studio_config
import studio_events
import worklog

load_dotenv()

# 역할(planner/architect/docs)이 하는 일을 정하고, 이름·말투는 studio.json의 설정을 따른다.
ROLE = studio_config.current_role()
BOT_NAME = studio_config.name(ROLE) if ROLE else os.getenv("BOT_NAME", "봇")
HUMAN = studio_config.human()  # AI가 사람 사용자를 부르는 호칭
OPS_NAME = studio_config.name("ops")
TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = int(os.getenv("GUILD_ID"))
LLM_PROVIDER = os.getenv("LLM_PROVIDER") or (studio_config.engine(ROLE) if ROLE else "claude")

# 파일 기반 에러 로그 - journald(systemd --user)가 리텐션 한도 때문에 과거 기록을 통째로
# 잃는 걸 직접 겪은 뒤 추가함(2026-11-02, 인증 오류 추적 중 journald가 당일 아침 07시
# 이전 기록을 전혀 갖고 있지 않다는 걸 발견). logs/ 폴더(공용, 위치 자체는 공유) 아래
# 봇 이름별 파일(개인, 서로 안 섞임)에 남겨서 journald가 비어 있어도 원인을 재구성할 수 있게 한다.
_LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
os.makedirs(_LOG_DIR, exist_ok=True)
logger = logging.getLogger(BOT_NAME)
logger.setLevel(logging.INFO)
_file_handler = RotatingFileHandler(
    os.path.join(_LOG_DIR, f"{BOT_NAME}.log"), maxBytes=5_000_000, backupCount=5, encoding="utf-8"
)
_file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
logger.addHandler(_file_handler)
# ERROR 이상 로그는 서버 이벤트 기록에도 남겨서 운영 봇이 #이상-징후에 보여 준다(같은 오류는 횟수만 갱신).
logger.addHandler(studio_events.EventLogHandler(source=BOT_NAME))
REPLY_DELAY = float(os.getenv("REPLY_DELAY", "0"))

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

client = discord.Client(intents=intents)
tree = discord.app_commands.CommandTree(client)

# "/종료"가 남기는 표식 메시지 - 대화 기록/봇 체인 길이를 셀 때 이 메시지를 만나면
# 그 이전 기록은 안 본 것으로 치고 새로 시작한다(별도 저장소 없이 채널 기록만으로 리셋).
RESET_MARKER = "🔄 대화 흐름을 초기화했습니다"

# 서버 점검 결과(/서버점검)가 모이는 채널 - discord_layout.py 적용 결과 표에서 찾는다.
TERMINAL_CHANNEL_ID = discord_layout.channel_id("service-status")

# 다른 봇(캐릭터)의 표시 이름 -> 디스코드 사용자 ID. on_ready에서 채워짐.
# LLM은 상대의 진짜 ID를 모르니 "@기획 봇" 같은 일반 텍스트만 쓸 수 있는데, 이걸 실제
# 멘션(<@ID>)으로 바꿔치기해야 디스코드에서 진짜 핑/링크로 동작한다.
BOT_MENTION_MAP = {}

# 기본 지시문 = roles/<역할>.md(하는 일) + 선택 페르소나(이름·말투). studio_config.system_text 참고.
if ROLE in studio_config.AI_ROLES:
    PERSONA_TEXT = studio_config.system_text(ROLE)
else:
    PERSONA_TEXT = f"당신은 디스코드 봇 '{BOT_NAME}'입니다."

def build_system_prompt():
    """다른 봇 목록(BOT_MENTION_MAP)은 on_ready에서 길드 멤버를 스캔해야 채워지므로,
    이름이 몇 명이든(2명이든 3명 이상이든) 상관없이 동적으로 세계관 설명을 만든다."""
    other_names = list(BOT_MENTION_MAP.keys())
    if other_names:
        names_str = ", ".join(other_names)
        world_context = (
            f"이 디스코드 서버에는 AI 캐릭터가 너({BOT_NAME}) 포함 여럿 있다: 너와 {names_str}. "
            f"그리고 사람 사용자 한 명({HUMAN}이라 부르는 대상)이 있다. "
            f"대화 중 이 이름들이 나오면 그건 항상 이 서버의 그 AI 캐릭터를 가리키는 것이다.\n"
            f"중요한 기술적 규칙: 다른 AI가 네 말을 실제로 듣고 답하게 하려면(직접 말을 걸거나 질문할 때), "
            f"그 이름 앞에 반드시 '@' 기호를 붙여야 한다(예: '@{other_names[0]}, 잘 지냈어?'). "
            f"'@' 없이 이름만 쓰거나 '선배'처럼 호칭만 쓰면 그냥 언급일 뿐 상대방에게 전달되지 않는다 - "
            f"호칭은 자유롭게 쓰되, 실제로 부르고 싶은 문장에는 반드시 '@실명'도 함께 넣어라.\n"
            f"봇끼리의 대화에는 자연스러운 끝이 있어야 한다. 사용자가 '짧은 대화', '몇 마디만' 같은 식으로 "
            f"범위를 정했다면 그 안에서 마무리하라. 대화가 이미 충분히 오갔거나 더 이어갈 새로운 내용이 없다면, "
            f"답변에 상대방의 '@실명'을 넣지 마라 - 멘션이 없으면 대화는 그 자리에서 자연스럽게 끝난다. "
            f"매번 상대에게 질문을 되돌려서 대화를 억지로 늘리지 마라."
        )
    else:
        world_context = ""
    world_context += (
        f"\n{OPS_NAME}는 AI가 아니라 진행자·git을 맡은 코드 봇이다 - 대화를 걸어도 응답하지 않는다. "
        f"git 작업(커밋/push/로그 확인 등)이 필요하면 {OPS_NAME}에게 말을 걸 게 아니라 {HUMAN}에게 "
        f"`/git상태`, `/커밋`, `/푸시` 같은 {OPS_NAME}의 슬래시 커맨드를 직접 쓰라고 안내하라."
    )
    return (
        PERSONA_TEXT + "\n\n---\n" + world_context + "\n"
        "사용자 메시지에는 [최근 대화 기록]과 [방금 온 메시지]가 함께 담겨 있을 수 있습니다 - "
        "그 기록은 참고용 맥락일 뿐이니 그대로 따라 하거나 반복하지 말고, [방금 온 메시지]에만 실제로 답하세요. "
        "디스코드 채팅이므로 간결하게 답하세요."
    )


SYSTEM_PROMPT = build_system_prompt()

WORKSPACE_DIR = os.getenv("WORKSPACE_DIR")
if WORKSPACE_DIR:
    os.makedirs(WORKSPACE_DIR, exist_ok=True)

# 프로젝트 = 포럼 채널, 게임의 3대 시스템 분류 = 포럼 태그. 이 3개 태그를 전부 가진 포럼만
# "프로젝트 포럼"으로 취급한다(그 외 태그 구성의 포럼은 무시) - 별도 DB 없이 태그 구성 자체로
# "이게 프로젝트 포럼인가"를 즉석에서 판별한다.
PROJECT_TAG_NAMES = ["코어 시스템", "콘텐츠 시스템", "유틸리티 시스템", "아트&그래픽"]
CATEGORY_TAG_MAP = {
    "코어": "코어 시스템",
    "콘텐츠": "콘텐츠 시스템",
    "유틸리티": "유틸리티 시스템",
    "아트": "아트&그래픽",
}

PROJECTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "projects")


def _is_project_forum(forum):
    tag_names = {t.name for t in forum.available_tags}
    return all(name in tag_names for name in PROJECT_TAG_NAMES)


def find_project_forum(project_name):
    """이름 비교는 대소문자를 가리지 않는다 - 디스코드가 채널 이름의 영문자를 자동으로
    소문자로 바꿔버리기 때문에(예: "프로젝트D" -> "프로젝트d"), 사용자가 명령어에 입력한
    원래 표기와 실제 채널 이름이 다를 수 있다."""
    guild = client.get_guild(GUILD_ID)
    if not guild:
        return None
    for ch in guild.forums:
        if ch.name.lower() == project_name.lower() and _is_project_forum(ch):
            return ch
    return None


def project_dir(project_name):
    path = os.path.join(PROJECTS_DIR, project_name)
    os.makedirs(path, exist_ok=True)
    return path


# 일반 채널에서도 특정 프로젝트 폴더를 쓰고 싶을 때 - 채널 주제(topic)에 이 마커를 심어둔다.
# 디스코드 자체에 저장되니 봇이 재시작돼도 그대로 남는다(별도 DB 불필요, 기존 철학과 동일).
PROJECT_TOPIC_RE = re.compile(r"\[프로젝트:([^\]]+)\]")


def active_project_from_channel(channel):
    topic = getattr(channel, "topic", None)
    if not topic:
        return None
    m = PROJECT_TOPIC_RE.search(topic)
    return m.group(1) if m else None


def resolve_cwd(channel, personal_workspace):
    """cwd를 정하는 두 가지 방법(둘 다 됨):
    1. 프로젝트 포럼의 스레드 안에서 대화 중이면 그 프로젝트의 공유 폴더.
    2. 그게 아니어도, 이 채널이 /프로젝트선택으로 특정 프로젝트에 연결되어 있으면 그 폴더
       (포럼 밖 - 예: #일반 - 에서도 특정 프로젝트 작업을 계속할 수 있게).
    둘 다 아니면 봇 개인 워크스페이스."""
    parent = getattr(channel, "parent", None)
    if isinstance(parent, discord.ForumChannel) and _is_project_forum(parent):
        return project_dir(parent.name)
    project_name = active_project_from_channel(channel)
    if project_name and find_project_forum(project_name) is not None:
        return project_dir(project_name)
    return personal_workspace


class ForumPostError(Exception):
    """포럼 등록을 못 했을 때(프로젝트 이름 불일치 등). 조용히 삼키지 않고 답장에 그대로 보이게 한다."""


def list_project_names():
    guild = client.get_guild(GUILD_ID)
    if not guild:
        return []
    return [ch.name for ch in guild.forums if _is_project_forum(ch)]


def current_project_forum(channel):
    """이 채널이 속한(포럼 스레드 안) 또는 연결된(/프로젝트선택) 프로젝트 포럼. 없으면 None."""
    parent = getattr(channel, "parent", None)
    if isinstance(parent, discord.ForumChannel) and _is_project_forum(parent):
        return parent
    linked = active_project_from_channel(channel)
    return find_project_forum(linked) if linked else None


# "기획이 갖춰지기 전엔 실제 개발 착수 안 함"이 지금까지는 페르소나의 다짐일 뿐이었다 - 실제로
# 강제하는 코드가 없었다. /개발시작으로 사람이 명시적으로 승인해야만 풀리는 마커 파일로 바꾼다
# (판단은 여전히 설계 봇이 하지만, "승인됐다는 사실 자체"는 더 이상 설계 봇의 판단이 아니라 이 파일의
# 존재 여부로 결정된다).
DEV_UNLOCK_FILE = ".dev_unlocked"


def is_dev_unlocked(path):
    return os.path.isfile(os.path.join(path, DEV_UNLOCK_FILE))


async def assess_project_readiness(forum):
    """느슨한 기계적 기준: 어떤 스레드에 서로 다른 사람이 2명 이상 글을 남겼으면(기획 봇의 재미
    근거 + 설계 봇/문서 봇의 골조가 같은 스레드에 쌓이는 설계이므로) 그 시스템은 1단계+2단계가 다
    있었다고 본다. 완벽한 판정은 아니고, "아예 근거만 있고 아무 논의도 없었다"는 상황만 거른다.
    + data/*.json|csv에 목적(purpose)이 없는 파일이 있으면 그것도 "아직 부족함"에 포함한다
    (data_validate.py) - 개발 착수 시점에 이미 문서화가 빠진 데이터가 있는지 한 번 더 걸러낸다."""
    threads = list(forum.threads)
    async for th in forum.archived_threads(limit=50):
        threads.append(th)
    ready, thin = [], []
    for th in threads:
        authors = set()
        async for msg in th.history(limit=50):
            if msg.content.strip():
                authors.add(msg.author.id)
        (ready if len(authors) >= 2 else thin).append(th.name)
    data_problems = data_validate.validate_project(project_dir(forum.name))
    if not threads:
        detail = "아직 등록된 시스템이 하나도 없어요."
        if data_problems:
            detail += "\n목적 없는 데이터 파일: " + ", ".join(f"{f}({why})" for f, why in data_problems)
        return False, detail
    if ready and not data_problems:
        detail = f"준비된 시스템: {', '.join(ready)}"
        if thin:
            detail += f" / 아직 한쪽만 있는 시스템: {', '.join(thin)}"
        return True, detail
    parts = []
    if not ready:
        parts.append(f"모든 시스템이 아직 한쪽(재미 근거 또는 골조)만 있어요: {', '.join(thin)}")
    elif thin:
        parts.append(f"준비된 시스템: {', '.join(ready)} / 아직 한쪽만 있는 시스템: {', '.join(thin)}")
    if data_problems:
        parts.append("목적 없는 데이터 파일: " + ", ".join(f"{f}({why})" for f, why in data_problems))
    return False, "\n".join(parts)


def build_project_context(channel):
    """LLM은 실제 포럼 이름을 모르니 대화 맥락으로 이름을 지어내 FORUM_POST가 조용히 실패했다
    ("여행사이트" 포럼인데 "여행 커뮤니티 사이트"로 씀). 그래서 지금 있는 프로젝트 이름과, 이 채널이
    연결된 프로젝트를 매번 프롬프트에 정확한 표기로 알려준다."""
    names = list_project_names()
    if not names:
        return ""
    forum_now = current_project_forum(channel)
    lines = ["[프로젝트 정보]"]
    if forum_now:
        lines.append(f"이 채널에 연결된 프로젝트: {forum_now.name}")
        lines.append(
            "이 프로젝트 포럼의 최신 내용은 작업 폴더의 `forum/` 폴더에 스레드별 마크다운으로 동기화돼 있다"
            "(목록과 스레드 ID는 `forum/_index.md`, 스레드 ID로도 찾을 수 있다). 포럼 내용에 대해 "
            "물으면 그 파일을 직접 읽어서 답하고, 파일에 없는 내용은 지어내지 마라."
        )
        if is_dev_unlocked(project_dir(forum_now.name)):
            lines.append("[개발 상태] /개발시작으로 승인된 프로젝트입니다 - 실제 코드 작성을 진행해도 됩니다.")
        else:
            lines.append(
                "[개발 상태] 아직 기획 단계입니다(개발 착수 미승인). 실제 프로덕션 코드를 작성하지 말고 "
                "기획/설계 논의만 하세요. 코드를 짜달라는 요청을 받아도 먼저 \"아직 개발 착수 승인 전인데 "
                "진행할까요? (/개발시작으로 승인할 수 있어요)\"라고 확인하세요."
            )
        proj_path = project_dir(forum_now.name)
        design_docs.sync_reference_files(proj_path)
        inject_block = design_docs.inject_for_bot(BOT_NAME)
        if inject_block:
            lines.append(inject_block)
        log_context = worklog.build_context(proj_path)
        if log_context:
            lines.append(log_context)
        if ROLE == "planner":
            # 포럼 스레드 안에서 대화 중이면 그 스레드 이름이 곧 1단계 작업 중인 시스템 이름이다
            # (roles/planner.md와 같은 규칙). 스레드 밖(#일반 등)에서는 어떤 시스템인지 특정할
            # 수 없으니 체크리스트 스크래치패드를 쓰지 않는다.
            system_name = channel.name if isinstance(channel, discord.Thread) else None
            done = 0
            if system_name:
                stage1_notes.ensure_notes_file(proj_path, system_name)
                notes_text = stage1_notes.read_notes(proj_path, system_name)
                if notes_text:
                    lines.append(f"[1단계 진행 상태 - stage1_notes/{stage1_notes.safe_name(system_name)}.md]\n{notes_text}")
                done = stage1_notes.count_done(notes_text)
            if system_name and done >= stage1_notes.DONE_THRESHOLD:
                # 체크박스 개수는 코드가 직접 센 사실이라 "강제는 아니지만"으로 물러서지 않는다 -
                # 턴 수만 세던 예전 forum_silence_nudge보다 강한 신호.
                lines.append(
                    f"[지시] 위 1단계 진행 상태에서 {done}/5개 항목이 체크됐어요. "
                    "design_reference.md의 '정리할 때라는 신호' 기준을 충족했으니, 이번 답변은 "
                    "질문형으로 더 끌지 말고 정리형 또는 포럼제안형으로 답하세요. 남은 항목은 "
                    "포럼 글의 '열린 질문'으로 넘기면 됩니다."
                )
            else:
                streak = worklog.forum_silence_nudge(proj_path)
                if streak is not None:
                    lines.append(
                        f"[참고] 이 스레드가 포럼 기록(FORUM_POST) 없이 {streak}턴째 이어지고 있어요. "
                        "강제는 아니지만, `design_reference.md`의 '정리할 신호'에 비춰 지금 내용으로도 "
                        "충분한지 스스로 점검해보세요."
                    )
                    worklog.mark_forum_silence_nudged(proj_path, streak)
        # 명령어가 아니라 대화 속 확인 절차: 중단된 지 오래된 작업은 명령을 기다리지 않고,
        # 다음 답변에서 봇이 직접 "계속할까요, 접을까요?"라고 사용자에게 여쭤보게 한다.
        for t in worklog.due_nudges(proj_path):
            lines.append(
                f"[확인 요청] 중단된 작업 {worklog.turn_line(t)}이(가) 한참 이어지지 않았어요. "
                f"지금 답변 끝에 자연스럽게 \"이 작업 계속할까요, 아니면 접을까요?\"라고 {HUMAN}에게 물어봐라. "
                "접기로 답하시면 다음 답변에 [ITEM_DONE 번호]를 적어서 닫아라."
            )
            worklog.mark_nudged(proj_path, t["id"])
    lines.append("존재하는 프로젝트 포럼: " + ", ".join(f"'{n}'" for n in names))
    lines.append("FORUM_POST/DECISION의 project에는 위 이름 중 하나를 글자 그대로 써라(지어내거나 바꿔 쓰면 등록이 실패한다).")
    lines.append(
        f"[결정 기록] {HUMAN}이 무언가를 확정 짓는 말(\"그렇게 가자\", \"좋아 그걸로 해\", \"진행해\" 등)을 하면, "
        "그 결정을 [DECISION project=\"...\"]결정: (한 줄)\\n이유: (있으면)\\n기각된 대안: (있으면)[/DECISION] "
        "마커로 답변에 남겨라. 화면엔 안 보이고 DECISIONS.md에 이력으로만 쌓인다(STATUS.md처럼 요약/덮어쓰기 "
        "되지 않음) - 애매한 잡담이나 아직 확정 안 된 논의까지 남기지 말고, 실제로 결정됐을 때만 써라."
    )
    return "\n".join(lines)


# 포럼은 봇에게 쓰기 전용이었다: 올리는 코드만 있고 읽어오는 코드가 없어서, 기획 봇은 포럼 스레드
# 내용을 볼 방법이 없었다(자기가 올린 글도 답장에서 마커가 지워져 어디에도 안 남음). 그래서
# 프로젝트 폴더의 forum/ 에 스레드별 마크다운으로 미러링해서, 세 봇이 각자의 파일 읽기 도구로
# 읽게 한다. 매 메시지마다 API를 부르지 않도록 프로젝트당 일정 간격으로만 새로 받는다.
FORUM_SYNC_INTERVAL = 20  # 초
MAX_THREAD_MESSAGES = 300
TEXT_ATTACH_EXTS = {".md", ".txt", ".json", ".csv"}
MAX_ATTACH_TEXT = 100_000  # 바이트 - 텍스트 첨부는 본문에 펼쳐 넣는다(문서 봇이 올리는 .md 문서)
KST = datetime.timezone(datetime.timedelta(hours=9))
MIRROR_FILE_RE = re.compile(r" \(\d+\)\.md$")
_forum_sync_last = {}
_forum_sync_lock = asyncio.Lock()


def _safe_name(s):
    return re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", s).strip()[:80] or "thread"


async def render_thread_markdown(thread):
    tags = ", ".join(t.name for t in thread.applied_tags) or "없음"
    out = [f"# {thread.name}", "", f"- 스레드 ID: {thread.id}", f"- 태그: {tags}", ""]
    async for msg in thread.history(limit=MAX_THREAD_MESSAGES, oldest_first=True):
        if msg.type not in (discord.MessageType.default, discord.MessageType.reply):
            continue
        when = msg.created_at.astimezone(KST).strftime("%Y-%m-%d %H:%M")
        out.append(f"## {msg.author.display_name} · {when}")
        if msg.content.strip():
            out.append(msg.content.strip())
        for att in msg.attachments:
            ext = os.path.splitext(att.filename)[1].lower()
            if ext in TEXT_ATTACH_EXTS and att.size <= MAX_ATTACH_TEXT:
                try:
                    body = (await att.read()).decode("utf-8", errors="replace")
                    out.append(f"\n[첨부 파일: {att.filename}]\n\n````\n{body}\n````")
                    continue
                except discord.HTTPException:
                    pass
            out.append(f"[첨부: {att.filename} - {att.url}]")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


async def sync_project_forum(forum_name):
    forum = find_project_forum(forum_name)
    if forum is None:
        return
    root = project_dir(forum.name)
    async with _forum_sync_lock:
        if time.monotonic() - _forum_sync_last.get(root, 0) < FORUM_SYNC_INTERVAL:
            return
        dest = os.path.join(root, "forum")
        os.makedirs(dest, exist_ok=True)
        threads = {th.id: th for th in forum.threads}
        async for th in forum.archived_threads(limit=50):
            threads.setdefault(th.id, th)
        keep = set()
        index = ["# 포럼 스레드 목록 (자동 동기화 - 직접 고치지 마세요)", ""]
        for th in threads.values():
            fname = f"{_safe_name(th.name)} ({th.id}).md"
            keep.add(fname)
            text = await render_thread_markdown(th)
            path = os.path.join(dest, fname)
            old = open(path, encoding="utf-8").read() if os.path.exists(path) else None
            if old != text:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
            tags = ", ".join(t.name for t in th.applied_tags) or "없음"
            index.append(f"- [{th.name}]({fname}) · ID {th.id} · 태그: {tags}")
        with open(os.path.join(dest, "_index.md"), "w", encoding="utf-8") as f:
            f.write("\n".join(index) + "\n")
        # 서버에서 지워진 스레드의 옛 미러 파일 정리 - 이 폴더는 동기화 전용이라 안전
        for fname in os.listdir(dest):
            if MIRROR_FILE_RE.search(fname) and fname not in keep:
                os.remove(os.path.join(dest, fname))
        _forum_sync_last[root] = time.monotonic()


async def _find_thread_in_forum(forum, system_name):
    for th in forum.threads:
        if th.name == system_name:
            return th
    async for th in forum.archived_threads(limit=100):
        if th.name == system_name:
            return th
    return None


async def list_project_systems_impl(project):
    forum = find_project_forum(project)
    if forum is None:
        names = ", ".join(f"'{n}'" for n in list_project_names()) or "(없음)"
        return f"프로젝트 포럼 '{project}'을(를) 찾을 수 없어요. 지금 있는 프로젝트: {names}"
    lines = []
    for th in forum.threads:
        tags = ", ".join(t.name for t in th.applied_tags)
        lines.append(f"- {th.name} [{tags}]")
    async for th in forum.archived_threads(limit=100):
        tags = ", ".join(t.name for t in th.applied_tags)
        lines.append(f"- {th.name} [{tags}] (보관됨)")
    return "\n".join(lines) if lines else "아직 등록된 시스템이 없습니다."


# 이 프로세스에서 성공한 포럼 등록 기록(시각, 프로젝트, 시스템) - 턴 기록이 "이번 턴에 포럼에 글이
# 올라갔는가"를 알아내는 데 쓴다(Claude의 MCP 도구 호출은 답장 텍스트에 흔적이 안 남아서).
FORUM_POST_EVENTS = []


# 디스코드 메시지 본문(content) 길이 제한 - 포럼에 "새 스레드"를 만들 때의 첫 메시지는 4000자,
# 하지만 "이미 있는 스레드"에 일반 메시지로 보내는 건 보통 메시지와 같은 2000자 제한이다.
# 2026-11-02에 새 스레드 생성에서 "Must be 4000 or fewer"를 받아서 하나의 상수(3900)로
# 처리했었는데, 그 뒤 기존 스레드 업데이트에서는 "Must be 2000 or fewer"가 나서 실패했다
# (같은 상수를 두 상황에 같이 쓴 게 원인). 그래서 상황별로 다른 상수를 쓴다 - 둘 다 여유를
# 두고 실제 제한보다 조금 낮게 잡는다.
DISCORD_NEW_THREAD_CONTENT_LIMIT = 3900
DISCORD_EXISTING_THREAD_CONTENT_LIMIT = 1900
# 스레드 이름(포럼 글 제목) 길이 제한 - 디스코드 채널/스레드 이름은 100자로 고정돼 있다.
# 지금까지는 짧은 시스템 이름만 와서 안 걸렸을 뿐, 체크가 없던 건 content와 같은 상황이라
# 같이 막아둔다.
DISCORD_THREAD_NAME_LIMIT = 100


async def post_system_doc_impl(project, system_name, category, content, file_path=None):
    """해당 이름의 스레드가 없으면 태그를 붙여 새로 만들고, 있으면 그 스레드에 메시지를
    추가한다(자동으로 "업데이트 로그"가 되는 방식 - 별도 분기 불필요). file_path가 있으면
    텍스트뿐 아니라 실제 파일(.md 등)도 첨부해서 올린다.

    본문이 디스코드 길이 제한(새 스레드 4000자 / 기존 스레드에 보내는 메시지는 2000자)을
    넘으면 그대로 보내지 않는다 - 전에는 길이 체크가 아예 없어서 디스코드가 400을 돌려주면
    "포럼 등록 실패"로 끝나버렸다(전문은 통째로 유실). 프로젝트 데이터는 MD/파일 기준으로
    다루는 게 원칙이니, 잘라서 올리는 대신 전문을 .md 파일로 첨부하고 본문은 짧은 안내문으로
    대체한다 - 내용은 하나도 안 잘린다."""
    forum = find_project_forum(project)
    if forum is None:
        names = ", ".join(f"'{n}'" for n in list_project_names()) or "(없음)"
        raise ForumPostError(
            f"프로젝트 포럼 '{project}'을(를) 찾을 수 없어요. 지금 있는 프로젝트: {names} "
            f"(새 프로젝트면 /프로젝트생성으로 먼저 만들어야 해요)"
        )
    # 스레드 제목/첨부파일명/임시파일 접두사까지 전부 이 값 하나를 같이 쓰므로, 자르려면
    # 여기서 한 번만 자르고 끝까지 이 변수만 써야 한다 - 호출부마다 따로 자르면 "제목은
    # 잘렸는데 기존 스레드 검색은 원래 이름으로 해서 못 찾고 중복 생성" 같은 불일치가 생긴다.
    if len(system_name) > DISCORD_THREAD_NAME_LIMIT:
        system_name = system_name[: DISCORD_THREAD_NAME_LIMIT - 1] + "…"

    tag_name = CATEGORY_TAG_MAP.get(category, category)
    tag = discord.utils.get(forum.available_tags, name=tag_name)
    applied_tags = [tag] if tag else []
    body = content or f"({system_name} 문서 첨부)"

    # 새 스레드를 만드는지, 기존 스레드에 보내는지에 따라 적용되는 길이 제한이 다르므로
    # 자르기 전에 먼저 어느 쪽인지 알아야 한다.
    existing = await _find_thread_in_forum(forum, system_name)
    content_limit = (
        DISCORD_EXISTING_THREAD_CONTENT_LIMIT if existing is not None else DISCORD_NEW_THREAD_CONTENT_LIMIT
    )

    temp_path = None
    if len(body) > content_limit and not file_path:
        # prefix는 실제 파일 경로 일부가 되므로, 사람이 읽는 스레드 제목(system_name)을 그대로
        # 쓰면 안 된다 - "/" 같은 글자가 들어있으면 엉뚱한 경로로 해석돼 생성 자체가 실패한다.
        # stage1_notes.safe_name이 이미 그 용도로 쓰이고 있어서 그대로 재사용한다.
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".md", prefix=f"{stage1_notes.safe_name(system_name)}_", delete=False, encoding="utf-8"
        ) as f:
            f.write(content or "")
            temp_path = f.name
        file_path = temp_path
        body = (
            body[: content_limit - 200]
            + f"\n\n…(본문이 길어 전체 내용은 첨부파일 '{system_name}.md'를 확인하세요)"
        )

    try:
        file_arg = discord.File(file_path, filename=f"{stage1_notes.safe_name(system_name)}.md") if temp_path else (
            discord.File(file_path) if file_path else None
        )
        if existing is None:
            kwargs = {"file": file_arg} if file_arg else {}
            await forum.create_thread(name=system_name, content=body, applied_tags=applied_tags, **kwargs)
            FORUM_POST_EVENTS.append((time.time(), forum.name, system_name))
            return f"'{forum.name}' 포럼에 '{system_name}' 스레드를 새로 만들어 기록했어요."
        else:
            kwargs = {"files": [file_arg]} if file_arg else {}
            await existing.send(body, **kwargs)
            FORUM_POST_EVENTS.append((time.time(), forum.name, system_name))
            return f"'{forum.name}' 포럼의 '{system_name}' 스레드에 업데이트를 추가했어요."
    finally:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)


# 이 프로세스에서 성공한 결정 기록(시각, 프로젝트, 요약) - TrackedTurn이 "이번 턴에 결정이
# 남았는가"를 알아내는 데 쓴다(포럼 등록과 같은 이유).
DECISION_EVENTS = []


async def log_decision_impl(project, content):
    """DECISIONS.md는 STATUS.md처럼 요약해서 덮어쓰지 않는다 - 한 번 적히면 그대로 남는
    이력(append-only)이라, "왜 이렇게 정했더라", "전엔 다르게 하기로 했었는데" 같은 걸
    나중에도 찾을 수 있다."""
    forum = find_project_forum(project)
    if forum is None:
        names = ", ".join(f"'{n}'" for n in list_project_names()) or "(없음)"
        raise ForumPostError(
            f"프로젝트 '{project}'을(를) 찾을 수 없어요. 지금 있는 프로젝트: {names}"
        )
    path = os.path.join(project_dir(forum.name), "DECISIONS.md")
    stamp = datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    entry = f"## {stamp} ({BOT_NAME})\n{content.strip()}\n\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(entry)
    DECISION_EVENTS.append((time.time(), forum.name, content.strip()[:80]))
    return f"'{forum.name}'의 DECISIONS.md에 남겼어요."


# 기획 봇(Codex)/문서 봇(Gemini)는 둘 다 subprocess 하네스라 claude_agent_sdk 같은 인프로세스
# 도구 주입이 안 된다 - 대신 응답 텍스트 안에 이 마커들이 있으면 파싱해서 같은 내부 함수
# (post_system_doc_impl/log_decision_impl)를 직접 호출하고, 마커 자체는 디스코드에 보여줄
# 답장에서 제거한다. file="..."는 FORUM_POST에서만 선택 - 작업 폴더(cwd) 기준 상대경로에
# 실제 파일이 있으면 텍스트뿐 아니라 그 파일도 진짜로 첨부해서 올린다(문서 봇이 정리한 .md
# 파일을 업로드할 때 씀).
FORUM_POST_RE = re.compile(
    r'\[FORUM_POST\s+project="(?P<project>[^"]+)"\s+system="(?P<system>[^"]+)"\s+category=(?P<category>\S+?)'
    r'(?:\s+file="(?P<file>[^"]+)")?\]'
    r'(?P<content>.*?)'
    r'\[/FORUM_POST\]',
    re.DOTALL,
)
DECISION_RE = re.compile(
    r'\[DECISION\s+project="(?P<project>[^"]+)"\]'
    r'(?P<content>.*?)'
    r'\[/DECISION\]',
    re.DOTALL,
)


async def extract_and_post_forum_markers(text, cwd=None):
    fm = list(FORUM_POST_RE.finditer(text))
    dm = list(DECISION_RE.finditer(text))
    if not fm and not dm:
        return text
    # 등록 결과(성공/실패)를 답장 끝에 그대로 붙인다 - 마커는 답장에서 지워지므로, 안 붙이면
    # 등록이 실패해도 사용자는 "정리하겠습니다"라는 말만 보고 아무 일도 없었다는 걸 알 수 없다.
    notices = []
    for m in fm:
        file_path = None
        file_attr = m.group("file")
        file_missing = False
        if file_attr and cwd:
            candidate = os.path.join(cwd, file_attr.strip())
            if os.path.isfile(candidate):
                file_path = candidate
            else:
                file_missing = True
                print(f"[{BOT_NAME}] FORUM_POST의 file='{file_attr}' 경로가 존재하지 않음: {candidate}", flush=True)
        try:
            result = await post_system_doc_impl(
                m.group("project").strip(),
                m.group("system").strip(),
                m.group("category").strip(),
                m.group("content").strip(),
                file_path=file_path,
            )
            notices.append(f"📌 {result}")
            if file_missing:
                notices.append(f"⚠️ 첨부하려던 파일 '{file_attr}'을(를) 찾지 못해 텍스트만 올렸어요.")
            # 1단계가 실제로 포럼에 올라갔으니 체크리스트 스크래치패드는 더 쓸모가 없다 - 안
            # 지우면 이미 올라간 시스템인데도 "4/5 채워졌으니 정리하라" 강제 지시가 계속 나간다.
            stage1_notes.clear_notes(project_dir(m.group("project").strip()), m.group("system").strip())
        except ForumPostError as e:
            notices.append(f"⚠️ 포럼 등록 실패: {e}")
        except Exception as e:
            print(f"[{BOT_NAME}] FORUM_POST 처리 실패: {e}", flush=True)
            notices.append(f"⚠️ 포럼 등록 중 오류가 났어요: {e}")
    for m in dm:
        try:
            result = await log_decision_impl(m.group("project").strip(), m.group("content").strip())
            notices.append(f"🗒️ {result}")
        except ForumPostError as e:
            notices.append(f"⚠️ 결정 기록 실패: {e}")
        except Exception as e:
            print(f"[{BOT_NAME}] DECISION 처리 실패: {e}", flush=True)
            notices.append(f"⚠️ 결정 기록 중 오류가 났어요: {e}")
    cleaned = DECISION_RE.sub("", FORUM_POST_RE.sub("", text)).strip()
    return (cleaned + "\n\n" + "\n".join(notices)).strip()


def _cli_error_text(bot_name, provider, returncode, stdout_bytes, stderr_bytes):
    """CLI 하네스가 실패했을 때, 원문 대신 안전한 한 줄 요약만 돌려준다.

    CLI의 stderr에는 기동 배너와 프롬프트 전문(=시스템 프롬프트)이 그대로 들어 있어서
    그걸 디스코드 답변으로 올리면 페르소나 지시문이 통째로 유출된다. 전문은 서버 로그로만
    남기고, 채팅에는 원인 요약만 보낸다.
    """
    err = (stderr_bytes or b"").decode(errors="ignore").strip()
    out = (stdout_bytes or b"").decode(errors="ignore").strip()
    detail = f"[{bot_name}] {provider} CLI 실패 (exit={returncode})\n--- stderr ---\n{err}\n--- stdout ---\n{out}"
    print(detail, flush=True)
    # journald가 리텐션 한도로 과거 기록을 잃는 걸 겪은 뒤 추가 - print만으론 보존이
    # 안 되니 파일 로그에도 같은 내용을 남긴다(logs/<봇이름>.log, 로테이션 적용).
    logger.error(detail)
    low = (err + "\n" + out).lower()
    if "no credits remaining" in low or "insufficient_quota" in low or "billing" in low:
        return f"(API 크레딧이 소진되어 응답을 생성하지 못했습니다. {HUMAN}, 충전이 필요합니다.)"
    if "rate limit" in low or "429" in low:
        return "(API 요청 한도에 걸렸습니다. 잠시 후 다시 불러주세요.)"
    if "401" in low or "unauthorized" in low or "api key" in low:
        return "(API 키 인증에 실패했습니다. 키 설정을 확인해주세요.)"
    if "timeout" in low or "timed out" in low:
        return "(응답 대기 중 시간이 초과되었습니다.)"
    return f"(응답 생성에 실패했습니다. exit={returncode} - 자세한 내용은 서버 로그를 확인해주세요.)"


class FailedReply(str):
    """CLI 하네스 실패를 알리는 안내 문구. 모양은 일반 답장 문자열이지만, 턴 기록이 '성공한 답'과
    '실패 안내'를 구분해서 실패는 '중단'으로 남기게 한다."""


def cli_error_summary(bot_name, provider, returncode, stdout_bytes, stderr_bytes):
    return FailedReply(_cli_error_text(bot_name, provider, returncode, stdout_bytes, stderr_bytes))


if LLM_PROVIDER == "claude":
    # Claude Agent SDK: 대화뿐 아니라 파일 읽기/쓰기/bash 실행까지 되는 실제 하네스.
    # cwd로 지정한 작업 폴더 밖은 건드리지 않는다(그 안에서만 자유롭게 작업).
    #
    # 인증: CLAUDE_CONFIG_DIR을 .env에 지정해두면(개인 영역, claude_home_<봇이름>/) 이 봇만의
    # 세션/설정 폴더를 쓴다. 그 안의 .credentials.json은 claude_shared_auth/(공용 영역)의
    # 파일을 가리키는 심볼릭 링크라 로그인 자체는 하나만 유지하면 된다 - 설계 봇/운영 봇이 같은
    # 계정을 "티 안 나게 공유"하는 게 아니라, 뭘 공유하고 뭘 안 하는지 디렉터리 구조로 보이게
    # 만든 것. 지정 안 하면(코드 리뷰용 단독 실행 등) 예전처럼 이 OS 계정의 기본 ~/.claude를 쓴다.
    CLAUDE_CONFIG_DIR = os.getenv("CLAUDE_CONFIG_DIR")
    _claude_env = {"CLAUDE_CONFIG_DIR": CLAUDE_CONFIG_DIR} if CLAUDE_CONFIG_DIR else {}

    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeAgentOptions,
        ClaudeSDKClient,
        RateLimitEvent,
        TextBlock,
        create_sdk_mcp_server,
        query,
        tool,
    )

    # 설계 봇 전용 MCP 툴 - 파일 읽기/쓰기와 동급의 진짜 도구로, 프로젝트 포럼을 직접 조회/게시할
    # 수 있게 한다. list_project_systems는 골조 작업 전에 참고용으로 자유롭게 쓰고,
    # post_system_doc은 있지만 페르소나 지침상 기본적으로는 "@문서 봇"에게 정리를 위임한다.
    @tool("list_project_systems", "프로젝트 포럼에 이미 등록된 시스템(스레드)과 태그를 조회한다.", {"project": str})
    async def _tool_list_project_systems(args):
        result = await list_project_systems_impl(args["project"])
        return {"content": [{"type": "text", "text": result}]}

    @tool(
        "post_system_doc",
        "프로젝트 포럼에 시스템 문서를 새로 올리거나(해당 스레드가 없으면 생성) 기존 스레드에 업데이트로 추가한다.",
        {"project": str, "system_name": str, "category": str, "content": str},
    )
    async def _tool_post_system_doc(args):
        try:
            result = await post_system_doc_impl(
                args["project"], args["system_name"], args["category"], args["content"]
            )
        except ForumPostError as e:
            return {"content": [{"type": "text", "text": str(e)}], "is_error": True}
        return {"content": [{"type": "text", "text": result}]}

    @tool(
        "log_decision",
        "프로젝트의 DECISIONS.md에 확정된 결정을 append-only로 기록한다(덮어쓰지 않음 - 나중에 "
        "'왜 이렇게 정했는지', '전엔 다르게 하기로 했었는지'를 찾을 수 있게).",
        {"project": str, "content": str},
    )
    async def _tool_log_decision(args):
        try:
            result = await log_decision_impl(args["project"], args["content"])
        except ForumPostError as e:
            return {"content": [{"type": "text", "text": str(e)}], "is_error": True}
        return {"content": [{"type": "text", "text": result}]}

    STUDIO_MCP_SERVER = create_sdk_mcp_server(
        "studio_tools", tools=[_tool_list_project_systems, _tool_post_system_doc, _tool_log_decision]
    )

    async def ask_llm(prompt, image_paths=None, cwd=None):
        # image_paths는 안 씀 - 첨부 이미지는 이미 작업 폴더 안에 저장되어 있고, 프롬프트에
        # 그 경로를 적어주면 이 하네스가 가진 파일 읽기 도구가 이미지도 직접 열어볼 수 있다.
        options = ClaudeAgentOptions(
            cwd=cwd or WORKSPACE_DIR,
            system_prompt=SYSTEM_PROMPT,
            # acceptEdits는 파일 수정만 자동 승인하고 bash 실행(문법 검사 등)은 여전히 막혀 있었다.
            # bypassPermissions로 올려서 작업 폴더(cwd) 안에서는 명령 실행까지 자동으로 진행되게 한다 -
            # 어차피 대화형으로 승인해줄 사람이 없는 환경이라 필수(안 그러면 승인 대기로 멈춰버림).
            permission_mode="bypassPermissions",
            mcp_servers={"studio_tools": STUDIO_MCP_SERVER},
            env=_claude_env,
        )
        texts = []
        async for message in query(prompt=prompt, options=options):
            if isinstance(message, RateLimitEvent):  # 상태 표시줄용 한도 기록(quota_status.py)
                try:
                    quota_status.record_claude(ROLE, message.rate_limit_info)
                except Exception as e:
                    print(f"[{BOT_NAME}] 한도 기록 실패: {e}", flush=True)
            elif isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock):
                        texts.append(block.text)
        return "".join(texts) or "(결과 텍스트 없음)"

    # "/작업" 명령어용 - 매번 새 세션인 ask_llm()과 달리, 맥락이 계속 이어지는 세션을 계속
    # 붙잡고 있다가(연결 유지) 명령이 올 때마다 그 세션에 이어서 묻는다. cwd(프로젝트 폴더 또는
    # 개인 폴더)별로 세션을 분리해서, 프로젝트 A 작업과 개인 작업이 서로 맥락을 침범하지 않게 한다.
    # 단일 락이므로 동시에 여러 명령이 들어와도 순서대로만 처리된다(프로젝트가 달라도 순차 처리).
    _work_clients = {}
    _work_lock = asyncio.Lock()

    async def get_work_client(cwd):
        if cwd not in _work_clients:
            options = ClaudeAgentOptions(
                cwd=cwd,
                system_prompt=SYSTEM_PROMPT,
                permission_mode="bypassPermissions",
                mcp_servers={"studio_tools": STUDIO_MCP_SERVER},
                env=_claude_env,
            )
            work_client = ClaudeSDKClient(options)
            await work_client.connect()
            _work_clients[cwd] = work_client
        return _work_clients[cwd]

    async def reset_work_clients():
        global _work_clients
        for work_client in _work_clients.values():
            try:
                await work_client.disconnect()
            except Exception:
                pass
        _work_clients = {}

elif LLM_PROVIDER == "codex":
    # OpenAI Codex CLI를 서브프로세스로 실행하는 실제 하네스(Claude Agent SDK의 OpenAI 버전).
    # -C로 지정한 작업 폴더 안에서만 파일을 쓰고(-s workspace-write), 승인 프롬프트 없이 자동 진행한다.
    CODEX_BIN = os.getenv("CODEX_BIN") or shutil.which("codex") or os.path.expanduser("~/.local/bin/codex")
    CODEX_MODEL = os.getenv("CODEX_MODEL", "gpt-5.6-luna")

    async def ask_llm(prompt, image_paths=None, cwd=None):
        work_dir = cwd or WORKSPACE_DIR
        full_prompt = SYSTEM_PROMPT + "\n\n---\n" + prompt
        output_file = f"/tmp/codex_last_{os.getpid()}_{id(prompt)}.txt"
        args = [
            CODEX_BIN, "exec",
            "-C", work_dir,
            "-s", "workspace-write",
            "--skip-git-repo-check",
            # 기본값(gpt-6-astra)은 토큰 소모가 너무 커서, 더 가벼운 레거시 모델로 고정한다
            # (2026-12-15). 토큰 소모가 완화된 더 큰 모델이 나오면 그때 다시 추가/전환.
            "--model", CODEX_MODEL,
            "-o", output_file,
        ]
        # 코덱스 CLI는 -i/--image로 이미지를 프롬프트에 직접 첨부하는 기능을 공식 지원한다
        # (하네스가 파일을 스스로 열어보게 맡기는 것보다 확실하게 모델이 바로 보게 하는 방법).
        # 주의: -i는 여러 값을 받는 옵션이라 뒤에 오는 프롬프트 텍스트까지 이미지 경로로
        # 삼켜버린다("Reading prompt from stdin..." 오류로 재현 확인됨) - 그래서 프롬프트를
        # 먼저 넣고 -i는 맨 뒤에 붙여야 한다.
        args.append(full_prompt)
        for path in (image_paths or []):
            args += ["-i", path]
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,  # 상속된 stdin을 프롬프트로 읽으려는 것 방지
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        result = None
        try:
            if os.path.exists(output_file):
                with open(output_file, encoding="utf-8") as f:
                    result = f.read().strip()
                os.remove(output_file)
        except OSError:
            pass
        if proc.returncode != 0 or not result:
            # 실패 시 CLI 원문(기동 배너 + 프롬프트 전문)을 답변으로 쓰지 않는다.
            return cli_error_summary(BOT_NAME, "codex", proc.returncode, stdout, stderr)
        return await extract_and_post_forum_markers(result, cwd=work_dir)

elif LLM_PROVIDER == "gemini":
    # Gemini CLI를 서브프로세스로 실행하는 실제 하네스(Claude Agent SDK/Codex CLI의 Gemini 버전).
    # cwd로 작업 폴더를 제한하고, 파일 수정은 자동 승인(auto_edit)한다.
    GEMINI_BIN = os.getenv("GEMINI_BIN") or shutil.which("gemini") or os.path.expanduser("~/.npm-global/bin/gemini")
    GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

    async def ask_llm(prompt, image_paths=None, cwd=None):
        # image_paths는 안 씀 - claude와 마찬가지로, 제미나이 CLI도 작업 폴더(cwd) 안 파일을
        # 스스로 읽는 도구가 있어서 프롬프트의 경로 안내만으로 이미지를 직접 열어볼 수 있다.
        work_dir = cwd or WORKSPACE_DIR
        full_prompt = SYSTEM_PROMPT + "\n\n---\n" + prompt
        proc = await asyncio.create_subprocess_exec(
            GEMINI_BIN, "-p", full_prompt,
            "--approval-mode", "auto_edit",
            "--skip-trust",  # 헤드리스 환경이라 대화형으로 폴더를 신뢰 승인해줄 사람이 없음
            # gemini-2.5-flash는 중단(deprecated)돼 Google AI Studio에서 더는 선택도 안 되고,
            # API 요청은 자동으로 gemini-3.5-flash-lite로 리다이렉트된다(2026-12 확인) - 문서 봇의
            # 반복된 503 "high demand" 에러가 이 리다이렉트 경유 트래픽 때문일 가능성이 있어
            # 권장 대체 모델로 직접 바꿔둔다.
            "--model", GEMINI_MODEL,
            cwd=work_dir,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        result = stdout.decode(errors="ignore").strip()
        if proc.returncode != 0 or not result:
            # codex와 동일 - stderr 원문에는 프롬프트 전문이 섞여 있어 그대로 노출하면 안 된다.
            return cli_error_summary(BOT_NAME, "gemini", proc.returncode, stdout, stderr)
        return await extract_and_post_forum_markers(result, cwd=work_dir)

else:
    raise ValueError(f"알 수 없는 LLM_PROVIDER: {LLM_PROVIDER}")


# ---------------------------------------------------------------- 프로젝트 작업 기록 (worklog.py)
# 프로젝트에 연결된 대화에서 봇이 답할 때마다 코드가 자동으로 기록한다(봇의 기억/다짐에 맡기지 않음).
# 기록 기준은 worklog.py 상단 설명 참고. 여기는 그걸 디스코드 흐름에 연결하는 접착 코드.

class TrackedTurn:
    """대화 한 번 = 한 턴. 시작 기록은 답하기 *전에* 남긴다 - 도중에 프로세스가 죽거나 재시작돼도
    '진행 중이었다'는 흔적이 남고, 다음 기동 때 '중단'으로 바뀌어 다음 대화의 프롬프트에 올라간다."""

    def __init__(self, project_name, where, request):
        self.project = project_name
        self.path = project_dir(project_name)
        self.started = time.time()
        self.before = worklog.snapshot(self.path)
        self.id = worklog.start_turn(self.path, BOT_NAME, where, request)

    def finish(self, status, reply, note=""):
        """턴을 닫고, 답장 끝에 붙일 기록 안내가 반영된 답장을 돌려준다.
        status: done / aborted / skip"""
        reply, closed_notes = apply_item_done(self.path, reply)
        changed = worklog.diff_snapshots(self.before, worklog.snapshot(self.path))
        forum = [system for ts, project, system in FORUM_POST_EVENTS
                 if ts >= self.started and project.lower() == self.project.lower()]
        decisions = [summary for ts, project, summary in DECISION_EVENTS
                     if ts >= self.started and project.lower() == self.project.lower()]
        worklog.end_turn(self.path, self.id, status, reply=reply, files=changed, forum=forum,
                          decisions=decisions, note=note)
        notices = list(closed_notes)
        if status == "aborted":
            notices.append(
                f"🗂️ 작업 #{self.id}을(를) '중단'으로 기록했어요"
                f"{' (바뀐 파일 ' + str(len(changed)) + '개)' if changed else ''} - "
                "\"이어서 해줘\"라고 하면 그 자리부터 이어서 할게요."
            )
        elif changed or forum or decisions:
            parts = []
            if changed:
                parts.append(f"파일 {len(changed)}개 변경")
            if forum:
                parts.append(f"포럼 {len(forum)}건")
            if decisions:
                parts.append(f"결정 {len(decisions)}건")
            notices.append(f"🗂️ 작업 #{self.id} 기록: {', '.join(parts)}")
        return (reply + "\n\n" + "\n".join(notices)).strip() if notices else reply


def apply_item_done(project_path, text):
    """답장의 [ITEM_DONE 번호] 마커로 중단 항목을 닫는다. 마커는 답장에서 지우고, 닫힌 결과는 눈에 보이게 돌려준다
    (없는 번호/이미 닫힌 번호는 조용히 넘기지 않고 알린다)."""
    ids = [int(m) for m in worklog.ITEM_DONE_RE.findall(text)]
    if not ids:
        return text, []
    turns = {t["id"]: t for t in worklog.load_turns(project_path)}
    notes = []
    for tid in ids:
        t = turns.get(tid)
        if t is None:
            notes.append(f"⚠️ 작업 #{tid}은(는) 기록에 없어요.")
        elif t["status"] != "aborted" or t["closed"]:
            notes.append(f"⚠️ 작업 #{tid}은(는) 열린 중단 항목이 아니에요.")
        else:
            worklog.close_item(project_path, tid, BOT_NAME)
            notes.append(f"✅ 중단됐던 작업 #{tid}을(를) 완료로 닫았어요.")
    return worklog.ITEM_DONE_RE.sub("", text).strip(), notes


# ---------------------------------------------------------------- 프로젝트 상태 요약 (STATUS.md)
# 마지막 활동 후 30분이 지나면(또는 기록이 15턴 쌓이면) 프로젝트 담당 봇이 새 기록을 STATUS.md에 반영한다.
# 기록 자체(turns.jsonl)는 누가 답하든 코드가 쓰고, 담당 봇은 이 요약만 맡는다 - 4개 봇이 동시에 요약하면
# 중복이기 때문. LLM 요약은 어긋날 수 있으니 원본은 turns.jsonl이고 STATUS.md는 그 위의 편의용이다.
SUMMARY_TICK = 300  # 초
_summary_task = None
_quota_task = None
_summary_running = set()
_summary_fail = {}  # 프로젝트 -> (연속 실패 수, 다시 시도해도 되는 monotonic 시각)


async def run_status_summary(project_name, force=False):
    """(성공 여부, 사람이 읽을 메시지)를 돌려준다. force면 새 기록이 없어도(예: 기록 도입 전 프로젝트)
    파일/포럼 목록과 기존 STATUS.md만으로 정리한다."""
    path = project_dir(project_name)
    if project_name in _summary_running:
        return False, "이미 정리 중이에요."
    _summary_running.add(project_name)
    try:
        batch = worklog.pending_turns(path)[:worklog.SUMMARY_BATCH]
        if not batch and not force:
            return False, "새로 반영할 기록이 없어요."
        try:
            await sync_project_forum(project_name)
        except Exception as e:
            print(f"[{BOT_NAME}] 포럼 동기화 실패(요약 전): {e}", flush=True)
        index_path = os.path.join(path, "forum", "_index.md")
        forum_index = ""
        if os.path.isfile(index_path):
            with open(index_path, encoding="utf-8") as f:
                forum_index = f.read()[:3000]
        decisions_path = os.path.join(path, "DECISIONS.md")
        decisions_text = ""
        if os.path.isfile(decisions_path):
            with open(decisions_path, encoding="utf-8") as f:
                decisions_text = f.read()[-3000:]  # append-only라 최신은 파일 끝쪽에 쌓임
        prompt = worklog.build_summary_prompt(project_name, path, batch, forum_index, decisions_text)
        text = await asyncio.wait_for(ask_llm(prompt, cwd=path), timeout=TASK_TIMEOUT)
        body = None if isinstance(text, FailedReply) else worklog.extract_status_doc(text)
        if body is None:
            print(f"[{BOT_NAME}] STATUS 요약 형식 불일치({project_name}): {str(text)[:300]!r}", flush=True)
            return False, "요약 결과가 형식에 맞지 않아 STATUS.md를 바꾸지 않았어요."
        worklog.write_status(path, body, project_name, BOT_NAME)
        if batch:
            worklog.mark_summarized(path, batch[-1]["id"])
        return True, f"STATUS.md를 갱신했어요 (반영한 기록 {len(batch)}건)."
    finally:
        _summary_running.discard(project_name)


async def status_summary_loop():
    """담당 프로젝트만 골라서, 요약 시점이 됐으면 정리한다. 실패하면 점점 길게 쉰다(구독 사용량 낭비 방지)."""
    await client.wait_until_ready()
    while True:
        try:
            for name in list_project_names():
                path = project_dir(name)
                if worklog.get_owner(path, is_dev_unlocked(path)) != BOT_NAME:
                    continue
                if time.monotonic() < _summary_fail.get(name, (0, 0))[1]:
                    continue
                if not worklog.summary_due(path):
                    continue
                ok, msg = await run_status_summary(name)
                print(f"[{BOT_NAME}] STATUS 요약({name}): {msg}", flush=True)
                if ok:
                    _summary_fail.pop(name, None)
                else:
                    n = _summary_fail.get(name, (0, 0))[0] + 1
                    _summary_fail[name] = (n, time.monotonic() + min(1800 * n, 6 * 3600))
        except Exception as e:
            # 이 루프는 디스코드 메시지 없이 백그라운드로 도는 유일한 ask_llm 호출 경로라, 여기서
            # 조용히 삼키면 터미널/디스코드 어디에도 신호가 안 남는다 - OAuth 만료 같은 일이 여기서
            # 터지면 누군가 직접 말을 걸어볼 때까지 아무도 모른다. 반드시 파일 로그로 남긴다.
            print(f"[{BOT_NAME}] STATUS 요약 루프 오류: {e}", flush=True)
            logger.exception(f"[{BOT_NAME}] STATUS 요약 루프 오류")
        await asyncio.sleep(SUMMARY_TICK)


# 슬래시 명령은 설계(architect) 역할 봇 하나가 등록한다(같은 명령을 여러 봇이 등록하지 않게).
if ROLE == "architect":

    @tree.command(name="종료", description="지금 진행 중인 봇들의 대화 흐름을 초기화합니다.", guild=discord.Object(id=GUILD_ID))
    async def reset_conversation(interaction: discord.Interaction):
        if LLM_PROVIDER == "claude":
            # 채널 기록 기반 리셋과 함께, /작업이 붙잡고 있던 이어지는 세션들도 같이 끊는다 -
            # 안 그러면 "대화는 초기화됐는데 /작업 세션은 예전 맥락을 계속 기억하는" 불일치가 생김.
            await reset_work_clients()
        await interaction.response.send_message(f"{RESET_MARKER} - {HUMAN}, 새로 말씀해주세요!")

    @tree.command(
        name="프로젝트생성",
        description="새 게임 프로젝트용 포럼 채널을 만듭니다(코어/콘텐츠/유틸리티 태그 포함).",
        guild=discord.Object(id=GUILD_ID),
    )
    @discord.app_commands.describe(이름="프로젝트 이름(포럼 채널 이름이 됩니다)")
    @discord.app_commands.default_permissions(manage_channels=True)
    async def create_project(interaction: discord.Interaction, 이름: str):
        await interaction.response.defer(thinking=True)
        if find_project_forum(이름) is not None:
            await interaction.followup.send(f"이미 '{이름}' 프로젝트 포럼이 있어요.")
            return
        try:
            tags = [discord.ForumTag(name=n) for n in PROJECT_TAG_NAMES]
            forum = await interaction.guild.create_forum(
                name=이름,
                available_tags=tags,
                reason=f"{interaction.user}가 /프로젝트생성으로 요청",
            )
            # 디스코드가 채널 이름의 영문자를 자동으로 소문자로 바꿀 수 있어서(예: "D" -> "d"),
            # 공유 폴더 이름은 사용자가 입력한 문자열이 아니라 실제로 생성된 채널 이름을 쓴다 -
            # 이래야 나중에 resolve_cwd(포럼 이름 기준)와 폴더가 항상 일치한다.
            project_dir(forum.name)
            await interaction.followup.send(
                f"프로젝트 포럼 '{forum.name}'을(를) 만들었어요 - "
                f"{', '.join(PROJECT_TAG_NAMES)} 태그도 등록했습니다."
            )
        except discord.Forbidden:
            await interaction.followup.send(
                f"⚠️ {BOT_NAME} 봇에게 '채널 관리' 권한이 없어서 포럼을 만들 수 없어요. 서버 설정에서 권한을 확인해주세요."
            )
        except Exception as e:
            await interaction.followup.send(f"⚠️ 오류: {e}")

    @tree.command(
        name="프로젝트목록",
        description="지금까지 만든 게임 프로젝트 포럼 목록을 보여줍니다.",
        guild=discord.Object(id=GUILD_ID),
    )
    async def list_projects(interaction: discord.Interaction):
        names = [ch.name for ch in interaction.guild.forums if _is_project_forum(ch)]
        if not names:
            await interaction.response.send_message("아직 만들어진 프로젝트가 없어요.")
        else:
            await interaction.response.send_message("현재 프로젝트 목록:\n" + "\n".join(f"- {n}" for n in names))

    @tree.command(
        name="프로젝트선택",
        description="이 채널에서 대화할 때 특정 프로젝트 폴더를 쓰도록 연결합니다(포럼 밖에서도 가능).",
        guild=discord.Object(id=GUILD_ID),
    )
    @discord.app_commands.describe(이름="연결할 프로젝트 이름")
    async def select_project(interaction: discord.Interaction, 이름: str):
        forum = find_project_forum(이름)
        if forum is None:
            await interaction.response.send_message(f"'{이름}' 프로젝트를 찾을 수 없어요 - /프로젝트목록으로 확인해보세요.")
            return
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message("이 명령은 일반 텍스트 채널에서만 쓸 수 있어요.")
            return
        # 토픽에는 사용자가 입력한 표기가 아니라 실제 포럼 채널 이름(forum.name)을 저장한다 -
        # 디스코드가 이름의 영문자를 소문자로 바꿀 수 있어서, resolve_cwd가 쓰는 폴더 이름과
        # 항상 일치시키기 위함.
        new_topic = (PROJECT_TOPIC_RE.sub("", channel.topic or "").strip() + f" [프로젝트:{forum.name}]").strip()
        try:
            await channel.edit(topic=new_topic)
            await interaction.response.send_message(
                f"이 채널은 이제 '{forum.name}' 프로젝트에 연결됐어요 - 여기서 대화하면 그 프로젝트 폴더를 씁니다."
            )
        except discord.Forbidden:
            await interaction.response.send_message("⚠️ 채널 관리 권한이 없어서 설정하지 못했어요.")

    @tree.command(
        name="프로젝트해제",
        description="이 채널의 프로젝트 연결을 해제합니다(개인 워크스페이스로 돌아감).",
        guild=discord.Object(id=GUILD_ID),
    )
    async def unlink_project(interaction: discord.Interaction):
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message("이 명령은 일반 텍스트 채널에서만 쓸 수 있어요.")
            return
        new_topic = PROJECT_TOPIC_RE.sub("", channel.topic or "").strip()
        try:
            await channel.edit(topic=new_topic or None)
            await interaction.response.send_message("이 채널의 프로젝트 연결을 해제했어요.")
        except discord.Forbidden:
            await interaction.response.send_message("⚠️ 채널 관리 권한이 없어서 설정하지 못했어요.")

    @tree.command(
        name="개발시작",
        description="기획(재미 근거+골조)이 충분하다고 판단되면 이 프로젝트의 실제 코드 개발을 승인합니다.",
        guild=discord.Object(id=GUILD_ID),
    )
    @discord.app_commands.describe(이름="개발을 승인할 프로젝트 이름", 강제="점검 결과와 무관하게 그냥 승인")
    async def start_development(interaction: discord.Interaction, 이름: str, 강제: bool = False):
        forum = find_project_forum(이름)
        if forum is None:
            await interaction.response.send_message(f"'{이름}' 프로젝트를 찾을 수 없어요 - /프로젝트목록으로 확인해보세요.")
            return
        await interaction.response.defer(thinking=True)
        try:
            await run_status_summary(forum.name, force=True)  # 판단 직전에 STATUS.md를 최신화
        except Exception as e:
            print(f"[{BOT_NAME}] /개발시작 전 STATUS 갱신 실패: {e}", flush=True)
        ready, detail = await assess_project_readiness(forum)
        if not ready and not 강제:
            await interaction.followup.send(
                f"⚠️ 아직 기획이 부족해 보여요.\n{detail}\n"
                f"그래도 지금 시작하려면 `/개발시작 이름:{forum.name} 강제:true`로 다시 실행해주세요."
            )
            return
        marker = os.path.join(project_dir(forum.name), DEV_UNLOCK_FILE)
        with open(marker, "w", encoding="utf-8") as f:
            f.write(
                f"승인자: {interaction.user} ({interaction.user.id})\n"
                f"시각: {datetime.datetime.now(KST).strftime('%Y-%m-%d %H:%M')}\n"
                f"강제: {강제}\n{detail}\n"
            )
        await interaction.followup.send(f"✅ '{forum.name}' 프로젝트 개발 착수를 승인했어요.\n{detail}")

    @tree.command(
        name="개발중지",
        description="이 프로젝트의 개발 착수 승인을 취소하고 다시 기획 단계로 되돌립니다.",
        guild=discord.Object(id=GUILD_ID),
    )
    @discord.app_commands.describe(이름="되돌릴 프로젝트 이름")
    async def stop_development(interaction: discord.Interaction, 이름: str):
        forum = find_project_forum(이름)
        if forum is None:
            await interaction.response.send_message(f"'{이름}' 프로젝트를 찾을 수 없어요 - /프로젝트목록으로 확인해보세요.")
            return
        marker = os.path.join(project_dir(forum.name), DEV_UNLOCK_FILE)
        if os.path.isfile(marker):
            os.remove(marker)
            await interaction.response.send_message(f"'{forum.name}' 프로젝트를 다시 기획 단계로 되돌렸어요.")
        else:
            await interaction.response.send_message(f"'{forum.name}' 프로젝트는 원래 기획 단계였어요.")

    @tree.command(
        name="서버점검",
        description="정기 점검(매일 오전 9시)과 별개로 서버 상태 점검을 지금 바로 실행합니다.",
        guild=discord.Object(id=GUILD_ID),
    )
    async def run_healthcheck(interaction: discord.Interaction):
        # 설계 봇 자신의 세션/토큰을 쓰지 않고, 완전히 별도의 claude CLI 프로세스(systemd
        # 서비스)를 트리거만 한다 - 점검 자체는 터미널 채널(TERMINAL_CHANNEL_ID)에 직접
        # 올라온다. 그래서 이 명령은 결과를 기다리지 않고 바로 응답한다.
        try:
            # --no-block: 점검이 끝날 때까지 기다리지 않지만, 유닛이 없으면 바로 실패를 돌려준다
            proc = await asyncio.create_subprocess_exec(
                "systemctl", "--user", "start", "--no-block", "ai-studio-healthcheck.service",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            if await proc.wait() != 0:
                await interaction.response.send_message(
                    "이 서버엔 점검 서비스(ai-studio-healthcheck)가 없어요 - 선택 기능이라 README의 '서버 점검'을 참고해 주세요."
                )
                return
            await interaction.response.send_message(
                "점검을 시작했어요 - 잠시 후 "
                + (f"<#{TERMINAL_CHANNEL_ID}>" if TERMINAL_CHANNEL_ID else "서비스 상태")
                + " 채널에 결과가 올라와요."
            )
        except Exception as e:
            await interaction.response.send_message(f"⚠️ 점검 시작 실패: {e}")

    if LLM_PROVIDER == "claude":

        @tree.command(
            name="작업",
            description=f"{BOT_NAME}에게 맥락이 계속 이어지는 세션으로 업무를 지시합니다 (/종료 전까지 기억 유지).",
            guild=discord.Object(id=GUILD_ID),
        )
        @discord.app_commands.describe(지시=f"{BOT_NAME}에게 시킬 작업 내용")
        async def work_order(interaction: discord.Interaction, 지시: str):
            await interaction.response.defer(thinking=True)
            work_dir = resolve_cwd(interaction.channel, WORKSPACE_DIR)

            async def run():
                images_before = snapshot_images(work_dir)
                forum_now = current_project_forum(interaction.channel)
                if forum_now:
                    try:
                        await sync_project_forum(forum_now.name)
                    except Exception as e:
                        print(f"[{BOT_NAME}] 포럼 동기화 실패: {e}", flush=True)
                turn = None
                if forum_now:
                    turn = TrackedTurn(forum_now.name, getattr(interaction.channel, "name", "?"), f"/작업 {지시}")
                status, note = "done", ""
                try:
                    work_client = await get_work_client(work_dir)
                    # 이어지는 세션이라 첫 프롬프트에만 넣으면 이후 상태(개발 승인, 중단 작업)가 갱신되지 않는다 -
                    # 매번 최신 프로젝트 정보를 앞에 붙인다(예전엔 /작업에는 개발 착수 게이트도 안 들어갔다).
                    project_context = build_project_context(interaction.channel)
                    await work_client.query((project_context + "\n\n" + 지시) if project_context else 지시)
                    texts = []
                    async for message in work_client.receive_response():
                        if isinstance(message, AssistantMessage):
                            for block in message.content:
                                if isinstance(block, TextBlock):
                                    texts.append(block.text)
                    reply = "".join(texts) or "(결과 텍스트 없음)"
                    reply = linkify_bot_mentions(reply)
                except asyncio.CancelledError:
                    # 바깥의 wait_for 타임아웃이 이 작업을 취소하는 경로 - 여기서 기록하지 않으면 턴이 '진행 중'으로 남는다
                    if turn:
                        turn.finish("aborted", "", f"시간 초과({TASK_TIMEOUT // 60}분)")
                    logger.error(f"[{BOT_NAME}] /작업 시간 초과 ({TASK_TIMEOUT // 60}분)")
                    raise
                except Exception as e:
                    _work_clients.pop(work_dir, None)  # 망가진 세션을 붙잡고 있지 않도록 다음 시도에 새로 연결
                    reply = f"⚠️ 오류: {e}"
                    status, note = "aborted", f"오류: {str(e)[:150]}"
                    logger.exception(f"[{BOT_NAME}] /작업 처리 중 예외 발생")
                if turn:
                    reply = turn.finish(status, reply, note)

                parts = split_for_discord(reply)

                images_after = snapshot_images(work_dir)
                new_images = [p for p, mtime in images_after.items() if images_before.get(p) != mtime]
                files = [discord.File(p) for p in new_images[:10]]
                # 디스코드 인터랙션의 followup 토큰은 15분 후 만료된다 - 작업이 그보다 오래
                # 걸리면 followup 대신 채널에 그냥 메시지로 보낸다(결과 자체는 반드시 전달).
                try:
                    await interaction.followup.send(parts[0], files=files)
                    for part in parts[1:]:
                        await interaction.followup.send(part)
                except discord.HTTPException:
                    channel = interaction.channel
                    await channel.send(parts[0], files=files)
                    for part in parts[1:]:
                        await channel.send(part)

            async with _work_lock:
                try:
                    # 실제 개발 작업(코드 여러 파일 짜기 등)은 몇 분씩 걸릴 수 있어 넉넉하게 잡는다.
                    # 그래도 상한을 두는 건, 만에 하나 하네스가 진짜로 멈춰버렸을 때 프로세스가
                    # 무한정 쌓이는 걸 막기 위한 최후의 안전장치일 뿐 - 정상 작업은 거의 걸릴 일이 없다.
                    await asyncio.wait_for(run(), timeout=TASK_TIMEOUT)
                except asyncio.TimeoutError:
                    reply = f"⚠️ 작업이 너무 오래 걸려서 중단했어요 ({TASK_TIMEOUT // 60}분 초과)."
                    try:
                        await interaction.followup.send(reply)
                    except discord.HTTPException:
                        await interaction.channel.send(reply)


QUOTA_STATUS_INTERVAL = 300  # 초


async def quota_status_loop():
    """한도 사용량을 봇 상태 표시줄(프로필의 짧은 문구)에 보여 준다. 읽을 값이 없는 엔진은 건드리지 않는다."""
    last = None
    while True:
        try:
            text = quota_status.status_for(LLM_PROVIDER, ROLE, os.getenv("CODEX_HOME"))
            if text and text != last:
                await client.change_presence(activity=discord.CustomActivity(name=text))
                last = text
        except Exception as e:  # 상태 표시 실패가 봇 동작에 영향을 주면 안 된다
            print(f"[{BOT_NAME}] 한도 상태 갱신 실패: {e}", flush=True)
        await asyncio.sleep(QUOTA_STATUS_INTERVAL)


@client.event
async def on_ready():
    global SYSTEM_PROMPT
    guild = client.get_guild(GUILD_ID)
    if guild:
        for member in guild.members:
            # 운영 봇은 2026-12-08부로 AI 페르소나가 아니라 일반 코드로 돌아가는 git 전용 봇이 됐다 -
            # 다른 AI들의 "대화 상대 AI 목록"(world_context)에 안 끼도록 여기서 제외한다.
            if member.bot and member.id != client.user.id and member.display_name != OPS_NAME:
                BOT_MENTION_MAP[member.display_name] = member.id
    SYSTEM_PROMPT = build_system_prompt()  # 다른 봇 목록이 이제 채워졌으니 세계관 설명을 다시 만든다
    if ROLE == "architect":
        await tree.sync(guild=discord.Object(id=GUILD_ID))
    # 재시작 전에 답하다 끊긴 내 턴은 '중단'으로 바꿔서 다음 대화가 이어받게 한다.
    if os.path.isdir(PROJECTS_DIR):
        for name in os.listdir(PROJECTS_DIR):
            n = worklog.sweep_stale(os.path.join(PROJECTS_DIR, name), BOT_NAME)
            if n:
                print(f"[{BOT_NAME}] '{name}'에서 끊긴 작업 {n}건을 중단으로 기록", flush=True)
    global _summary_task, _grant_task, _quota_task
    if _summary_task is None:  # on_ready는 재연결 때마다 다시 불릴 수 있다
        _quota_task = asyncio.create_task(quota_status_loop())
        _summary_task = asyncio.create_task(status_summary_loop())
    if _grant_task is None and BOT_NAME in conductor.SPEAKERS:
        _grant_task = asyncio.create_task(grant_loop())
    print(f"[{BOT_NAME}] 로그인됨: {client.user} (서버: {GUILD_ID}) - 알고 있는 다른 봇: {BOT_MENTION_MAP}", flush=True)


# 운영 봇은 2026-12-08부로 이 공유 bot.py(Claude SDK 페르소나)에서 분리돼 rio_bot.py(일반
# 코드, git 전용)로 옮겨갔다 - 설계 봇과 Claude 구독 리프레시 토큰을 공유하다 반복된 OAuth
# 경합 장애 때문. "새 봇 추가됨" 감사 로그 알림도 rio_bot.py 쪽으로 같이 옮겨졌다.


def split_for_discord(text, limit=1850, max_parts=5):
    """디스코드 2000자 제한 때문에 긴 답변을 잘라버리는 대신, 여러 개의 메시지로 나눈다.
    문단 -> 줄 -> 공백 순으로 자연스러운 경계를 찾아 자르고, 코드블록이 중간에서
    끊기면 앞뒤로 ```를 보정해 서식이 깨지지 않게 한다."""
    text = text.rstrip()
    if len(text) <= limit:
        return [text]

    chunks, rest = [], text
    while rest and len(chunks) < max_parts:
        if len(rest) <= limit:
            chunks.append(rest)
            rest = ""
            break
        window = rest[:limit]
        cut = -1
        for sep in ("\n\n", "\n", " "):
            cut = window.rfind(sep)
            if cut >= limit // 2:
                break
        if cut < limit // 2:
            cut = limit
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()

    if rest:  # max_parts를 넘어설 만큼 길면 마지막 조각에만 생략 표시
        chunks[-1] = chunks[-1][: limit - 40].rstrip() + "\n...(길이 제한으로 생략됨)"

    # 코드블록(```)이 조각 경계에서 열린 채 끝나면 닫고, 다음 조각을 다시 열어준다
    fence = ""
    for i, chunk in enumerate(chunks):
        chunk = fence + chunk
        opens = re.findall(r"^```[^\n]*", chunk, flags=re.M)
        if len(opens) % 2 == 1:
            fence = opens[-1] + "\n"
            chunk = chunk + "\n```"
        else:
            fence = ""
        chunks[i] = chunk
    return [c for c in chunks if c.strip()]


def linkify_bot_mentions(text):
    """LLM이 만든 "@기획 봇"/"@기획 봇" 같은 일반 텍스트를 실제 디스코드 멘션(<@ID>)으로
    바꿔서, 답장이 진짜 핑으로 동작하고(알림 감) 상대 봇의 on_message도 인식할 수 있게 한다."""
    for name, uid in BOT_MENTION_MAP.items():
        text = re.sub(rf"@{re.escape(name)}(짱)?", f"<@{uid}>", text)
    # 안전장치: "@" 없이 이름으로 직접 부르는 경우("설계 봇, ~")도 실제 멘션 처리.
    # 문장 맨 앞뿐 아니라 메시지 중간(문장 끝 뒤)에서 불러도 잡히게, 직전이 문자열 시작이거나
    # 공백/문장부호인 경우로 범위를 넓힌다("...생각해요. 설계 봇, 너는~" 같은 경우도 인식).
    for name, uid in BOT_MENTION_MAP.items():
        text = re.sub(rf"(?:^|(?<=[\s.!?]))({re.escape(name)}(?:짱)?),", f"<@{uid}>,", text)
    return text


# 실제 개발 작업은 몇 분씩 걸릴 수 있어 사실상 "타임아웃 없음"에 가깝게 넉넉히 잡는다.
# 0(무제한)이 아니라 큰 값을 두는 이유는, 하네스가 진짜로 멈춰버렸을 때 프로세스가 무한정
# 쌓이는 것만은 막기 위한 최후의 안전장치 - 정상적인 작업은 거의 걸릴 일이 없다.
TASK_TIMEOUT = 1800  # 30분

MAX_BOT_CHAIN = 8


async def bot_chain_length(message):
    """message 자신부터 거슬러 올라가며, 사람 메시지가 나오기 전까지 연속된 봇 메시지가
    몇 개인지 센다(자기 자신 포함) - 별도 저장소 없이 채널 기록만으로 무한 루프를 막는다."""
    count = 1
    async for msg in message.channel.history(limit=MAX_BOT_CHAIN + 5, before=message):
        if msg.content.startswith(RESET_MARKER):
            break
        if msg.author.bot:
            count += 1
        else:
            break
    return count


HISTORY_LIMIT = 10


async def fetch_recent_context(channel, before_message):
    """이 채널의 최근 대화(사람+봇 발언 전부)를 시간순으로 모아 문자열로 만든다.
    디스코드 자체가 이미 대화 기록을 갖고 있으니 별도 저장소 없이 그때그때 읽어온다."""
    lines = []
    async for msg in channel.history(limit=HISTORY_LIMIT, before=before_message):
        text = msg.content.strip()
        if text.startswith(RESET_MARKER):
            break
        if text:
            lines.append(f"{msg.author.display_name}: {text}")
    lines.reverse()
    return "\n".join(lines)


IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


def snapshot_images(workspace_dir):
    """작업 폴더(하위 폴더 포함) 안의 이미지 파일들을 {경로: 수정시각}으로 스냅샷한다.
    호출 전/후를 비교해서 "이번 요청 중에 새로 생기거나 바뀐 이미지"만 골라내는 데 쓴다."""
    if not workspace_dir or not os.path.isdir(workspace_dir):
        return {}
    snap = {}
    for root, _, files in os.walk(workspace_dir):
        for name in files:
            if os.path.splitext(name)[1].lower() in IMAGE_EXTS:
                path = os.path.join(root, name)
                try:
                    snap[path] = os.path.getmtime(path)
                except OSError:
                    pass
    return snap


async def save_incoming_attachments(message, workspace_dir):
    """사용자가 메시지에 첨부한 파일(이미지뿐 아니라 txt/md 등 문서도 전부)을 작업 폴더 안
    inputs/ 폴더에 저장한다 - 하네스가 직접 열어보거나(또는 코덱스의 -i 옵션으로 이미지를)
    참고할 수 있게 하기 위함. 디스코드는 너무 긴 텍스트를 자동으로 message.txt 첨부파일로
    바꾸는데, 예전엔 이미지 확장자만 저장해서 이런 텍스트 첨부가 조용히 무시되고 있었다."""
    if not workspace_dir or not message.attachments:
        return []
    inbox_dir = os.path.join(workspace_dir, "inputs")
    os.makedirs(inbox_dir, exist_ok=True)
    saved = []
    for att in message.attachments:
        dest = os.path.join(inbox_dir, f"{message.id}_{att.filename}")
        try:
            await att.save(dest)
            saved.append(dest)
        except discord.HTTPException:
            pass
    return saved


# 멘션 없이도 모든 사람 메시지에 답하는 채널(쉼표로 여러 개) - 봇별 .env에만 넣는다.
# 예: 기획 봇은 #일반에서 그냥 말해도 대화가 되게 함.
AUTO_REPLY_CHANNEL_IDS = {
    int(x) for x in os.getenv("AUTO_REPLY_CHANNEL_IDS", "").replace(" ", "").split(",") if x
}
# 자동응답 모드에서 "이건 내가 답할 말이 아니다"라고 판단하면 이 한 단어만 출력 -> 아무것도 안 보냄.
SKIP_TOKEN = "[SKIP]"
AUTO_REPLY_NOTE = (
    f"[안내] 이 메시지는 멘션 없이 온 일반 대화다. {HUMAN}이 다른 봇"
    f"({'·'.join(studio_config.name(r) for r in studio_config.active_roles() if studio_config.name(r) != BOT_NAME)})에게 하는 말이거나, "
    f"네가 답할 필요가 없는 혼잣말·잡담이면 다른 말 없이 정확히 {SKIP_TOKEN} 한 단어만 출력해라. "
    "그 외에는 평소처럼 자연스럽게 답해라."
)


def should_auto_reply(message):
    """멘션이 없어도 답해야 하는 메시지인지. 봇끼리 서로 끝없이 반응하거나, 사용자가 다른 봇을
    부른 대화에 끼어들어 두 봇이 같이 답하는 일이 없도록 조건을 좁게 잡는다."""
    if message.channel.id not in AUTO_REPLY_CHANNEL_IDS:
        return False
    if message.author.bot:
        return False  # 봇 메시지에는 멘션됐을 때만 반응(기존 방식) - 자동응답이 봇끼리 루프 도는 것 방지
    if message.type not in (discord.MessageType.default, discord.MessageType.reply):
        return False
    if any(m.bot for m in message.mentions):
        return False  # 다른 봇을 부른 메시지는 그 봇의 몫
    if any(r.is_bot_managed() for r in message.role_mentions):
        # 관리자는 멘션 불가인 봇 전용 역할(@설계 봇 역할)도 자동완성에서 고를 수 있다 - 봇 사용자
        # 대신 그걸 골라도 "그 봇을 부른 것"이므로 똑같이 끼어들지 않는다.
        return False
    ref = message.reference.resolved if message.reference else None
    if isinstance(ref, discord.Message) and ref.author.bot and ref.author.id != client.user.id:
        return False  # 다른 봇의 메시지에 답장한 것도 그 봇에게 한 말
    return True


@client.event
async def on_message(message):
    if message.author.id == client.user.id:
        return  # 자기 자신에게는 절대 답하지 않음(가장 기본적인 무한 루프 방지)
    if message.guild is None or message.guild.id != GUILD_ID:
        return
    if message.channel.id in HUMAN_ONLY_CHANNEL_IDS or getattr(message.channel, "parent_id", None) in HUMAN_ONLY_CHANNEL_IDS:
        return  # 사람 전용 채널(#잡담): 멘션을 받아도 AI는 답하지 않는다
    if conductor.is_conducted(message.channel, CONDUCTED_CHANNEL_IDS):
        # 진행자 채널(#기획)과 프로젝트 포럼 스레드: 메시지에 직접 반응하지 않고,
        # 진행자가 준 발언권으로만 말한다(grant_loop)
        return
    auto_mode = False
    if client.user not in message.mentions:
        if not should_auto_reply(message):
            return
        auto_mode = True

    if message.author.bot:
        chain_length = await bot_chain_length(message)
        if chain_length > MAX_BOT_CHAIN:
            print(f"[{BOT_NAME}] 봇끼리 대화가 {MAX_BOT_CHAIN}회를 넘어서 응답을 멈춥니다.", flush=True)
            return

    # 사람이 두 봇을 동시에 멘션한 경우, 완전히 동시에 답하면 서로의 답을 못 보고
    # 각자 따로 대답하게 된다. REPLY_DELAY가 있는 쪽(기획 봇)이 살짝 늦게 시작해서,
    # 먼저 답하는 쪽(설계 봇)의 메시지가 이미 채널에 올라온 뒤에 맥락을 읽게 한다.
    other_bot_ids = set(BOT_MENTION_MAP.values())
    if REPLY_DELAY and any(m.id in other_bot_ids for m in message.mentions):
        await asyncio.sleep(REPLY_DELAY)

    await respond(message, auto_mode=auto_mode)


async def respond(message, auto_mode=False, conductor_note=None, still_valid=None, state_paths=None):
    """message에 이어서 답을 만들고 올린다. on_message(멘션·자동응답)와 진행자 발언권(handle_grant)이
    같이 쓴다. conductor_note가 있으면 진행자 안내를 프롬프트에 넣고, 답 끝의 [다음: ...] 줄을 떼어
    돌려준다. still_valid()가 False면(사용자가 끼어들어 라운드가 끝남) 답을 올리지 않는다.

    돌려주는 값: {"sent": 올린 첫 메시지 or None, "status": "done"|"aborted"|..., "next": (이름, 이유)}
    """
    # 프로젝트 포럼의 스레드 안에서 말하고 있으면 그 프로젝트 공유 폴더가, 아니면 개인
    # 워크스페이스가 작업 폴더가 된다(resolve_cwd 참고) - 명령어로 매번 지정할 필요 없음.
    work_dir = resolve_cwd(message.channel, WORKSPACE_DIR)

    prompt = message.content.replace(f"<@{client.user.id}>", "").strip()

    attachment_paths = await save_incoming_attachments(message, work_dir)
    if not prompt and not attachment_paths:
        return None

    # 코덱스의 -i 옵션은 이미지 전용이라, 첨부파일 중 이미지만 따로 골라서 넘긴다.
    # (텍스트/문서 첨부는 -i로 못 넘기지만, 프롬프트에 경로를 적어주면 하네스가 직접 읽는다.)
    image_attachment_paths = [p for p in attachment_paths if os.path.splitext(p)[1].lower() in IMAGE_EXTS]

    images_before = snapshot_images(work_dir)

    async with message.channel.typing():
        forum_now = current_project_forum(message.channel)
        if forum_now:
            try:
                await sync_project_forum(forum_now.name)
            except Exception as e:  # 동기화 실패가 답장 자체를 막으면 안 된다
                print(f"[{BOT_NAME}] 포럼 동기화 실패: {e}", flush=True)
        history = await fetch_recent_context(message.channel, message)
        current_line =f"{message.author.display_name}: {prompt}" if prompt else f"{message.author.display_name}: (파일 첨부)"
        if attachment_paths:
            rel_paths = ", ".join(os.path.relpath(p, work_dir) for p in attachment_paths)
            current_line += (
                f"\n[사용자가 첨부한 파일 경로 (작업 폴더 기준) - "
                f"먼저 이 파일을 직접 열어서 내용을 확인한 뒤 작업하세요]: {rel_paths}"
            )
        full_prompt = (
            f"[최근 대화 기록]\n{history}\n\n[방금 온 메시지]\n{current_line}"
            if history else current_line
        )
        project_context = build_project_context(message.channel)
        if project_context:
            full_prompt = project_context + "\n\n" + full_prompt
        if auto_mode:
            full_prompt = AUTO_REPLY_NOTE + "\n\n" + full_prompt
        if conductor_note:
            full_prompt = conductor_note + "\n\n" + full_prompt
        # 프로젝트에 연결된 대화면 이 턴을 작업 기록에 남긴다(답하기 전에 시작 기록부터).
        turn = None
        if forum_now:
            turn = TrackedTurn(
                forum_now.name, getattr(message.channel, "name", "?"),
                f"{message.author.display_name}: {prompt or '(파일 첨부)'}",
            )
        status, note = "done", ""
        try:
            reply = await asyncio.wait_for(
                ask_llm(full_prompt, image_paths=image_attachment_paths, cwd=work_dir), timeout=TASK_TIMEOUT
            )
            if isinstance(reply, FailedReply):
                status, note = "aborted", "하네스 실패: " + str(reply)[:150]
            reply = linkify_bot_mentions(reply)
        except asyncio.TimeoutError:
            reply = f"⚠️ 작업이 너무 오래 걸려서 중단했어요 ({TASK_TIMEOUT // 60}분 초과)."
            status, note = "aborted", f"시간 초과({TASK_TIMEOUT // 60}분)"
            logger.error(f"[{BOT_NAME}] 작업 시간 초과 ({TASK_TIMEOUT // 60}분)")
        except Exception as e:
            # Claude SDK(인프로세스 하네스)는 _cli_error_text를 거치지 않아서 여기서 안 잡으면
            # 파일 로그에 전혀 안 남는다 - 2026-12-01 OAuth 갱신 실패가 journald 리텐션 공백과
            # 겹쳐서 원인 파악이 늦어졌던 일 이후 추가. logger.exception으로 전체 트레이스백까지 남긴다.
            reply = f"⚠️ 오류: {e}"
            status, note = "aborted", f"오류: {str(e)[:150]}"
            logger.exception(f"[{BOT_NAME}] on_message 처리 중 예외 발생")

    # 자동응답(멘션 없는 메시지)에서 "내가 답할 말이 아니다"라고 판단했으면 조용히 넘어간다.
    # 멘션으로 불린 경우엔 절대 건너뛰지 않는다(auto_mode일 때만 적용).
    if auto_mode and status == "done" and reply.strip() == SKIP_TOKEN:
        if turn:
            turn.finish("skip", "")
        return None
    next_info = (None, None)
    if conductor_note is not None:
        # [다음: 이름 | 이유] 줄은 진행자만 읽는다 - 사람에게 보이는 본문에서는 뗀다
        reply, nxt, why = conductor.parse_footer(reply)
        next_info = (nxt, why)
        if not reply:
            reply = "(할 말 없음)"
    if turn:
        reply = turn.finish(status, reply, note)
    if still_valid is not None and not still_valid():
        print(f"[{BOT_NAME}] 라운드가 이미 끝나서(사람이 끼어듦) 답을 올리지 않음", flush=True)
        return {"sent": None, "status": status, "next": next_info}
    if state_paths and status == "done":
        # 공유 상태 표시([확정: ...] 등)를 반영하고 본문에서는 지운다. 버려지는 답의 표시는 반영하지
        # 않도록 still_valid 확인 뒤에 한다.
        try:
            reply, changes = shared_state.update(state_paths[0], state_paths[1], reply, BOT_NAME)
            summary = shared_state.change_summary(changes)
            if summary:
                reply = f"{reply}\n\n{summary}"
        except Exception:
            logger.exception(f"[{BOT_NAME}] 공유 상태 갱신 실패")

    # 디스코드 메시지 길이 제한(2000자)에 걸리는 긴 답변은 잘라내지 않고 여러 번 나눠 보낸다
    parts = split_for_discord(reply)

    # 이번 요청 중에 작업 폴더에 새로 생기거나 바뀐 이미지가 있으면 디스코드 첨부파일로 같이 보낸다
    # (안 그러면 이미지 생성 결과가 폴더 안에만 남고 디스코드엔 절대 안 보이게 됨).
    images_after = snapshot_images(work_dir)
    new_images = [p for p, mtime in images_after.items() if images_before.get(p) != mtime]
    files = [discord.File(p) for p in new_images[:10]]

    # mention_author=False: 디스코드 reply 기능이 본문 내용과 무관하게 답장 대상을 자동으로
    # 멘션 처리해버려서, 텍스트에 "@상대"를 안 넣어도 상대 봇이 계속 재호출되는 버그가 있었다.
    # 이제 진짜 멘션은 linkify_bot_mentions가 만든 것만 유효하다.
    sent = await message.reply(parts[0], mention_author=False, files=files)
    for part in parts[1:]:
        await message.channel.send(part)
    return {"sent": sent, "status": status, "next": next_info}


# ---- 진행자 발언권 ----
# 채널 성격은 discord_layout.py 선언에서 가져온다(사람 전용 / 진행자 채널).
HUMAN_ONLY_CHANNEL_IDS = discord_layout.channel_ids("human_only")
CONDUCTED_CHANNEL_IDS = discord_layout.channel_ids("conducted")
GRANT_POLL_SECONDS = 1.5
_grant_task = None


async def grant_loop():
    """진행자(운영 봇)가 DB에 써 둔 내 앞으로 온 발언권을 가져가서 말한다. 한 번에 한 턴씩."""
    while True:
        try:
            g = await asyncio.to_thread(conductor.claim_grant, BOT_NAME)
            if g:
                await handle_grant(g)
        except Exception:
            logger.exception(f"[{BOT_NAME}] 발언권 루프 오류")
        await asyncio.sleep(GRANT_POLL_SECONDS)


async def handle_grant(g):
    ok, reply_id, nxt, why = False, None, None, None
    try:
        channel = client.get_channel(g["channel_id"]) or await client.fetch_channel(g["channel_id"])
        trigger = await channel.fetch_message(g["trigger_message_id"])
        paths = shared_state.paths_for_channel(channel)
        state = shared_state.load(paths[0])
        note = "\n".join([conductor.grant_note(g, g["budget"], BOT_NAME), shared_state.grant_rules(), "",
                           shared_state.prompt_block(state)])
        res = await respond(trigger, conductor_note=note, still_valid=lambda: conductor.turn_active(g["id"]),
                            state_paths=paths)
        if res:
            ok = res["status"] == "done"
            reply_id = res["sent"].id if res["sent"] else None
            nxt, why = res["next"]
    except Exception:
        logger.exception(f"[{BOT_NAME}] 발언권 처리 오류 (turn {g['id']})")
    finally:
        # 라운드가 이미 끊겼으면(취소) finish_turn은 아무것도 바꾸지 않는다
        conductor.finish_turn(g["id"], ok, reply_id, nxt, why)


# import만 했을 때는 실행하지 않는다 - CI/테스트가 토큰 없이 "import bot"으로 부팅 가능 여부
# (모듈 누락·import 오류)를 검사할 수 있게 하기 위해서(2026-12-18, stage1_notes.py 누락 사고).
if __name__ == "__main__":
    try:
        client.run(TOKEN)
    except discord.LoginFailure as e:
        # 디스코드 토큰 자체가 잘못됐거나 무효화된 경우 - 예전엔 print()로만 남아서 journald가
        # 비면 그대로 증발했다. 재시작해도 똑같이 실패할 상황(RestartSec=5로 무한 재시도)이니
        # 서버 로그 대신 파일에도 뚜렷하게 남겨서, 다음에 같은 일이 생기면 바로 찾을 수 있게 한다.
        logger.error(f"[{BOT_NAME}] 디스코드 로그인 실패 - 토큰을 확인하세요: {e}")
        raise
