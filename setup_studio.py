#!/usr/bin/env python3
"""AI 스튜디오 설치 마법사 (Linux 전용).

install.sh가 venv를 만들고 이 파일을 실행한다. 단계마다 끝나면 .setup_state.json에 기록해서,
중간에 끊겨도 다시 실행하면 끝난 단계는 건너뛰고 이어서 한다.

  1. 준비물 확인          python / git / node, AI CLI(codex·claude·gemini)
  2. 스튜디오 기본 설정    사람 호칭, 봇 이름, (선택) 페르소나 -> studio.json
  3. 메인 봇(기획, GPT)    디스코드 봇 등록 -> 서버 초대 -> Codex 로그인 -> .env.planner
  4. 설계 봇(Claude)       선택 - 건너뛰면 그 역할은 꺼진 채로 동작
  5. 문서 봇(Gemini)       선택
  6. 운영 봇(코드, 필수)   진행자·git·디스코드 표시 담당. LLM 없음
  7. 서버 구조 만들기      카테고리/채널을 운영 봇 토큰으로 생성 (discord_layout.py)
  8. 상시 실행 등록        systemd 사용자 서비스 + git 훅
  9. 확인                  서비스 상태와 로그인 로그

사용:
  venv/bin/python setup_studio.py            처음부터(끝난 단계는 건너뜀)
  venv/bin/python setup_studio.py --status   어디까지 했는지
  venv/bin/python setup_studio.py --redo planner   특정 단계만 다시
"""
import getpass
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import discord_layout  # noqa: E402
import studio_config  # noqa: E402

STATE_PATH = os.path.join(HERE, ".setup_state.json")
CONFIG_PATH = os.path.join(HERE, "studio.json")
UNIT_DIR = os.path.expanduser("~/.config/systemd/user")
PORTAL = "https://discord.com/developers/applications"

# ---- 디스코드 권한 비트 (초대 링크에 들어감) ----
P = {
    "add_reactions": 1 << 6, "view_channel": 1 << 10, "send": 1 << 11, "manage_messages": 1 << 13,
    "embed_links": 1 << 14, "attach_files": 1 << 15, "read_history": 1 << 16,
    "use_commands": 1 << 31, "manage_threads": 1 << 34, "create_public_threads": 1 << 35,
    "send_in_threads": 1 << 38, "manage_channels": 1 << 4, "administrator": 1 << 3,
}
AI_PERMS = ["view_channel", "send", "send_in_threads", "create_public_threads", "read_history",
            "embed_links", "attach_files", "add_reactions", "use_commands"]
ROLE_PERMS = {
    "planner": AI_PERMS,
    "architect": AI_PERMS + ["manage_channels"],  # /프로젝트생성이 프로젝트 포럼을 만든다
    "docs": AI_PERMS,
    # 운영 봇은 채널 구조를 만들고, 읽기 전용 권한을 걸고, 고정 메시지·스레드·감사 로그를 다룬다
    "ops": ["administrator"],
}
# 애플리케이션 flags: 특권 인텐트(메시지 내용, 서버 멤버)가 켜져 있는지
FLAG_MEMBERS = (1 << 14) | (1 << 15)
FLAG_MESSAGE_CONTENT = (1 << 18) | (1 << 19)

ROLE_LABEL = {"planner": "기획", "architect": "설계", "docs": "문서", "ops": "운영"}
ENGINE_LABEL = {"codex": "Codex CLI (ChatGPT 구독)", "claude": "Claude Code (Claude 구독)",
                "gemini": "Gemini CLI", "code": "일반 코드(LLM 없음)"}
CLI_PACKAGES = {"codex": "@openai/codex", "claude": "@anthropic-ai/claude-code", "gemini": "@google/gemini-cli"}


# ============================================================================
# 순수 함수 (테스트 대상)
# ============================================================================

def permissions_for(role):
    return sum(P[k] for k in ROLE_PERMS[role])


def invite_url(app_id, role):
    return (f"https://discord.com/oauth2/authorize?client_id={app_id}"
            f"&scope=bot+applications.commands&permissions={permissions_for(role)}")


def missing_intents(app_flags):
    out = []
    if not app_flags & FLAG_MESSAGE_CONTENT:
        out.append("MESSAGE CONTENT INTENT")
    if not app_flags & FLAG_MEMBERS:
        out.append("SERVER MEMBERS INTENT")
    return out


def render_env(values):
    """.env 내용. 값은 큰따옴표로 감싸지 않는다(봇·systemd 둘 다 그대로 읽게)."""
    lines = ["# setup_studio.py가 만든 파일 - 토큰이 들어 있으니 공유·커밋 금지"]
    for k, v in values.items():
        if v is None:
            continue
        v = str(v)
        if "\n" in v:
            raise ValueError(f"{k} 값에 줄바꿈이 있습니다")
        lines.append(f"{k}={v}")
    return "\n".join(lines) + "\n"


def merge_env(path, updates):
    """기존 .env의 다른 값은 지키고 updates만 덮어쓴다."""
    cur = studio_config.read_env(path) if os.path.isfile(path) else {}
    cur.update({k: v for k, v in updates.items() if v is not None})
    return cur


def render_unit(role, repo, python, path_env):
    entry = "rio_bot.py" if role == "ops" else "bot.py"
    name = studio_config.name(role)
    return f"""[Unit]
Description=AI 스튜디오 - {ROLE_LABEL[role]} ({name})
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory={repo}
EnvironmentFile={repo}/.env.{role}
Environment=PYTHONUNBUFFERED=1
Environment=PATH={path_env}
ExecStart={python} {entry}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
"""


def build_studio_json(human, names, engines, personas, enabled, existing=None):
    cfg = existing or {}
    cfg["human_title"] = human
    roles = cfg.setdefault("roles", {})
    for r in studio_config.ALL_ROLES:
        d = roles.setdefault(r, {})
        d["name"] = names[r]
        d["engine"] = engines[r]
        d["persona"] = personas.get(r)
        d["service"] = d.get("service") or f"ai-studio-{r}"
        if r != "ops":
            d["enabled"] = enabled.get(r, True)
    cfg.setdefault("extra_services", {})
    return cfg


def load_state():
    if os.path.isfile(STATE_PATH):
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {"done": []}


def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


# ============================================================================
# 입출력 도우미
# ============================================================================

def say(text=""):
    print(text, flush=True)


def title(text):
    say("\n" + "=" * 64 + f"\n  {text}\n" + "=" * 64)


def ask(prompt, default=None):
    tail = f" [{default}]" if default not in (None, "") else ""
    v = input(f"{prompt}{tail}: ").strip()
    return v or (default or "")


def yes(prompt, default=True):
    v = input(f"{prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not v else v in ("y", "yes", "예", "ㅇ")


def pause(prompt="준비되면 Enter"):
    input(f"{prompt} ... ")


def env_path(role):
    return os.path.join(HERE, f".env.{role}")


def write_env(role, values):
    path = env_path(role)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(render_env(values))
    os.chmod(path, 0o600)
    say(f"  -> {os.path.relpath(path, HERE)} 저장 (권한 600)")


def which(name):
    p = shutil.which(name)
    if p:
        return p
    for d in ("~/.local/bin", "~/.npm-global/bin", "/usr/local/bin"):
        c = os.path.expanduser(os.path.join(d, name))
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def claude_bin():
    """전역 claude가 없으면 claude-agent-sdk에 들어 있는 CLI를 쓴다(설계 봇은 어차피 SDK로 돈다)."""
    p = which("claude")
    if p:
        return p
    try:
        import claude_agent_sdk
        c = os.path.join(os.path.dirname(claude_agent_sdk.__file__), "_bundled", "claude")
        return c if os.path.isfile(c) else None
    except ImportError:
        return None


def run(cmd, env_extra=None, capture=False, timeout=None):
    env = dict(os.environ, **(env_extra or {}))
    return subprocess.run(cmd, env=env, text=True, timeout=timeout,
                          capture_output=capture)


# ============================================================================
# 1. 준비물
# ============================================================================

def step_prereq(state):
    title("1/9 준비물 확인")
    if not sys.platform.startswith("linux"):
        raise SystemExit("이 설치 마법사는 Linux 전용입니다.")
    say(f"  python {sys.version.split()[0]}  ({sys.executable})")
    if sys.version_info < (3, 10):
        raise SystemExit("Python 3.10 이상이 필요합니다.")
    for tool in ("git", "node", "npm", "systemctl"):
        p = which(tool)
        say(f"  {tool:9s} {'OK  ' + p if p else '없음'}")
        if not p and tool in ("git", "systemctl"):
            raise SystemExit(f"{tool}이(가) 필요합니다.")
    say("\nAI CLI - 쓸 엔진만 있으면 됩니다(메인 봇은 codex).")
    for eng, pkg in CLI_PACKAGES.items():
        p = claude_bin() if eng == "claude" else which(eng)
        say(f"  {eng:9s} {'OK  ' + p if p else '없음 -> npm install -g ' + pkg}")
        if not p and which("npm") and yes(f"    지금 {pkg} 설치할까요?", default=(eng == "codex")):
            prefix = os.path.expanduser("~/.npm-global")
            r = run(["npm", "install", "-g", "--prefix", prefix, pkg])
            if r.returncode == 0:
                say(f"    설치됨: {prefix}/bin/{eng}  (PATH에 {prefix}/bin 을 추가해 두세요)")
            else:
                say("    설치 실패 - 위 메시지를 확인하고 나중에 직접 설치해도 됩니다.")
    return True


# ============================================================================
# 2. 스튜디오 기본 설정
# ============================================================================

def step_studio(state):
    title("2/9 스튜디오 기본 설정")
    existing = None
    if os.path.isfile(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8") as f:
            existing = json.load(f)
        say("  studio.json이 이미 있습니다. 기본값으로 그 값을 보여 줍니다.")
    cfg = studio_config.load(path=CONFIG_PATH, refresh=True)  # 파일이 없으면 기본값
    say("봇은 '역할'로 일합니다: 기획(아이디어·요구사항) / 설계(구조·코드) / 문서(정리·서식) / 운영(진행·git).")
    say("이름은 화면에 보이는 이름일 뿐이고, 말투(페르소나)는 선택입니다.\n")
    human = ask("봇들이 당신을 부를 호칭", cfg["human_title"])
    names, engines, personas = {}, {}, {}
    for r in studio_config.ALL_ROLES:
        rc = cfg["roles"][r]
        names[r] = ask(f"  {ROLE_LABEL[r]} 봇 이름", rc["name"])
        engines[r] = rc.get("engine") or studio_config.DEFAULTS["roles"][r]["engine"]
        if rc.get("persona"):
            personas[r] = rc["persona"]
    if len(set(names.values())) != len(names):
        raise SystemExit("봇 이름이 겹칩니다. 다시 실행해서 서로 다른 이름을 주세요.")
    say("\n엔진: 기획=codex, 설계=claude, 문서=gemini 가 기본입니다.")
    if yes("엔진을 바꿀까요? (예: 전부 codex로)", default=False):
        for r in studio_config.AI_ROLES:
            engines[r] = ask(f"  {ROLE_LABEL[r]} 엔진 (codex/claude/gemini)", engines[r])
            if engines[r] not in CLI_PACKAGES:
                raise SystemExit(f"알 수 없는 엔진: {engines[r]}")
        if engines["architect"] != "claude":
            say("  참고: /작업(이어지는 세션) 명령과 포럼 직접 게시 도구는 claude 엔진에서만 동작합니다.")
    say("\n페르소나(말투·호칭·캐릭터)는 선택입니다. 없으면 정중한 기본 말투로 일합니다.")
    if yes("페르소나 파일을 만들까요? (personas/example.md를 복사해서 직접 고칩니다)", default=False):
        os.makedirs(os.path.join(HERE, "personas", "local"), exist_ok=True)
        for r in studio_config.AI_ROLES:
            if not yes(f"  {names[r]} 페르소나?", default=True):
                continue
            rel = f"personas/local/{r}.md"
            dst = os.path.join(HERE, rel)
            if not os.path.isfile(dst):
                shutil.copyfile(os.path.join(HERE, "personas", "example.md"), dst)
            personas[r] = rel
            say(f"    -> {rel} (나중에 편집하고 봇을 재시작하면 반영)")
    enabled = {r: (existing or {}).get("roles", {}).get(r, {}).get("enabled", True)
               for r in studio_config.AI_ROLES}
    data = build_studio_json(human, names, engines, personas, enabled, existing)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    studio_config.load(refresh=True)
    say("  -> studio.json 저장")
    return True


def set_enabled(role, value):
    with open(CONFIG_PATH, encoding="utf-8") as f:
        data = json.load(f)
    data["roles"].setdefault(role, {})["enabled"] = value
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    studio_config.load(refresh=True)


# ============================================================================
# 3~6. 봇 등록
# ============================================================================

def discord_portal_guide(role, first):
    name = studio_config.name(role)
    say(f"""
디스코드에서 '{name}' 봇을 만듭니다.
  1) {PORTAL} -> New Application -> 이름 '{name}'
  2) 왼쪽 Bot 탭 -> Reset Token -> 토큰 복사 (한 번만 보입니다)
  3) 같은 Bot 탭 아래 Privileged Gateway Intents:
       SERVER MEMBERS INTENT, MESSAGE CONTENT INTENT 를 켜고 Save
  {"4) 봇을 넣을 디스코드 서버가 없다면 지금 하나 만들어 두세요(개인 서버 권장)." if first else ""}""")


def register_bot(role, state):
    """토큰 확인 -> 인텐트 확인 -> 초대 -> 서버 확정. (token, guild_id) 반환."""
    first = "guild_id" not in state
    path = env_path(role)
    if os.path.isfile(path):
        cur = studio_config.read_env(path)
        if cur.get("DISCORD_TOKEN") and yes(f"  {os.path.basename(path)}에 이미 토큰이 있습니다. 그대로 쓸까요?"):
            api = discord_layout.Api(cur["DISCORD_TOKEN"])
            me = api.call("GET", "/users/@me")
            say(f"  OK - {me['username']}")
            if first and cur.get("GUILD_ID"):
                state["guild_id"] = cur["GUILD_ID"]
            return cur["DISCORD_TOKEN"], state.get("guild_id") or cur.get("GUILD_ID")
    discord_portal_guide(role, first)
    while True:
        token = getpass.getpass("  봇 토큰 붙여넣기(화면에 안 보임): ").strip()
        if not token:
            continue
        api = discord_layout.Api(token)
        try:
            me = api.call("GET", "/users/@me")
            app = api.call("GET", "/oauth2/applications/@me")
            break
        except urllib.error.HTTPError as e:
            say(f"  토큰 확인 실패(HTTP {e.code}). 다시 복사해서 붙여 넣어 주세요.")
    say(f"  OK - 봇 계정 {me['username']} (앱 id {app['id']})")
    while True:
        miss = missing_intents(app.get("flags", 0))
        if not miss:
            break
        say(f"  아직 꺼져 있음: {', '.join(miss)} - Bot 탭에서 켜고 Save 하세요.")
        pause()
        app = api.call("GET", "/oauth2/applications/@me")
    say("\n  이 링크로 봇을 서버에 초대하세요(브라우저에서 열기):")
    say(f"  {invite_url(app['id'], role)}")
    guild_id = state.get("guild_id")
    say("  초대가 끝나면 자동으로 확인합니다...")
    while True:
        guilds = api.call("GET", "/users/@me/guilds")
        if guild_id:
            if any(g["id"] == str(guild_id) for g in guilds):
                break
        elif guilds:
            if len(guilds) == 1:
                g = guilds[0]
            else:
                for i, g in enumerate(guilds, 1):
                    say(f"    {i}) {g['name']}")
                g = guilds[int(ask("  스튜디오로 쓸 서버 번호", "1")) - 1]
            guild_id = g["id"]
            state["guild_id"] = guild_id
            save_state(state)
            say(f"  서버 확정: {g['name']}")
            break
        time.sleep(3)
    say("  서버 참가 확인")
    return token, str(guild_id)


def codex_login(role):
    home = os.path.join(HERE, f"codex_home_{role}")
    os.makedirs(home, exist_ok=True)
    codex = which("codex")
    if not codex:
        raise SystemExit("codex CLI가 없습니다: npm install -g @openai/codex 후 다시 실행하세요.")
    env = {"CODEX_HOME": home}
    st = run([codex, "login", "status"], env, capture=True)
    if st.returncode == 0:  # "Logged in using ..." / 아니면 "Not logged in"(종료 코드 1)
        say("  Codex: 이미 로그인됨")
    else:
        say("  Codex 로그인 - 아래 안내의 주소를 아무 기기 브라우저에서 열고 코드를 입력하세요(ChatGPT 계정).")
        run([codex, "login", "--device-auth"], env)
    if yes("  짧은 테스트 호출을 해볼까요? (구독 사용량 아주 조금)", default=True):
        r = run([codex, "exec", "--skip-git-repo-check", "Reply with exactly: ok"], env, capture=True, timeout=300)
        say("  테스트 " + ("성공" if r.returncode == 0 and "ok" in r.stdout.lower() else "실패 - 로그인 상태를 확인하세요"))
    return {"CODEX_HOME": home, "CODEX_BIN": codex}


def claude_logged_in(status_json):
    """`claude auth status` 출력(JSON)의 loggedIn."""
    try:
        return json.loads(status_json).get("loggedIn") is True
    except (ValueError, AttributeError):
        return False


def claude_login(role):
    home = os.path.join(HERE, f"claude_home_{role}")
    os.makedirs(home, exist_ok=True)
    claude = claude_bin()
    if not claude:
        raise SystemExit("claude CLI가 없습니다: npm install -g @anthropic-ai/claude-code 후 다시 실행하세요.")
    env = {"CLAUDE_CONFIG_DIR": home}
    st = run([claude, "auth", "status"], env, capture=True)
    if claude_logged_in(st.stdout):
        say("  Claude: 이미 로그인됨")
    else:
        say("  Claude 로그인 - 안내되는 주소를 브라우저에서 열어 Claude 계정으로 승인하세요.")
        run([claude, "auth", "login"], env)
    if yes("  짧은 테스트 호출을 해볼까요?", default=True):
        r = run([claude, "-p", "Reply with exactly: ok"], env, capture=True, timeout=300)
        say("  테스트 " + ("성공" if r.returncode == 0 and "ok" in r.stdout.lower() else "실패 - 로그인 상태를 확인하세요"))
    return {"CLAUDE_CONFIG_DIR": home}


def gemini_login(role):
    gemini = which("gemini")
    if not gemini:
        raise SystemExit("gemini CLI가 없습니다: npm install -g @google/gemini-cli 후 다시 실행하세요.")
    say("  Gemini는 API 키로 씁니다: https://aistudio.google.com/apikey 에서 키를 만드세요(무료 등급 있음).")
    key = getpass.getpass("  GEMINI_API_KEY (화면에 안 보임): ").strip()
    out = {"GEMINI_API_KEY": key, "GEMINI_BIN": gemini}
    if yes("  짧은 테스트 호출을 해볼까요?", default=True):
        r = run([gemini, "-p", "Reply with exactly: ok"], {"GEMINI_API_KEY": key}, capture=True, timeout=300)
        say("  테스트 " + ("성공" if r.returncode == 0 and "ok" in r.stdout.lower() else "실패 - 키를 확인하세요"))
    return out


ENGINE_LOGIN = {"codex": codex_login, "claude": claude_login, "gemini": gemini_login}


def bot_step(role, number, optional):
    def step(state):
        eng = studio_config.engine(role)
        name = studio_config.name(role)
        title(f"{number}/9 {ROLE_LABEL[role]} 봇 '{name}' - {ENGINE_LABEL[eng]}")
        if optional and not yes(f"'{name}'을(를) 지금 등록할까요? (건너뛰면 이 역할 없이 동작, 나중에 --redo {role})"):
            set_enabled(role, False)
            say("  건너뜀 - 이 역할은 꺼진 상태로 기록했습니다.")
            return True
        token, guild_id = register_bot(role, state)
        values = merge_env(env_path(role), {
            "STUDIO_ROLE": role, "BOT_NAME": name, "DISCORD_TOKEN": token, "GUILD_ID": guild_id,
            "LLM_PROVIDER": eng, "WORKSPACE_DIR": os.path.join(HERE, f"workspace_{role}"),
        })
        values.pop("PERSONA_FILE", None)
        if eng in ENGINE_LOGIN:
            values.update(ENGINE_LOGIN[eng](role))
        write_env(role, values)
        if optional:
            set_enabled(role, True)
        return True
    return step


# ============================================================================
# 7. 서버 구조
# ============================================================================

def step_layout(state):
    title("7/9 디스코드 서버 구조 만들기")
    say("카테고리/채널을 만듭니다(00 현황 / 10 기획 / 20 생산 라인 / 30 저장소 / 40 운영).")
    say("이미 있는 채널은 지우지 않고, 같은 이름이면 그 채널을 씁니다.\n")
    env = discord_layout.ops_env()
    api = discord_layout.Api(env["DISCORD_TOKEN"])
    guild_id = int(env["GUILD_ID"])
    actions = discord_layout.plan(api.call("GET", f"/guilds/{guild_id}/channels"))
    if not actions:
        say("  이미 구조가 맞습니다.")
    for a in actions:
        say("  " + discord_layout.describe(a))
    if actions and not yes("\n위대로 적용할까요?"):
        return False
    if actions:
        me = api.call("GET", "/users/@me")
        discord_layout.apply(api, guild_id, actions, int(me["id"]))
    m = discord_layout.write_map(api.call("GET", f"/guilds/{guild_id}/channels"))
    say(f"  완료 - 채널 {len(m)}개 기록(runtime/discord_layout.json)")
    return True


# ============================================================================
# 8. 상시 실행
# ============================================================================

def path_env():
    dirs = []
    for b in (which("codex"), which("gemini"), which("node"), which("git"), claude_bin()):
        if b and os.path.dirname(b) not in dirs:
            dirs.append(os.path.dirname(b))
    for d in ("/usr/local/bin", "/usr/bin", "/bin"):
        if d not in dirs:
            dirs.append(d)
    return ":".join(dirs)


def step_services(state):
    title("8/9 상시 실행 등록 (systemd 사용자 서비스)")
    os.makedirs(UNIT_DIR, exist_ok=True)
    python = os.path.join(HERE, "venv", "bin", "python")
    roles = [r for r in studio_config.active_roles() if os.path.isfile(env_path(r))]
    for r in roles:
        svc = studio_config.service(r)
        unit = os.path.join(UNIT_DIR, f"{svc}.service")
        with open(unit, "w", encoding="utf-8") as f:
            f.write(render_unit(r, HERE, python, path_env()))
        say(f"  {svc}.service")
    run(["systemctl", "--user", "daemon-reload"])
    for r in roles:
        run(["systemctl", "--user", "enable", "--now", studio_config.service(r)], capture=True)
    hook_src = os.path.join(HERE, ".git-hooks", "post-commit")
    hook_dst = os.path.join(HERE, ".git", "hooks", "post-commit")
    if os.path.isdir(os.path.dirname(hook_dst)):
        shutil.copyfile(hook_src, hook_dst)
        os.chmod(hook_dst, 0o755)
        say("  git post-commit 훅 설치(커밋마다 #git 채널 알림)")
    user = getpass.getuser()
    linger = run(["loginctl", "show-user", user, "-p", "Linger"], capture=True)
    if "Linger=yes" not in linger.stdout:
        say("\n  로그아웃해도 봇이 계속 돌게 하려면 한 번만 실행하세요(관리자 권한):")
        say(f"    sudo loginctl enable-linger {user}")
    return True


# ============================================================================
# 9. 확인
# ============================================================================

def step_verify(state):
    title("9/9 확인")
    time.sleep(5)
    ok = True
    for r in studio_config.active_roles():
        if not os.path.isfile(env_path(r)):
            continue
        svc = studio_config.service(r)
        active = run(["systemctl", "--user", "is-active", svc], capture=True).stdout.strip()
        log = run(["journalctl", "--user", "-u", svc, "--since", "-2min", "--no-pager", "-o", "cat"],
                  capture=True).stdout
        logged_in = "로그인됨" in log
        ok &= active == "active" and logged_in
        say(f"  {svc:28s} {active:9s} {'디스코드 접속 OK' if logged_in else '접속 로그 아직 없음'}")
    say("""
다음 할 일
  - #기획 채널에 아무 말이나 써 보세요. 기획 봇이 먼저 답하고, 필요하면 다른 봇에게 넘깁니다.
  - #잡담은 사람 전용입니다(봇이 답하지 않음).
  - 새 프로젝트는 /프로젝트생성 으로 만듭니다(설계 봇이 켜져 있을 때).
  - 로그: journalctl --user -u <서비스이름> -f
  - 다시 설정: venv/bin/python setup_studio.py --redo <단계>""")
    if not ok:
        say("\n일부 봇이 아직 접속 전입니다. 30초쯤 뒤에 --redo verify 로 다시 확인하세요.")
    return ok


STEPS = [
    ("prereq", step_prereq),
    ("studio", step_studio),
    ("planner", bot_step("planner", 3, optional=False)),
    ("architect", bot_step("architect", 4, optional=True)),
    ("docs", bot_step("docs", 5, optional=True)),
    ("ops", bot_step("ops", 6, optional=False)),
    ("layout", step_layout),
    ("services", step_services),
    ("verify", step_verify),
]


def main(argv):
    state = load_state()
    names = [n for n, _ in STEPS]
    if "--status" in argv:
        for n in names:
            say(f"  [{'x' if n in state['done'] else ' '}] {n}")
        return
    redo = None
    if "--redo" in argv:
        i = argv.index("--redo")
        redo = argv[i + 1] if i + 1 < len(argv) else None
        if redo not in names:
            raise SystemExit(f"단계 이름: {', '.join(names)}")
    say("AI 스튜디오 설치 마법사 - Ctrl+C로 언제든 멈추고, 다시 실행하면 이어서 합니다.")
    for n, fn in STEPS:
        if redo and n != redo:
            continue
        if not redo and n in state["done"]:
            continue
        if not fn(state):
            say(f"\n'{n}' 단계를 끝내지 못했습니다. 다시 실행하면 여기서부터 이어집니다.")
            return
        if n not in state["done"]:
            state["done"].append(n)
        save_state(state)
    if not redo:
        say("\n설치 완료.")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (KeyboardInterrupt, EOFError):
        say("\n중단됨 - 다시 실행하면 이어서 합니다.")
