"""운영 봇 - git 관리 전용 봇.

예전엔 Claude Agent SDK로 돌아가는 AI 페르소나였지만, 설계 봇과 Claude 구독(리프레시 토큰)을
공유하다 보니 토큰 경합으로 몇 번이나 "OAuth session expired" 장애를 반복했다(2026-11-02,
2026-12-01, 2026-12-08). 운영 봇이 실제로 하던 일은 git status/add/commit/log/diff/show/branch
같은 결정적 명령 몇 개뿐이라 AI가 필요 없었다 - 그래서 아예 LLM 의존을 끊고, 슬래시 커맨드가
그대로 git 명령을 실행하는 일반 코드로 바꿨다. 커밋 메시지 자동 생성 같은 건 없어지고,
요청하는 사람이 메시지를 직접 넣어야 한다.
"""

import asyncio
import os
from logging.handlers import RotatingFileHandler
import logging

import discord
from dotenv import load_dotenv

import conductor
import discord_layout
import studio_config
import studio_events
import studio_publisher

load_dotenv()

BOT_NAME = studio_config.name("ops")
TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = int(os.getenv("GUILD_ID"))
# git 알림 채널: 레이아웃 적용 결과 표의 #git, 없으면 예전 설치의 .env 값
GIT_CHANNEL_ID = discord_layout.channel_id("git") or int(os.getenv("GIT_CHANNEL_ID") or 0)

REPO_DIR = os.path.dirname(os.path.abspath(__file__))

_LOG_DIR = os.path.join(REPO_DIR, "logs")
os.makedirs(_LOG_DIR, exist_ok=True)
logger = logging.getLogger(BOT_NAME)
logger.setLevel(logging.INFO)
_file_handler = RotatingFileHandler(
    os.path.join(_LOG_DIR, f"{BOT_NAME}.log"), maxBytes=5_000_000, backupCount=5, encoding="utf-8"
)
_file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
logger.addHandler(_file_handler)
# ERROR 이상은 #이상-징후에도 보이도록 이벤트로 남긴다(publisher 로거 포함)
_event_handler = studio_events.EventLogHandler(source=BOT_NAME)
logger.addHandler(_event_handler)
logging.getLogger("studio_publisher").addHandler(_file_handler)
logging.getLogger("studio_publisher").addHandler(_event_handler)

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

client = discord.Client(intents=intents)
tree = discord.app_commands.CommandTree(client)


async def run_git(*args):
    """git 명령을 REPO_DIR에서 실행하고 (성공여부, 출력)을 돌려준다."""
    proc = await asyncio.create_subprocess_exec(
        "git", *args, cwd=REPO_DIR,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await proc.communicate()
    return proc.returncode == 0, out.decode("utf-8", errors="replace").strip()


def format_output(text, limit=1900):
    text = text or "(출력 없음)"
    if len(text) > limit:
        text = text[:limit] + "\n...(생략)"
    return f"```\n{text}\n```"


@tree.command(name="git상태", description="git status", guild=discord.Object(id=GUILD_ID))
async def git_status(interaction: discord.Interaction):
    await interaction.response.defer()
    _, out = await run_git("status")
    await interaction.followup.send(format_output(out))


@tree.command(name="git추가", description="git add (기본: 전체)", guild=discord.Object(id=GUILD_ID))
@discord.app_commands.describe(파일="add할 경로 (비우면 전체 -A)")
async def git_add(interaction: discord.Interaction, 파일: str = "-A"):
    await interaction.response.defer()
    ok, out = await run_git("add", 파일)
    prefix = "✅ " if ok else "⚠️ "
    await interaction.followup.send(prefix + format_output(out or f"add {파일} 완료"))


@tree.command(name="커밋", description="git add + commit", guild=discord.Object(id=GUILD_ID))
@discord.app_commands.describe(메시지="커밋 메시지", 파일="add할 경로 (비우면 전체 -A)")
async def git_commit(interaction: discord.Interaction, 메시지: str, 파일: str = "-A"):
    await interaction.response.defer()
    await run_git("add", 파일)
    ok, out = await run_git("commit", "-m", 메시지)
    prefix = "✅ 커밋 완료\n" if ok else "⚠️ 커밋 실패\n"
    await interaction.followup.send(prefix + format_output(out))
    logger.info(f"/커밋 {'성공' if ok else '실패'}: {메시지}")


@tree.command(name="git로그", description="최근 커밋 로그", guild=discord.Object(id=GUILD_ID))
@discord.app_commands.describe(개수="보여줄 커밋 개수 (기본 10)")
async def git_log(interaction: discord.Interaction, 개수: int = 10):
    await interaction.response.defer()
    _, out = await run_git("log", f"-{max(1, min(개수, 50))}", "--oneline")
    await interaction.followup.send(format_output(out))


@tree.command(name="git차이", description="git diff", guild=discord.Object(id=GUILD_ID))
@discord.app_commands.describe(대상="diff 대상 (파일/커밋, 비우면 작업트리 전체)")
async def git_diff(interaction: discord.Interaction, 대상: str = ""):
    await interaction.response.defer()
    args = ["diff"] + ([대상] if 대상 else [])
    _, out = await run_git(*args)
    await interaction.followup.send(format_output(out))


@tree.command(name="git확인", description="git show (특정 커밋 내용)", guild=discord.Object(id=GUILD_ID))
@discord.app_commands.describe(커밋="커밋 해시 (기본 HEAD)")
async def git_show(interaction: discord.Interaction, 커밋: str = "HEAD"):
    await interaction.response.defer()
    _, out = await run_git("show", 커밋)
    await interaction.followup.send(format_output(out))


@tree.command(name="git브랜치", description="git branch -a", guild=discord.Object(id=GUILD_ID))
async def git_branch(interaction: discord.Interaction):
    await interaction.response.defer()
    _, out = await run_git("branch", "-a")
    await interaction.followup.send(format_output(out))


@tree.command(name="푸시", description="git push 후 CI 결과까지 git 채널에 알림", guild=discord.Object(id=GUILD_ID))
@discord.app_commands.describe(대상="push 대상 (기본: origin main)")
async def git_push(interaction: discord.Interaction, 대상: str = "origin main"):
    await interaction.response.defer()
    hook = os.path.join(REPO_DIR, ".git-hooks", "git_push_notify.sh")
    proc = await asyncio.create_subprocess_exec(
        "bash", hook, *대상.split(),
        cwd=REPO_DIR, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
    except asyncio.TimeoutError:
        # push 자체는 보통 몇 초면 끝난다 - push가 끝나면 hook이 백그라운드에서 CI를
        # 기다리는 동안(최대 몇 분) 여기서 더 묶여 있을 필요는 없다.
        await interaction.followup.send(
            f"push 시작했어요 - 완료/CI 결과는 <#{GIT_CHANNEL_ID}>에 올라와요."
        )
        return
    ok = proc.returncode == 0
    prefix = "✅ push 완료\n" if ok else "⚠️ push 실패\n"
    await interaction.followup.send(prefix + format_output(out.decode("utf-8", errors="replace")))
    logger.info(f"/푸시 {'성공' if ok else '실패'}: {대상}")


# 서버 설정 변경(채널·역할·봇 추가 등)은 디스코드에 직접 쓰지 않고 audit 이벤트로 남긴다.
# publisher가 #감사-로그로 보여 준다. 예전엔 봇 추가만 #git에 직접 올렸다.
# 이 이벤트를 받으려면 운영 봇에게 "감사 로그 보기" 권한이 필요하다.
AUDIT_NOTICE = {
    discord.AuditLogAction.bot_add, discord.AuditLogAction.role_create, discord.AuditLogAction.role_update,
    discord.AuditLogAction.role_delete, discord.AuditLogAction.member_role_update, discord.AuditLogAction.kick,
    discord.AuditLogAction.ban, discord.AuditLogAction.guild_update,
}
AUDIT_INFO = {
    discord.AuditLogAction.channel_create, discord.AuditLogAction.channel_update,
    discord.AuditLogAction.channel_delete, discord.AuditLogAction.webhook_create,
    discord.AuditLogAction.integration_create,
}


@client.event
async def on_audit_log_entry_create(entry):
    if entry.action not in AUDIT_NOTICE and entry.action not in AUDIT_INFO:
        return
    target = (getattr(entry.target, "name", None) or getattr(entry.target, "mention", None)
              or str(entry.target_id))
    actor = entry.user.name if entry.user else "알 수 없음"
    reason = f" (사유: {entry.reason})" if entry.reason else ""
    studio_events.emit(
        f"audit.{entry.action.name}", f"{actor} → {entry.action.name} · {target}{reason}",
        source="디스코드", severity="notice" if entry.action in AUDIT_NOTICE else "info",
    )


publisher = studio_publisher.Publisher(client, GUILD_ID)

# ---- 진행자 (#기획) ----
CONDUCTED_CHANNEL_IDS = discord_layout.channel_ids("conducted")
CONDUCTOR_STEP_SECONDS = 1.0
_conductor_task = None
END_NOTICE = {
    "failed": "⚠️ {speaker}의 답이 실패해서 이번 라운드를 멈췄어요. 다시 말씀해 주시면 새 라운드로 시작해요.",
    "invalid_next": None, "same_speaker": None, "budget": None, "handoff": None,
}


def _mentioned_speakers(message):
    names = [m.display_name for m in message.mentions if m.bot]
    names += [r.name for r in message.role_mentions if r.is_bot_managed()]
    return names


@client.event
async def on_message(message):
    """#기획·프로젝트 포럼 스레드의 사용자(사람) 메시지 = 새 라운드. AI 봇들은 여기 메시지에 직접 반응하지 않는다."""
    if message.author.bot or message.guild is None or message.guild.id != GUILD_ID:
        return
    if not conductor.is_conducted(message.channel, CONDUCTED_CHANNEL_IDS):
        return
    if message.type not in (discord.MessageType.default, discord.MessageType.reply):
        return
    if not message.content.strip() and not message.attachments:
        return
    first = conductor.pick_first_speaker(message.content, _mentioned_speakers(message))
    rid = conductor.start_round(message.channel.id, message.id, first)
    logger.info(f"라운드 {rid} 시작 - 첫 발언 {first}")


async def conductor_loop():
    while True:
        try:
            for a in await asyncio.to_thread(conductor.step):
                if a["type"] == "ended":
                    studio_events.emit("conductor.round_end", f"라운드 {a['round_id']} 종료: {a['reason']}",
                                       source="진행자", severity="debug", data=a)
                    tmpl = END_NOTICE.get(a["reason"])
                    if tmpl:
                        ch = client.get_channel(a["channel_id"])
                        if ch:
                            await ch.send(tmpl.format(speaker=a["speaker"]),
                                          allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            logger.exception("진행자 루프 오류")
        await asyncio.sleep(CONDUCTOR_STEP_SECONDS)


@tree.command(name="토론", description="#기획에서 AI가 이어 말하는 턴 수 (진행 중이면 지금 라운드, 아니면 다음 라운드)",
              guild=discord.Object(id=GUILD_ID))
@discord.app_commands.describe(턴="1~8 (기본 3)")
async def set_rounds(interaction: discord.Interaction, 턴: int):
    if not conductor.is_conducted(interaction.channel, CONDUCTED_CHANNEL_IDS):
        await interaction.response.send_message("#기획이나 프로젝트 포럼의 스레드에서만 쓸 수 있어요.", ephemeral=True)
        return
    where, n = conductor.set_budget(interaction.channel_id, 턴)
    msg = f"지금 라운드를 {n}턴으로 바꿨어요." if where == "current" else f"다음 라운드는 {n}턴으로 진행해요."
    await interaction.response.send_message(msg, ephemeral=True)


@client.event
async def on_interaction(interaction):
    # 슬래시 명령은 CommandTree가 따로 처리한다. 여기서는 승인 버튼만.
    if interaction.type != discord.InteractionType.component:
        return
    if not str((interaction.data or {}).get("custom_id", "")).startswith("studio:"):
        return
    try:
        await publisher.handle_approval_click(interaction)
    except Exception:
        logger.exception("승인 버튼 처리 오류")


@client.event
async def on_ready():
    await tree.sync(guild=discord.Object(id=GUILD_ID))
    publisher.start()
    global _conductor_task
    if _conductor_task is None:  # on_ready는 재연결 때마다 다시 불릴 수 있다
        _conductor_task = asyncio.create_task(conductor_loop())
    print(f"[{BOT_NAME}] 로그인됨: {client.user} (서버: {GUILD_ID}, git 자동화 + 디스코드 표시 담당 - AI 아님)", flush=True)


if __name__ == "__main__":
    client.run(TOKEN, log_handler=None)
