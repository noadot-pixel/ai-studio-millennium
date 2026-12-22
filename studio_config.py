"""스튜디오 설정 - 봇은 "역할"로 움직이고, 이름과 말투(페르소나)는 덧입히는 옵션이다.

역할(role)이 하는 일을 정한다. 코드도 역할로만 분기한다(이름으로 분기하지 않는다).
  planner   기획 1단계 - 아이디어의 재미 근거를 함께 언어화 (기본 엔진: Codex CLI / GPT)
  architect 기획 2단계 - 시스템 골조, 이후 개발 (기본 엔진: Claude Code)
  docs      정리된 내용을 문서 양식으로 재구성해 포럼에 게시 (기본 엔진: Gemini CLI)
  ops       AI 없는 코드 봇 - 진행자, 디스코드 표시, git (엔진 없음)

설정 파일: studio.json (저장소 루트, git에 올리지 않음 - studio.example.json 참고).
없으면 아래 DEFAULTS로 동작한다. 경로는 STUDIO_CONFIG 환경변수로 바꿀 수 있다.

각 봇 프로세스는 자기 역할을 STUDIO_ROLE 환경변수(.env.<역할>)로 안다. 예전 설치(역할 변수가
없고 BOT_NAME만 있는 경우)는 이름으로 역할을 찾아 그대로 동작한다.
"""
import copy
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
ROLES_DIR = os.path.join(HERE, "roles")
AI_ROLES = ["planner", "architect", "docs"]
ALL_ROLES = AI_ROLES + ["ops"]

DEFAULTS = {
    "human_title": "사용자",
    "roles": {
        "planner": {"name": "기획봇", "engine": "codex", "persona": None, "service": "ai-studio-planner"},
        "architect": {"name": "설계봇", "engine": "claude", "persona": None, "service": "ai-studio-architect"},
        "docs": {"name": "문서봇", "engine": "gemini", "persona": None, "service": "ai-studio-docs"},
        "ops": {"name": "운영봇", "engine": "code", "persona": None, "service": "ai-studio-ops"},
    },
    # 디스코드 대시보드에서 상태를 볼 서비스(역할 서비스 외에 추가로 보고 싶은 것). {"유닛 이름": "표시 이름"}
    "extra_services": {},
}

_cache = None


def config_path():
    return os.getenv("STUDIO_CONFIG") or os.path.join(HERE, "studio.json")


def load(path=None, refresh=False):
    global _cache
    if _cache is not None and not refresh and path is None:
        return _cache
    cfg = copy.deepcopy(DEFAULTS)
    p = path or config_path()
    if os.path.isfile(p):
        with open(p, encoding="utf-8") as f:
            user = json.load(f)
        cfg["human_title"] = user.get("human_title") or cfg["human_title"]
        cfg["extra_services"] = user.get("extra_services") or {}
        for role, over in (user.get("roles") or {}).items():
            if role in cfg["roles"]:
                cfg["roles"][role].update({k: v for k, v in over.items() if v is not None or k == "persona"})
    if path is None:
        _cache = cfg
    return cfg


def human():
    """AI가 사람 사용자를 부르는 호칭."""
    return load()["human_title"]


def name(role):
    return load()["roles"][role]["name"]


def names():
    """{역할: 표시 이름}"""
    return {r: v["name"] for r, v in load()["roles"].items()}


def enabled(role):
    """설치 때 건너뛴 역할은 "enabled": false. 운영 봇은 진행자·git·표시를 맡아서 항상 켜져 있다."""
    return role == "ops" or load()["roles"][role].get("enabled", True) is not False


def active_roles(roles=None):
    return [r for r in (roles or ALL_ROLES) if enabled(r)]


def ai_names():
    """발언권을 받을 수 있는 AI 봇들(꺼진 역할 제외)."""
    return [name(r) for r in active_roles(AI_ROLES)]


def role_of_name(display_name):
    for r, v in load()["roles"].items():
        if v["name"] == display_name:
            return r
    return None


def current_role():
    """이 프로세스의 역할. STUDIO_ROLE > BOT_NAME으로 역추적 > None."""
    r = os.getenv("STUDIO_ROLE")
    if r in ALL_ROLES:
        return r
    return role_of_name(os.getenv("BOT_NAME", ""))


def engine(role):
    """codex | claude | gemini | code(운영 봇: LLM 없음)."""
    return load()["roles"][role].get("engine") or DEFAULTS["roles"][role]["engine"]


def service(role):
    return load()["roles"][role].get("service") or f"ai-studio-{role}"


def placeholders():
    """역할 문서·페르소나 안의 {planner} 같은 자리표시자 -> 실제 이름."""
    m = {r: name(r) for r in ALL_ROLES}
    m["human"] = human()
    return m


# 받침 유무로 갈리는 조사 쌍(받침 있음, 없음). 문서엔 아무 쪽이나 쓰면 이름에 맞춰 고친다 -
# "{planner}가"는 유우카면 "유우카가", 기획봇이면 "기획봇이".
_PARTICLES = [("이라는", "라는"), ("이랑", "랑"), ("이야", "야"), ("으로", "로"),
              ("은", "는"), ("이", "가"), ("을", "를"), ("과", "와")]
_PARTICLE_ALT = "|".join(sorted({p for pair in _PARTICLES for p in pair}, key=len, reverse=True))
_PLACEHOLDER_RE = re.compile(r"\{(planner|architect|docs|ops|human)\}(" + _PARTICLE_ALT + ")?")


def _jong(word):
    """마지막 글자의 받침: None(한글 아님/받침 없음), 8(ㄹ), 그 밖의 숫자(다른 받침)."""
    if not word:
        return None
    code = ord(word[-1]) - 0xAC00
    if not 0 <= code < 11172:
        return None
    return code % 28 or None


def with_particle(word, particle):
    """word 뒤에 받침에 맞는 조사를 붙인다. 모르는 조사는 그대로."""
    for has, hasnt in _PARTICLES:
        if particle in (has, hasnt):
            j = _jong(word)
            if has == "으로":  # ㄹ 받침은 "로"
                return word + (hasnt if j in (None, 8) else has)
            return word + (has if j else hasnt)
    return word + (particle or "")


def fill(text):
    """자리표시자만 바꾼다(.format을 안 쓰는 이유: 문서 안의 다른 중괄호·코드 블록을 건드리지 않게)."""
    m = placeholders()
    return _PLACEHOLDER_RE.sub(lambda g: with_particle(m[g.group(1)], g.group(2) or ""), text)


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def persona_path(role):
    p = load()["roles"][role].get("persona")
    if not p:
        return None
    return p if os.path.isabs(p) else os.path.join(HERE, p)


def system_text(role):
    """봇의 기본 지시문 = 이름 한 줄 + (선택) 페르소나 + 역할 문서 + 공통 규칙.
    페르소나가 없어도 역할 문서만으로 일이 돌아가야 한다 - 페르소나는 말투와 호칭만 바꾼다."""
    n = name(role)
    parts = [f"너는 {n}{'이다' if _jong(n) else '다'}. 이 디스코드 스튜디오에서 맡은 역할은 아래 [역할]에 있다."]
    pp = persona_path(role)
    if pp and os.path.isfile(pp):
        # 템플릿의 <!-- 안내 --> 주석은 사람용이라 지시문에 넣지 않는다
        persona = re.sub(r"<!--.*?-->", "", _read(pp), flags=re.DOTALL).strip()
        if persona:
            parts.append("[페르소나 - 이름·말투·호칭]\n" + persona)
    else:
        parts.append(f"[말투] {human()}(사람 사용자)에게는 존댓말을 쓰고, 다른 AI에게도 정중하게 말한다.")
    role_file = os.path.join(ROLES_DIR, f"{role}.md")
    if os.path.isfile(role_file):
        parts.append("[역할]\n" + _read(role_file).strip())
    common = os.path.join(ROLES_DIR, "_common.md")
    if os.path.isfile(common):
        parts.append(_read(common).strip())
    off = [r for r in AI_ROLES if not enabled(r)]
    if off:
        parts.append("[지금 없는 역할] " + ", ".join(f"{name(r)}({r})" for r in off) +
                     " - 이 스튜디오엔 아직 없다. 그쪽에 넘기거나 부르지 말고, 그 일이 필요하면 직접 하거나 "
                     "{human}에게 물어라.")
    return fill("\n\n".join(parts))


# ---- .env 파일 ----

def read_env(path):
    env = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"')
    return env


def env_file_for(role):
    """역할의 .env 파일 경로. .env.<역할>이 있으면 그것, 없으면 STUDIO_ROLE이나 BOT_NAME이 맞는 .env.* 를 찾는다
    (예전 설치는 .env.<캐릭터 이름> 형식이었다)."""
    direct = os.path.join(HERE, f".env.{role}")
    if os.path.isfile(direct):
        return direct
    for fn in sorted(os.listdir(HERE)):
        if not fn.startswith(".env."):
            continue
        p = os.path.join(HERE, fn)
        try:
            env = read_env(p)
        except OSError:
            continue
        if env.get("STUDIO_ROLE") == role or env.get("BOT_NAME") == name(role):
            return p
    return None
