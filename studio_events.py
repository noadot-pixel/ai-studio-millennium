"""스튜디오 이벤트 저장소 - 서버 안에서 일어난 일의 원본 기록.

원칙: 모든 작업(오케스트레이터, 헬스체크, git 훅, 봇)은 디스코드에 직접 쓰지 않고 여기에
이벤트를 남기기만 한다. 디스코드는 이 기록을 읽어서 보여 주는 창(publisher)일 뿐이라,
디스코드가 죽거나 채널을 바꿔도 작업은 그대로 돌고 기록도 남는다. publisher는 마지막으로
보낸 이벤트 id(cursor)부터 이어서 읽는다.

라우팅(어떤 이벤트가 어느 채널로 가는지)도 여기 한 곳에서 정한다. 채널 키는
discord_layout.py의 키와 같다.
"""
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB = os.path.join(HERE, "runtime", "studio.db")

# 낮은 것부터. debug는 기록만 하고 디스코드에는 안 보낸다.
SEVERITIES = ["debug", "info", "notice", "warn", "error", "action"]

# 이벤트 종류의 앞부분(점 앞) -> 기본 채널 키
KIND_ROUTES = {
    "harness": "harness-log",   # 오케스트레이터 단계 기록
    "card": "cards",            # 작업 카드 상태 변화 (포럼 글/태그)
    "git": "git",
    "deploy": "deploy",
    "service": "service-status",  # 서비스 up/down 변화
    "anomaly": "anomalies",     # 예외·트레이스백·이상 응답
    "quota": "quota",           # 구독 한도 일시정지/재개
    "audit": "audit",           # 디스코드 설정 변경, 승인 기록
    "approval": "approvals",    # 사람 승인이 필요한 요청 (버튼)
}
# 이 심각도 이상이면 기본 채널과 별도로 #알림에도 보낸다(휴대폰 알림용으로 이 채널만 켜 두면 됨).
NOTIFY_FROM = "notice"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    severity TEXT NOT NULL,
    project TEXT,
    ref TEXT,
    text TEXT NOT NULL,
    data TEXT,
    fingerprint TEXT
);
CREATE INDEX IF NOT EXISTS events_fp ON events(fingerprint);
CREATE TABLE IF NOT EXISTS cursors (
    name TEXT PRIMARY KEY,
    last_id INTEGER NOT NULL
);
-- 사람 승인(G1~G4). 결정은 디스코드 버튼으로만 기록된다(publisher가 서버 주인인지 확인).
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    gate TEXT NOT NULL,
    project TEXT,
    ref TEXT,
    title TEXT NOT NULL,
    detail TEXT,
    content_hash TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    requested_ts REAL NOT NULL,
    decided_ts REAL,
    decided_by TEXT
);
-- publisher가 디스코드 쪽에서 다시 찾아야 하는 메시지/스레드 id
CREATE TABLE IF NOT EXISTS pub_messages (
    key TEXT PRIMARY KEY,
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    first_ts REAL,
    last_ts REAL
);
"""


def connect(db_path=None):
    path = db_path or os.getenv("STUDIO_DB", DEFAULT_DB)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")  # 여러 프로세스가 동시에 쓰고 publisher가 읽는다
    conn.executescript(_SCHEMA)
    return conn


def emit(kind, text, *, source, severity="info", project=None, ref=None, data=None,
         fingerprint=None, db_path=None):
    """이벤트 하나를 남기고 id를 돌려준다. 디스코드 연결과 무관하게 항상 성공해야 하는 경로."""
    if severity not in SEVERITIES:
        raise ValueError(f"알 수 없는 severity: {severity}")
    if "." not in kind:
        raise ValueError(f"kind는 '분류.동작' 형식이어야 함: {kind}")
    conn = connect(db_path)
    try:
        with conn:
            cur = conn.execute(
                "INSERT INTO events (ts, source, kind, severity, project, ref, text, data, fingerprint)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (time.time(), source, kind, severity, project, ref, text,
                 json.dumps(data, ensure_ascii=False) if data is not None else None, fingerprint),
            )
        return cur.lastrowid
    finally:
        conn.close()


def routes_for(kind, severity):
    """이 이벤트를 보여 줄 채널 키 목록. debug나 모르는 분류는 빈 목록(기록만)."""
    if severity == "debug":
        return []
    keys = []
    base = KIND_ROUTES.get(kind.split(".", 1)[0])
    if base:
        keys.append(base)
    if SEVERITIES.index(severity) >= SEVERITIES.index(NOTIFY_FROM) and "notify" not in keys:
        keys.append("notify")
    return keys


def fetch_after(cursor_name, limit=100, db_path=None):
    """cursor 이후의 이벤트를 오래된 순으로. 보낸 뒤 advance()로 커서를 옮긴다."""
    conn = connect(db_path)
    try:
        row = conn.execute("SELECT last_id FROM cursors WHERE name = ?", (cursor_name,)).fetchone()
        last = row["last_id"] if row else 0
        return [dict(r) for r in conn.execute(
            "SELECT * FROM events WHERE id > ? ORDER BY id LIMIT ?", (last, limit))]
    finally:
        conn.close()


def advance(cursor_name, last_id, db_path=None):
    conn = connect(db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO cursors (name, last_id) VALUES (?, ?)"
                " ON CONFLICT(name) DO UPDATE SET last_id = MAX(last_id, excluded.last_id)",
                (cursor_name, last_id),
            )
    finally:
        conn.close()


# ---- 승인 ----

GATES = {"G1": "기획 확정", "G2": "생산 승인", "G3": "마일스톤 검수", "G4": "배포"}


def request_approval(gate, title, *, source, project=None, ref=None, detail=None,
                     content_hash=None, db_path=None):
    """승인 요청을 만들고 #승인-대기에 버튼으로 뜨게 한다. 돌려준 id로 get_approval()을 확인한다."""
    if gate not in GATES:
        raise ValueError(f"알 수 없는 관문: {gate}")
    conn = connect(db_path)
    try:
        with conn:
            aid = conn.execute(
                "INSERT INTO approvals (gate, project, ref, title, detail, content_hash, requested_ts)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (gate, project, ref, title, detail, content_hash, time.time()),
            ).lastrowid
    finally:
        conn.close()
    emit(f"approval.{gate.lower()}", title, source=source, severity="action", project=project, ref=ref,
         data={"approval_id": aid, "gate": gate, "detail": detail, "content_hash": content_hash},
         db_path=db_path)
    return aid


def get_approval(aid, db_path=None):
    conn = connect(db_path)
    try:
        row = conn.execute("SELECT * FROM approvals WHERE id = ?", (aid,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def decide_approval(aid, status, decided_by, db_path=None):
    """대기 중인 승인만 결정한다. 이미 결정됐거나 없으면 False(두 번 누르기·뒤늦은 클릭 방지)."""
    if status not in ("approved", "rejected"):
        raise ValueError(status)
    conn = connect(db_path)
    try:
        with conn:
            n = conn.execute(
                "UPDATE approvals SET status = ?, decided_ts = ?, decided_by = ?"
                " WHERE id = ? AND status = 'pending'",
                (status, time.time(), str(decided_by), aid),
            ).rowcount
        return n == 1
    finally:
        conn.close()


# ---- 오류를 이벤트로 ----

def fingerprint_of(text):
    """같은 오류를 한 묶음으로 보기 위한 지문. 숫자·16진수·따옴표 안 값은 지워서
    id나 시각만 다른 같은 오류가 같은 지문이 되게 한다."""
    norm = re.sub(r"0x[0-9a-fA-F]+|\d+", "#", text)
    norm = re.sub(r"'[^']*'|\"[^\"]*\"", "'…'", norm)
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


class EventLogHandler(logging.Handler):
    """ERROR 이상 로그를 anomaly 이벤트로 남기는 로깅 핸들러. 봇 로거에 붙인다.
    여기서 실패해도 원래 로깅/봇 동작은 절대 방해하지 않는다."""

    def __init__(self, source, db_path=None):
        super().__init__(level=logging.ERROR)
        self.source = source
        self.db_path = db_path

    def emit(self, record):
        try:
            # 첫 줄만 쓴다. 로그 본문 뒤쪽에는 CLI stderr(= 시스템 프롬프트 전문) 같은, 서버
            # 로그에만 남기고 디스코드에는 절대 올리면 안 되는 내용이 붙어 있을 수 있다
            # (bot.py _cli_error_text). 전문은 logs/<봇>.log에서 본다.
            lines = record.getMessage().strip().splitlines()
            msg = (lines[0] if lines else "")[:300]
            tb = None
            head = msg
            if record.exc_info:
                # 예외 메시지도 stderr 전문을 품을 수 있어서(SDK 프로세스 오류 등) 첫 줄 200자만.
                # 스택 프레임(파일·줄 번호·코드)은 그대로 첨부한다.
                exc = record.exc_info[1]
                elines = str(exc).strip().splitlines()
                last = f"{type(exc).__name__}: {(elines[0] if elines else '')[:200]}"
                tb = "".join(traceback.format_tb(record.exc_info[2])) + last
                head = f"{msg} - {last}"
                fp_src = f"{self.source}|{type(record.exc_info[1]).__name__}|{record.pathname}:{record.lineno}"
            else:
                fp_src = f"{self.source}|{msg}"
            emit("anomaly.error", head, source=self.source, severity="error",
                 data={"traceback": tb} if tb else None, fingerprint=fingerprint_of(fp_src),
                 db_path=self.db_path)
        except Exception:
            pass
