"""진행자 - #기획 채널에서 누가 언제 말하고 언제 멈출지를 코드로 정한다.

예전에는 봇마다 "답할까, 누구를 부를까, 멈출까"를 따로 판단했다(멘션 연쇄 + MAX_BOT_CHAIN).
그래서 모두 답하게 하면 끝없이 이어지고, 정지는 상한선에 부딪혀야만 일어났다.

이제는
- 사용자 메시지 하나 = 라운드 하나. 라운드마다 발언 예산(기본 3턴).
- 발언권(grant)은 진행자(운영 봇 프로세스)만 준다. AI 봇은 #기획 메시지에 직접 반응하지 않고,
  자기 이름으로 된 발언권을 DB에서 받아 갈 때만 말한다.
- 봇은 답 끝에 다음 발언자를 "제안"만 한다: [다음: 설계 봇 | 이유] / [다음: 사용자 | 질문] / [끝].
  실제로 넘길지는 decide_next()의 규칙이 정한다.
- 사용자가 새 메시지를 쓰면 진행 중인 라운드는 즉시 끝나고(늦게 도착한 답은 버린다) 새 라운드가 열린다.

상태는 전부 studio.db(서버 안)에 있다. 운영 봇과 AI 봇 세 프로세스가 같은 DB를 읽고 쓴다.
"""
import re
import time

import studio_config
import studio_events as ev

# 발언자 = AI 역할 봇들의 이름(studio.json). 첫 발언 기본값은 기획(planner) 역할.
SPEAKERS = studio_config.ai_names()
DEFAULT_FIRST = studio_config.name("planner")
HUMAN = studio_config.human()
DEFAULT_BUDGET = 3
MAX_BUDGET = 8
# 발언권을 받고 이 시간 안에 끝내지 못하면 라운드를 끝낸다(bot.py TASK_TIMEOUT 30분 + 여유)
TURN_TIMEOUT = 1800 + 120

_SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL,
    trigger_message_id INTEGER NOT NULL,
    budget INTEGER NOT NULL,
    turns_used INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    end_reason TEXT,
    created_ts REAL NOT NULL,
    ended_ts REAL
);
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    speaker TEXT NOT NULL,
    trigger_message_id INTEGER NOT NULL,
    is_last INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'granted',
    granted_ts REAL NOT NULL,
    started_ts REAL,
    finished_ts REAL,
    reply_message_id INTEGER,
    next_speaker TEXT,
    next_reason TEXT,
    processed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS channel_settings (
    channel_id INTEGER PRIMARY KEY,
    next_budget INTEGER
);
"""

FOOTER_RE = re.compile(
    r"\n?[ \t]*\[\s*(?:다음\s*[:：]\s*(?P<name>[^\]|]+?)\s*(?:\|\s*(?P<reason>[^\]]*?)\s*)?|(?P<end>끝))\s*\][ \t]*\s*$"
)


def connect(db_path=None):
    conn = ev.connect(db_path)
    conn.executescript(_SCHEMA)
    return conn


# 프로젝트 포럼 = 이 태그를 전부 가진 포럼(bot.py PROJECT_TAG_NAMES와 같은 기준).
PROJECT_TAG_NAMES = ["코어 시스템", "콘텐츠 시스템", "유틸리티 시스템", "아트&그래픽"]


def is_project_forum(forum):
    tags = getattr(forum, "available_tags", None)
    if tags is None:  # 포럼이 아닌 채널(텍스트 채널 등)에는 available_tags가 없다
        return False
    names = {t.name for t in tags}
    return all(n in names for n in PROJECT_TAG_NAMES)


def is_conducted(channel, conducted_ids):
    """진행자가 발언권을 나누는 곳인가: 선언된 채널(#기획) 또는 프로젝트 포럼의 스레드."""
    if getattr(channel, "id", None) in conducted_ids:
        return True
    return is_project_forum(getattr(channel, "parent", None))


# ---- 순수 함수 ----

def parse_footer(text):
    """답 끝의 다음 발언자 줄을 떼어 낸다. -> (본문, 다음 발언자 or None, 이유)

    줄이 없으면 다음 발언자는 None = 사용자 차례(가장 안전한 기본값: 저절로 이어지지 않는다).
    """
    m = FOOTER_RE.search(text or "")
    if not m:
        return (text or "").strip(), None, None
    body = text[:m.start()].rstrip()
    if m.group("end"):
        return body, "끝", None
    name = m.group("name").strip().lstrip("@").strip()
    return body, name, (m.group("reason") or "").strip() or None


def decide_next(speaker, next_speaker, turns_used, budget, failed=False):
    """한 턴이 끝났을 때 진행자가 할 일. -> ("grant", 이름) 또는 ("end", 이유)"""
    if failed:
        return ("end", "failed")
    if next_speaker in (None, HUMAN, "끝"):
        return ("end", "handoff")
    if next_speaker not in SPEAKERS:
        return ("end", "invalid_next")
    if next_speaker == speaker:
        return ("end", "same_speaker")
    if turns_used >= budget:
        return ("end", "budget")
    return ("grant", next_speaker)


def pick_first_speaker(text, mentioned_names):
    """라운드의 첫 발언자: 멘션한 봇 > 메시지 첫머리에 부른 이름 > 기획 봇."""
    for n in mentioned_names:
        if n in SPEAKERS:
            return n
    head = (text or "").strip()[:12]
    for n in SPEAKERS:
        if head.startswith(n):
            return n
    return DEFAULT_FIRST


def grant_note(turn, budget, speaker):
    others = ", ".join(n for n in SPEAKERS if n != speaker)
    lines = [
        f"[진행자 안내] 여기는 #기획이고, 진행자가 발언권을 나눠 준다. 지금은 라운드의 {turn['seq']}/{budget}번째 "
        f"발언이고 발언권은 너({speaker})에게 있다.",
        f"- 바로 앞 메시지({HUMAN} 또는 다른 AI)에 이어서 답해라. 앞에서 정해진 내용은 다시 묻지 말고 이어받아라.",
        "- 다른 AI를 @멘션해서 부르지 마라. 멘션으로는 아무도 깨어나지 않는다. 다음 발언자는 아래 줄로 제안만 "
        "한다(실제로 넘길지는 진행자가 정한다). 역할 규칙상 다른 AI에게 일을 넘겨야 하면(예: 문서 담당에게 "
        "handoff 문서 정리) 본문에 요청 내용과 파일 경로를 쓰고, 마지막 줄을 [다음: 그 이름 | 이유]로 붙여라.",
        "- 답의 맨 마지막 줄에 정확히 하나만 붙여라:",
        f"  [다음: 이름 | 넘기는 이유]  (이름은 {others} 중 한 명 - 그 사람이 이어 말하는 게 확실히 나을 때만)",
        f"  [다음: {HUMAN} | {HUMAN}에게 묻는 질문 하나]  ({HUMAN}의 결정·취향이 필요할 때)",
        "  [끝]  (이 주제에서 더 할 말이 없을 때)",
    ]
    if turn["is_last"]:
        lines.append(
            f"- 이번이 이 라운드의 마지막 발언이다. 이번 라운드에서 나온 것을 3줄 이내로 정리하고, "
            f"{HUMAN}에게 질문 하나로 마무리한 뒤 [다음: {HUMAN} | 그 질문]으로 끝내라."
        )
    return "\n".join(lines)


# ---- DB 조작 ----

def _grant(conn, round_id, speaker, trigger_message_id, now):
    r = conn.execute("SELECT budget, turns_used FROM rounds WHERE id = ?", (round_id,)).fetchone()
    used = r["turns_used"] + 1
    conn.execute("UPDATE rounds SET turns_used = ? WHERE id = ?", (used, round_id))
    return conn.execute(
        "INSERT INTO turns (round_id, seq, speaker, trigger_message_id, is_last, granted_ts)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (round_id, used, speaker, trigger_message_id, 1 if used >= r["budget"] else 0, now),
    ).lastrowid


def _end(conn, round_id, status, reason, now):
    conn.execute("UPDATE rounds SET status = ?, end_reason = ?, ended_ts = ? WHERE id = ? AND status = 'active'",
                 (status, reason, now, round_id))
    conn.execute("UPDATE turns SET status = 'cancelled', processed = 1"
                 " WHERE round_id = ? AND status IN ('granted', 'running')", (round_id,))


def start_round(channel_id, trigger_message_id, first_speaker, db_path=None, now=None):
    """사용자 메시지로 새 라운드를 연다. 같은 채널의 진행 중 라운드는 끊는다(끼어들기)."""
    now = now or time.time()
    conn = connect(db_path)
    try:
        with conn:
            for r in conn.execute("SELECT id FROM rounds WHERE channel_id = ? AND status = 'active'",
                                  (channel_id,)).fetchall():
                _end(conn, r["id"], "interrupted", "human_message", now)
            s = conn.execute("SELECT next_budget FROM channel_settings WHERE channel_id = ?",
                             (channel_id,)).fetchone()
            budget = s["next_budget"] if s and s["next_budget"] else DEFAULT_BUDGET
            conn.execute("UPDATE channel_settings SET next_budget = NULL WHERE channel_id = ?", (channel_id,))
            rid = conn.execute(
                "INSERT INTO rounds (channel_id, trigger_message_id, budget, created_ts) VALUES (?, ?, ?, ?)",
                (channel_id, trigger_message_id, budget, now),
            ).lastrowid
            _grant(conn, rid, first_speaker, trigger_message_id, now)
        return rid
    finally:
        conn.close()


def set_budget(channel_id, budget, db_path=None):
    """/토론 N: 진행 중 라운드가 있으면 그 예산을 바꾸고, 없으면 다음 라운드에 적용."""
    budget = max(1, min(MAX_BUDGET, int(budget)))
    conn = connect(db_path)
    try:
        with conn:
            r = conn.execute("SELECT id, turns_used FROM rounds WHERE channel_id = ? AND status = 'active'",
                             (channel_id,)).fetchone()
            if r:
                conn.execute("UPDATE rounds SET budget = ? WHERE id = ?", (max(budget, r["turns_used"]), r["id"]))
                return "current", max(budget, r["turns_used"])
            conn.execute("INSERT INTO channel_settings (channel_id, next_budget) VALUES (?, ?)"
                         " ON CONFLICT(channel_id) DO UPDATE SET next_budget = excluded.next_budget",
                         (channel_id, budget))
            return "next", budget
    finally:
        conn.close()


def claim_grant(speaker, db_path=None, now=None):
    """이 봇 앞으로 온 발언권 하나를 가져간다(없으면 None). 같은 발언권을 두 번 가져가지 않는다."""
    now = now or time.time()
    conn = connect(db_path)
    try:
        with conn:
            t = conn.execute(
                "SELECT t.*, r.budget, r.channel_id FROM turns t JOIN rounds r ON r.id = t.round_id"
                " WHERE t.speaker = ? AND t.status = 'granted' AND r.status = 'active' ORDER BY t.id LIMIT 1",
                (speaker,),
            ).fetchone()
            if not t:
                return None
            n = conn.execute("UPDATE turns SET status = 'running', started_ts = ? WHERE id = ? AND status = 'granted'",
                             (now, t["id"])).rowcount
            return dict(t) if n == 1 else None
    finally:
        conn.close()


def turn_active(turn_id, db_path=None):
    """답을 올리기 직전에 확인: 사용자가 끼어들어 라운드가 끝났으면 False -> 답을 버린다."""
    conn = connect(db_path)
    try:
        r = conn.execute("SELECT t.status AS ts, r.status AS rs FROM turns t JOIN rounds r ON r.id = t.round_id"
                         " WHERE t.id = ?", (turn_id,)).fetchone()
        return bool(r) and r["ts"] == "running" and r["rs"] == "active"
    finally:
        conn.close()


def finish_turn(turn_id, ok, reply_message_id=None, next_speaker=None, next_reason=None, db_path=None, now=None):
    now = now or time.time()
    conn = connect(db_path)
    try:
        with conn:
            conn.execute(
                "UPDATE turns SET status = ?, finished_ts = ?, reply_message_id = ?, next_speaker = ?, next_reason = ?"
                " WHERE id = ? AND status = 'running'",
                ("done" if ok else "failed", now, reply_message_id, next_speaker, next_reason, turn_id),
            )
    finally:
        conn.close()


def step(db_path=None, now=None):
    """진행자 한 박자: 끝난 턴을 보고 다음 발언권을 주거나 라운드를 끝낸다. -> 일어난 일 목록"""
    now = now or time.time()
    actions = []
    conn = connect(db_path)
    try:
        with conn:
            # 너무 오래 걸리는 턴은 실패로 본다(봇 프로세스가 죽었거나 멈춘 경우)
            conn.execute("UPDATE turns SET status = 'failed', finished_ts = ?"
                         " WHERE status IN ('granted', 'running') AND granted_ts < ?", (now, now - TURN_TIMEOUT))
            rows = conn.execute(
                "SELECT t.*, r.budget, r.turns_used, r.channel_id, r.status AS round_status FROM turns t"
                " JOIN rounds r ON r.id = t.round_id WHERE t.processed = 0 AND t.status IN ('done', 'failed')"
                " ORDER BY t.id"
            ).fetchall()
            for t in rows:
                conn.execute("UPDATE turns SET processed = 1 WHERE id = ?", (t["id"],))
                if t["round_status"] != "active":
                    continue
                what, arg = decide_next(t["speaker"], t["next_speaker"], t["turns_used"], t["budget"],
                                        failed=t["status"] == "failed")
                if what == "grant":
                    trigger = t["reply_message_id"] or t["trigger_message_id"]
                    _grant(conn, t["round_id"], arg, trigger, now)
                    actions.append({"type": "granted", "round_id": t["round_id"], "speaker": arg,
                                    "channel_id": t["channel_id"]})
                else:
                    _end(conn, t["round_id"], "failed" if arg == "failed" else "done", arg, now)
                    actions.append({"type": "ended", "round_id": t["round_id"], "reason": arg,
                                    "speaker": t["speaker"], "channel_id": t["channel_id"]})
    finally:
        conn.close()
    return actions
