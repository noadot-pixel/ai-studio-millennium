"""디스코드 서버의 카테고리/채널 구조를 코드로 선언하고 맞춘다.

디스코드는 "보는 창"이다. 실제 작업과 기록은 서버 안(studio_events.py의 SQLite, 프로젝트
파일)에 있고, 채널은 그걸 종류별로 보여 주는 자리일 뿐이다. 그래서 구조는 LLM이 아니라 이
파일이 정하고, 운영 봇(코드 봇) 토큰으로만 적용한다.

안전 규칙
- 기본은 dry-run: 무엇을 바꿀지 출력만 한다. 실제 적용은 --apply.
- 아무것도 지우지 않는다. 이미 있는 채널은 runtime/discord_layout.json(키 -> id 표)의 id로, 없으면
  같은 카테고리의 같은 이름으로 찾아 옮기거나 이름만 바꾼다. 새 서버에서는 전부 새로 만든다.
- 이미 있는 채널의 권한은 건드리지 않는다. 읽기 전용 권한은 새로 만드는 채널에만 건다.
- 적용 후 채널 키 -> id 표를 runtime/discord_layout.json에 쓴다(봇·publisher가 이 표로 채널을 찾는다).
- 디스코드 토큰은 운영(ops) 봇의 .env에서 읽는다.

사용: venv/bin/python discord_layout.py [--apply]
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

import studio_config

HERE = os.path.dirname(os.path.abspath(__file__))
API = "https://discord.com/api/v10"
OUT_PATH = os.path.join(HERE, "runtime", "discord_layout.json")

TEXT, CATEGORY, FORUM = 0, 4, 15
TYPE_NAMES = {TEXT: "text", CATEGORY: "category", FORUM: "forum"}
SEND = 1 << 11
SEND_IN_THREADS = 1 << 38
CREATE_PUBLIC_THREADS = 1 << 35
CREATE_PRIVATE_THREADS = 1 << 36
READ_ONLY_DENY = SEND | SEND_IN_THREADS | CREATE_PUBLIC_THREADS | CREATE_PRIVATE_THREADS

# bot.py가 채널 주제의 이 꼬리표로 "이 채널은 어느 프로젝트용인지"를 판단한다(PROJECT_TOPIC_RE).
# 주제를 바꿔도 꼬리표는 반드시 그대로 이어 붙인다.
PROJECT_TAG_RE = re.compile(r"\[프로젝트:[^\]]+\]")

CARD_TAGS = ["대기", "진행", "검사 실패", "리뷰", "완료", "막힘"]


def ch(key, name, kind=TEXT, *, ro=False, topic=None, tags=None, conducted=False, human_only=False):
    """conducted: 진행자가 발언권을 나누는 채널(AI는 발언권을 받았을 때만 말함).
    human_only: AI가 전혀 관여하지 않는 사람 전용 채널(어떤 봇도 답하지 않음)."""
    return {"key": key, "name": name, "type": kind, "ro": ro, "topic": topic, "tags": tags,
            "conducted": conducted, "human_only": human_only}


def build_layout(human=None):
    """(카테고리 키, 카테고리 이름, 채널 목록) - 순서가 곧 서버에 보이는 순서.
    프로젝트 포럼은 여기 없다 - /프로젝트생성으로 프로젝트마다 만든다(프로젝트 데이터라서)."""
    h = human or studio_config.human()
    return [
        ("overview", "00 현황", [
            ch("dashboard", "대시보드", ro=True,
               topic="프로젝트별 현황판. 새 메시지를 쌓지 않고 고정 메시지를 갱신합니다."),
            ch("approvals", "승인-대기", ro=True,
               topic="G1 기획 확정 · G2 생산 승인 · G3 마일스톤 검수 · G4 배포. 버튼으로만 응답합니다."),
            ch("notify", "알림", ro=True,
               topic="중요한 일만 옵니다. 휴대폰 알림은 이 채널만 켜 두세요."),
        ]),
        ("planning", "10 기획", [
            ch("general", "기획", conducted=True,
               topic=f"기획 대화. {h} 메시지 하나에 AI가 최대 3턴(/토론 으로 조절) 이어 말하고 {h} 차례로 돌아옵니다."),
            ch("casual", "잡담", human_only=True,
               topic="사람끼리 대화하는 방. AI는 답하지 않습니다."),
            ch("feedback", "피드백",
               topic="플레이 소감과 버그 제보. 재현 방법을 적어 주면 작업 카드로 바뀝니다."),
        ]),
        ("line", "20 생산 라인", [
            ch("cards", "작업-카드", FORUM, ro=True, tags=CARD_TAGS,
               topic="작업 카드 한 장 = 글 하나. 태그가 상태입니다. 시도·검사·리뷰 기록이 글 안에 쌓입니다."),
            ch("harness-log", "하네스-로그", ro=True,
               topic="오케스트레이터 단계 기록. 한 줄에 한 단계, 긴 출력은 첨부 파일로."),
        ]),
        ("repo", "30 저장소", [
            ch("git", "git", topic="커밋·푸시와 CI 결과."),
            ch("deploy", "배포", ro=True, topic="배포 기록. G4 승인 후에만 올라옵니다."),
        ]),
        ("ops", "40 운영", [
            ch("service-status", "서비스-상태",
               topic="서비스 상태가 바뀔 때만(정상→중단, 중단→복구) 기록합니다."),
            ch("anomalies", "이상-징후", ro=True,
               topic="예외·트레이스백·이상 응답. 같은 오류는 새 글 대신 횟수를 갱신합니다."),
            ch("quota", "한도", ro=True, topic="구독 한도로 인한 일시정지와 재개."),
            ch("audit", "감사-로그", ro=True, topic="서버 설정 변경, 승인·반려 기록."),
        ]),
    ]


LAYOUT = build_layout()


def load_map(path=None):
    """적용 결과로 남긴 채널 키 -> id 표. 아직 적용 전이면 빈 표."""
    try:
        with open(path or OUT_PATH, encoding="utf-8") as f:
            return {k: int(v) for k, v in json.load(f).items()}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def channel_id(key):
    return load_map().get(key)


def channel_ids(flag, layout=None, known=None):
    """flag(conducted/human_only)가 켜진 채널의 id 집합. 봇이 시작할 때 import해서 쓴다."""
    known = load_map() if known is None else known
    return {known[spec["key"]] for _, _, chs in (layout or LAYOUT) for spec in chs
            if spec.get(flag) and spec["key"] in known}


def plan(current, layout=None, known=None):
    """현재 채널 목록(디스코드 API의 dict 목록)과 선언을 비교해 할 일 목록을 만든다.

    돌려주는 각 항목: {"op": create_category|create|move|rename|topic, ...}. 순수 함수라 테스트한다.
    create 항목의 parent는 카테고리 키(아직 id가 없을 수 있으므로)로 둔다.
    """
    layout = layout or LAYOUT
    known = load_map() if known is None else known
    by_id = {int(c["id"]): c for c in current}
    cats_by_name = {c["name"]: c for c in current if c["type"] == CATEGORY}
    actions = []
    for pos, (cat_key, cat_name, channels) in enumerate(layout):
        cat = cats_by_name.get(cat_name)
        if cat is None:
            actions.append({"op": "create_category", "key": cat_key, "name": cat_name, "position": pos})
        cat_id = int(cat["id"]) if cat else None
        for cpos, spec in enumerate(channels):
            # 1) 지난 적용에서 기억한 id  2) 같은 카테고리의 같은 이름  3) 없으면 새로 만든다
            existing = by_id.get(known.get(spec["key"]))
            if existing is None and cat_id is not None:
                existing = next((c for c in current if c.get("parent_id") and int(c["parent_id"]) == cat_id
                                 and c["name"] == spec["name"] and c["type"] == spec["type"]), None)
            if existing is None:
                actions.append({"op": "create", "key": spec["key"], "name": spec["name"], "type": spec["type"],
                                "parent": cat_key, "position": cpos, "ro": spec["ro"],
                                "topic": spec["topic"], "tags": spec["tags"]})
                continue
            cid = int(existing["id"])
            parent = int(existing["parent_id"]) if existing.get("parent_id") else None
            # 순서(position)는 비교하지 않는다 - 디스코드가 값을 다시 매겨서 매번 차이가 나 보이기
            # 때문. 순서는 apply 마지막에 한 번에 맞춘다.
            if cat_id is None or parent != cat_id:
                actions.append({"op": "move", "key": spec["key"], "id": cid, "name": existing["name"],
                                "parent": cat_key, "position": cpos})
            if existing["name"] != spec["name"]:
                actions.append({"op": "rename", "key": spec["key"], "id": cid,
                                "old": existing["name"], "name": spec["name"]})
            if spec["topic"]:
                tags = PROJECT_TAG_RE.findall(existing.get("topic") or "")
                want = " ".join([spec["topic"]] + tags)
                if existing.get("topic") != want:
                    actions.append({"op": "topic", "key": spec["key"], "id": cid, "topic": want})
    return actions


def describe(a):
    if a["op"] == "create_category":
        return f"카테고리 만들기   [{a['name']}]"
    if a["op"] == "create":
        ro = " (읽기 전용)" if a["ro"] else ""
        return f"채널 만들기       {a['parent']} / #{a['name']} [{TYPE_NAMES[a['type']]}]{ro}"
    if a["op"] == "move":
        return f"옮기기            #{a['name']} -> {a['parent']} (순서 {a['position']})"
    if a["op"] == "rename":
        return f"이름 바꾸기       #{a['old']} -> #{a['name']}"
    if a["op"] == "topic":
        return f"주제 설정         #{a['key']}"
    return str(a)


# ---- 디스코드 REST (운영 봇 토큰) ----

def load_env(path):
    env = {}
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k] = v.strip().strip('"')
    return env


class Api:
    def __init__(self, token):
        self.h = {"Authorization": "Bot " + token, "User-Agent": "DiscordBot (studio-layout, 1.0)",
                  "Content-Type": "application/json",
                  "X-Audit-Log-Reason": "discord_layout.py"}

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        for attempt in range(6):
            req = urllib.request.Request(API + path, data=data, headers=self.h, method=method)
            try:
                with urllib.request.urlopen(req) as r:
                    raw = r.read()
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as e:
                if e.code != 429 or attempt == 5:
                    raise
                # 채널 생성은 레이트 리밋이 빡빡하다 - 디스코드가 알려 준 시간만큼 기다렸다 재시도
                try:
                    wait = float(json.loads(e.read()).get("retry_after", 5))
                except Exception:
                    wait = 5.0
                print(f"  (레이트 리밋 - {wait:.1f}초 대기)", flush=True)
                time.sleep(wait + 0.5)


def apply(api, guild_id, actions, rio_user_id):
    cat_ids = {}
    current = api.call("GET", f"/guilds/{guild_id}/channels")
    names = {c["name"]: int(c["id"]) for c in current if c["type"] == CATEGORY}
    for key, name, _ in LAYOUT:
        if name in names:
            cat_ids[key] = names[name]
    for a in actions:
        if a["op"] == "create_category":
            c = api.call("POST", f"/guilds/{guild_id}/channels",
                         {"name": a["name"], "type": CATEGORY, "position": a["position"]})
            cat_ids[a["key"]] = int(c["id"])
    # 카테고리 순서 고정
    api.call("PATCH", f"/guilds/{guild_id}/channels",
             [{"id": str(cat_ids[k]), "position": i} for i, (k, _, _) in enumerate(LAYOUT) if k in cat_ids])
    for a in actions:
        if a["op"] == "create":
            body = {"name": a["name"], "type": a["type"], "parent_id": str(cat_ids[a["parent"]]),
                    "position": a["position"]}
            if a["topic"]:
                body["topic"] = a["topic"]
            if a["tags"]:
                body["available_tags"] = [{"name": t} for t in a["tags"]]
            if a["ro"]:
                body["permission_overwrites"] = [
                    {"id": str(guild_id), "type": 0, "deny": str(READ_ONLY_DENY), "allow": "0"},
                    {"id": str(rio_user_id), "type": 1, "allow": str(READ_ONLY_DENY), "deny": "0"},
                ]
            api.call("POST", f"/guilds/{guild_id}/channels", body)
        elif a["op"] == "move":
            # lock_permissions=False: 옮겨도 기존 채널 권한을 카테고리 권한으로 덮어쓰지 않음
            api.call("PATCH", f"/guilds/{guild_id}/channels",
                     [{"id": str(a["id"]), "parent_id": str(cat_ids[a["parent"]]),
                       "position": a["position"], "lock_permissions": False}])
        elif a["op"] == "rename":
            api.call("PATCH", f"/channels/{a['id']}", {"name": a["name"]})
        elif a["op"] == "topic":
            api.call("PATCH", f"/channels/{a['id']}", {"topic": a["topic"]})
    # 카테고리 안 채널 순서를 선언 순서대로 한 번에 맞춘다
    m = write_map(api.call("GET", f"/guilds/{guild_id}/channels"))
    order = [{"id": str(m[spec["key"]]), "position": i}
             for _, _, channels in LAYOUT for i, spec in enumerate(channels) if spec["key"] in m]
    if order:
        api.call("PATCH", f"/guilds/{guild_id}/channels", order)


def write_map(current, layout=None, known=None):
    """채널 키 -> id 표. 기억한 id가 아직 있으면 그대로, 없으면 같은 카테고리의 같은 이름으로 찾는다."""
    layout = layout or LAYOUT
    known = load_map() if known is None else known
    by_id = {int(c["id"]): c for c in current}
    cats = {c["name"]: int(c["id"]) for c in current if c["type"] == CATEGORY}
    out = {}
    for _, cat_name, channels in layout:
        for spec in channels:
            if known.get(spec["key"]) in by_id:
                out[spec["key"]] = known[spec["key"]]
                continue
            cat_id = cats.get(cat_name)
            hit = next((c for c in current if c.get("parent_id") and int(c["parent_id"]) == cat_id
                        and c["name"] == spec["name"]), None)
            if hit:
                out[spec["key"]] = int(hit["id"])
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    return out


def ops_env():
    path = studio_config.env_file_for("ops")
    if not path:
        raise SystemExit("운영(ops) 봇의 .env 파일을 찾지 못했습니다. setup_studio.py로 먼저 등록하세요.")
    return load_env(path)


def main(argv):
    env = ops_env()
    api = Api(env["DISCORD_TOKEN"])
    guild_id = int(env["GUILD_ID"])
    current = api.call("GET", f"/guilds/{guild_id}/channels")
    actions = plan(current)
    if not actions:
        print("이미 선언과 같습니다. 바꿀 것 없음.")
    for a in actions:
        print(describe(a))
    if "--apply" not in argv:
        print("\n(dry-run: 실제로 바꾸려면 --apply)")
        return
    rio_user_id = int(api.call("GET", "/users/@me")["id"])
    apply(api, guild_id, actions, rio_user_id)
    m = write_map(api.call("GET", f"/guilds/{guild_id}/channels"))
    print(f"\n적용 완료. 채널 표 {len(m)}개 -> {OUT_PATH}")


if __name__ == "__main__":
    main(sys.argv[1:])
