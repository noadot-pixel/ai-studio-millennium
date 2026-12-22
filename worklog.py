"""프로젝트별 작업 기록(WORKLOG) - 봇이 "기억나면 적는" 인계문서가 아니라, 코드가 매 턴 자동으로 쌓는 기록.

배경: 사용자가 "전부 만들어줘"라고 하면 대화가 도중에 끊기거나, 그 뒤 대화 내용이 포럼에만 남고
사라지는 일이 있었다. 봇의 페르소나 지침(=다짐)은 흔들리므로, 기록은 코드가 쓰고 봇은 그 기록을
프롬프트로 받아 이어서 일한다.

저장 위치: projects/<이름>/.worklog/turns.jsonl  (한 줄 = 이벤트 하나, 추가만 하고 수정하지 않음)
  {"e":"start","id":N,"ts":...,"bot":"기획 봇","where":"채널이름","req":"요청 앞부분"}
  {"e":"end","id":N,"ts":...,"status":"done|aborted|skip","reply":"...","files":[...],"forum":[...],"note":"..."}
  {"e":"close","id":N,"ts":...,"by":"봇 또는 사람"}   # 중단 항목을 이어서 끝냈다는 표시

'작업 항목'은 별도 저장소 없이 이 이벤트들을 접어서(fold) 만든다:
  - 파일이 바뀌었거나 포럼에 글이 올라간 턴  -> 항목(완료)
  - 타임아웃/오류/재시작으로 끊긴 턴          -> 항목(중단) - 닫히기 전까지 다음 대화 프롬프트에 자동 삽입
"""

import datetime
import fcntl
import json
import os
import re

KST = datetime.timezone(datetime.timedelta(hours=9))

WORKLOG_DIR = ".worklog"
TURNS_FILE = "turns.jsonl"
CURSOR_FILE = "summary_cursor"
OWNER_FILE = "owner"
STATUS_FILE = "STATUS.md"

REQ_MAX = 600
REPLY_HEAD = 1000
REPLY_TAIL = 500

SNAPSHOT_SKIP_DIRS = {WORKLOG_DIR, "forum", "inputs", ".git", "__pycache__", "node_modules", "venv", ".venv"}
SNAPSHOT_SKIP_FILES = {".dev_unlocked", "STATUS.md", "STATUS.md.tmp"}  # STATUS.md는 담당 봇의 자동 요약이 쓴다(턴의 변경이 아님)
SNAPSHOT_MAX_FILES = 5000

RUNNING_MAX_AGE = 35 * 60      # 시작 후 이 시간이 지나도록 안 끝난 '진행중'은 죽은 것으로 본다(TASK_TIMEOUT 30분+여유)
ABORTED_MAX_AGE = 3 * 24 * 3600  # 중단 항목은 이만큼 지나면 프롬프트에서 뺀다(닫지는 않음)
NUDGE_AFTER_SECONDS = 6 * 3600    # 중단된 지 이만큼 지나도록 안 이어지면, 계속할지 접을지 먼저 여쭤본다
NUDGE_COOLDOWN_SECONDS = 12 * 3600  # 한 번 여쭤봤으면 이만큼은 다시 안 물어본다(매번 캐묻지 않게)
IDLE_SECONDS = 30 * 60         # 마지막 활동 후 이만큼 조용하면 세션이 끝난 것으로 보고 요약한다
FORCE_BATCH = 15               # 조용해지지 않아도 미요약 턴이 이만큼 쌓이면 요약한다
SUMMARY_BATCH = 25             # 요약 한 번에 넣는 최대 턴 수(넘치면 오래된 것부터 나눠서 처리)
STATUS_CONTEXT_MAX = 2500
NO_FORUM_NUDGE_AFTER = 4       # 포럼/결정 기록 없이 이만큼 턴이 연속되면 "정리할 때 아닌지" 신호를 준다
NO_FORUM_NUDGE_COOLDOWN = 3    # 한 번 신호를 준 뒤, 최소 이만큼 턴이 더 쌓여야 다시 신호(매턴 반복 방지)
FORUM_NUDGE_STATE_FILE = "forum_nudge_state"

ITEM_DONE_RE = re.compile(r"\[ITEM_DONE\s+#?(\d+)\]")


def _dir(project_path):
    path = os.path.join(project_path, WORKLOG_DIR)
    os.makedirs(path, exist_ok=True)
    return path


def _turns_path(project_path):
    return os.path.join(_dir(project_path), TURNS_FILE)


def now_ts():
    return datetime.datetime.now(KST).timestamp()


def fmt_ts(ts):
    return datetime.datetime.fromtimestamp(ts, KST).strftime("%m/%d %H:%M")


def _clip(text, n):
    text = (text or "").strip()
    return text if len(text) <= n else text[:n] + "…"


def _clip_reply(text):
    text = (text or "").strip()
    if len(text) <= REPLY_HEAD + REPLY_TAIL:
        return text
    return text[:REPLY_HEAD] + "\n…(중략)…\n" + text[-REPLY_TAIL:]


def _read_events(project_path):
    path = os.path.join(project_path, WORKLOG_DIR, TURNS_FILE)  # 읽기만 할 땐 폴더를 만들지 않는다
    if not os.path.isfile(path):
        return []
    events = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue  # 쓰다가 끊긴 줄이 있어도 나머지 기록은 살린다
    return events


def _append(project_path, event, assign_id=False):
    """추가 전용 + 파일 락 - 봇 4개가 같은 프로젝트에 동시에 쓸 수 있다.
    assign_id면 락을 잡은 채로 다음 번호를 정해서 번호 충돌을 막는다."""
    path = _turns_path(project_path)
    with open(path, "a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            if assign_id:
                f.seek(0)
                last = 0
                for line in f:
                    try:
                        last = max(last, int(json.loads(line).get("id", 0)))
                    except (json.JSONDecodeError, ValueError, AttributeError):
                        continue
                event["id"] = last + 1
            f.seek(0, os.SEEK_END)
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
            f.flush()
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
    return event.get("id")


def start_turn(project_path, bot, where, request):
    return _append(
        project_path,
        {"e": "start", "ts": now_ts(), "bot": bot, "where": where, "req": _clip(request, REQ_MAX)},
        assign_id=True,
    )


def end_turn(project_path, turn_id, status, reply="", files=None, forum=None, decisions=None, note=""):
    _append(project_path, {
        "e": "end", "id": turn_id, "ts": now_ts(), "status": status,
        "reply": _clip_reply(reply), "files": list(files or [])[:30], "forum": list(forum or [])[:10],
        "decisions": list(decisions or [])[:10], "note": note,
    })


def close_item(project_path, turn_id, by):
    _append(project_path, {"e": "close", "id": turn_id, "ts": now_ts(), "by": by})


def load_turns(project_path):
    """이벤트를 턴 단위로 접는다. 반환: id 순서의 dict 리스트.
    status: running(끝 이벤트 없음) / done / aborted / skip. closed: 닫힌 시각 또는 None."""
    turns = {}
    for ev in _read_events(project_path):
        tid = ev.get("id")
        if tid is None:
            continue
        t = turns.setdefault(tid, {"id": tid, "status": "running", "files": [], "forum": [], "decisions": [], "closed": None, "last_nudge": None})
        kind = ev.get("e")
        if kind == "start":
            t.update(start_ts=ev.get("ts"), bot=ev.get("bot"), where=ev.get("where"), req=ev.get("req", ""))
        elif kind == "end":
            t.update(end_ts=ev.get("ts"), status=ev.get("status", "done"), reply=ev.get("reply", ""),
                     files=ev.get("files", []), forum=ev.get("forum", []), decisions=ev.get("decisions", []),
                     note=ev.get("note", ""))
        elif kind == "close":
            t["closed"] = ev.get("ts")
            t["closed_by"] = ev.get("by")
        elif kind == "nudge":
            t["last_nudge"] = ev.get("ts")
    return [turns[k] for k in sorted(turns)]


def is_item(turn):
    """작업 항목 = 뭔가 바뀌었거나(파일/포럼/결정), 끊긴 턴. 순수 대화 턴은 한 줄 기록만 남고 항목이 아니다."""
    if turn["status"] in ("aborted",):
        return True
    return turn["status"] == "done" and bool(turn["files"] or turn["forum"] or turn["decisions"])


def sweep_stale(project_path, bot):
    """프로세스가 재시작되면 끝 이벤트 없이 남은 자기 턴은 죽은 것이다 -> 중단으로 기록."""
    n = 0
    for t in load_turns(project_path):
        if t["status"] == "running" and t.get("bot") == bot:
            end_turn(project_path, t["id"], "aborted", note="봇이 재시작되어 중단됨")
            n += 1
    return n


def mark_nudged(project_path, turn_id):
    _append(project_path, {"e": "nudge", "id": turn_id, "ts": now_ts()})


def due_nudges(project_path, now=None):
    """오랫동안 안 이어진 중단 항목 - 다음 답변에서 "계속할까요, 접을까요?" 하고 대화로 물어보라고
    지시할 대상. 명령어가 아니라 대화 속 확인 절차로 처리하기 위한 목록(호출자가 mark_nudged로 닫는다)."""
    now = now or now_ts()
    out = []
    for t in load_turns(project_path):
        if t["status"] != "aborted" or t["closed"]:
            continue
        age = now - (t.get("end_ts") or 0)
        if age < NUDGE_AFTER_SECONDS or age > ABORTED_MAX_AGE:
            continue
        if t.get("last_nudge") and now - t["last_nudge"] < NUDGE_COOLDOWN_SECONDS:
            continue
        out.append(t)
    return out


def open_items(project_path, now=None):
    """프롬프트에 넣을 '아직 안 끝난 일': 다른 봇이 지금 진행 중인 것 + 닫히지 않은 중단 항목."""
    now = now or now_ts()
    running, aborted = [], []
    for t in load_turns(project_path):
        if t["status"] == "running" and now - (t.get("start_ts") or 0) < RUNNING_MAX_AGE:
            running.append(t)
        elif t["status"] == "aborted" and not t["closed"] and now - (t.get("end_ts") or 0) < ABORTED_MAX_AGE:
            aborted.append(t)
    return running, aborted[-5:]


# ---------------------------------------------------------------- 포럼 공백 신호 (N턴째 기록 없음)
# "재미 근거가 정리됐다고 판단되면 포럼에 기록하라"는 순수 판단 조항이 실제로는 잘 작동하지 않았다
# (실제 로그로 확인: 한 주제로 10턴 넘게 이어져도 FORUM_POST/DECISION이 0건). 강제하지 않고, 코드가
# 센 사실("N턴째 기록 없음")만 알려줘서 판단할 재료를 보태는 넛지 - 중단 작업 넛지와 같은 철학.
# 턴 id가 아니라 "최근 스트릭이 몇이었는지"를 별도 파일에 저장해 쿨다운을 관리한다(turns.jsonl의
# id 공간을 어지럽히지 않기 위해 - 그 파일은 실제 턴만 있어야 open_items 등이 안 헷갈린다).

def _trailing_turns_without_output(project_path):
    """가장 최근 '완료' 턴부터 거슬러 올라가며, 포럼 등록도 결정 기록도 없는 턴이 몇 개 연속됐는지
    센다. 중단/스킵 턴은 세지도 끊지도 않고 그냥 건너뛴다(다른 신호가 이미 다루는 영역)."""
    streak = 0
    for t in reversed(load_turns(project_path)):
        if t["status"] != "done":
            continue
        if t["forum"] or t["decisions"]:
            break
        streak += 1
    return streak


def _read_forum_nudge_state(project_path):
    path = os.path.join(project_path, WORKLOG_DIR, FORUM_NUDGE_STATE_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            return int(f.read().strip() or 0)
    except (OSError, ValueError):
        return 0


def mark_forum_silence_nudged(project_path, streak):
    with open(os.path.join(_dir(project_path), FORUM_NUDGE_STATE_FILE), "w", encoding="utf-8") as f:
        f.write(str(streak))


def forum_silence_nudge(project_path):
    """조건을 넘고 쿨다운도 지났으면 연속 턴 수를, 아니면 None을 돌려준다(호출자가 판단에 쓰고
    mark_forum_silence_nudged로 쿨다운을 갱신한다)."""
    streak = _trailing_turns_without_output(project_path)
    if streak < NO_FORUM_NUDGE_AFTER:
        return None
    if streak < _read_forum_nudge_state(project_path) + NO_FORUM_NUDGE_COOLDOWN:
        return None
    return streak


# ---------------------------------------------------------------- 폴더 스냅샷 (바뀐 파일 감지)

def snapshot(project_path):
    snap = {}
    if not os.path.isdir(project_path):
        return snap
    for root, dirs, files in os.walk(project_path):
        dirs[:] = [d for d in dirs if d not in SNAPSHOT_SKIP_DIRS]
        for name in files:
            if name in SNAPSHOT_SKIP_FILES:
                continue
            p = os.path.join(root, name)
            try:
                st = os.stat(p)
            except OSError:
                continue
            snap[os.path.relpath(p, project_path)] = (st.st_mtime_ns, st.st_size)
            if len(snap) >= SNAPSHOT_MAX_FILES:
                return snap
    return snap


def diff_snapshots(before, after):
    changed = [f"+{p}" if p not in before else f"~{p}" for p, v in after.items() if before.get(p) != v]
    changed += [f"-{p}" for p in before if p not in after]
    return sorted(changed, key=lambda s: s[1:])


# ---------------------------------------------------------------- 담당 봇 / 요약 커서

def get_owner(project_path, dev_unlocked):
    """프로젝트 상태 요약(STATUS.md)을 맡는 봇. 기록 자체는 누가 답하든 코드가 쓰고, 담당은 요약만 한다.
    기본값: 기획 단계=기획 봇(대화를 가장 많이 받음), 개발 승인 후=설계 봇. /프로젝트담당으로 고정 가능."""
    path = os.path.join(project_path, WORKLOG_DIR, OWNER_FILE)
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            v = f.read().strip()
        if v:
            return v
    import studio_config
    return studio_config.name("architect") if dev_unlocked else studio_config.name("planner")


def set_owner(project_path, owner):
    path = os.path.join(project_path, WORKLOG_DIR, OWNER_FILE)
    if owner in (None, "", "자동"):
        if os.path.isfile(path):
            os.remove(path)
        return
    _dir(project_path)
    with open(path, "w", encoding="utf-8") as f:
        f.write(owner)


def _cursor(project_path):
    path = os.path.join(project_path, WORKLOG_DIR, CURSOR_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            return int(f.read().strip() or 0)
    except (OSError, ValueError):
        return 0


def mark_summarized(project_path, last_id):
    with open(os.path.join(_dir(project_path), CURSOR_FILE), "w", encoding="utf-8") as f:
        f.write(str(last_id))


def pending_turns(project_path):
    """아직 STATUS.md에 반영 안 된 끝난 턴(skip 제외), 오래된 것부터."""
    cur = _cursor(project_path)
    return [t for t in load_turns(project_path)
            if t["id"] > cur and t["status"] in ("done", "aborted")]


def summary_due(project_path, now=None):
    """세션이 끝났거나(30분 공백) 너무 많이 쌓였으면 요약할 때."""
    now = now or now_ts()
    turns = pending_turns(project_path)
    if not turns:
        return False
    last_activity = max(t.get("end_ts") or t.get("start_ts") or 0 for t in turns)
    return now - last_activity >= IDLE_SECONDS or len(turns) >= FORCE_BATCH


# ---------------------------------------------------------------- 프롬프트 재료

def status_path(project_path):
    return os.path.join(project_path, STATUS_FILE)


def read_status(project_path):
    try:
        with open(status_path(project_path), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def turn_line(t):
    if t["status"] == "aborted":
        result = "중단 → 이어서 완료" if t.get("closed") else "중단"
    elif t["files"] or t["forum"] or t["decisions"]:
        parts = []
        if t["files"]:
            parts.append(f"파일 {len(t['files'])}개")
        if t["forum"]:
            parts.append(f"포럼 {len(t['forum'])}건")
        if t["decisions"]:
            parts.append(f"결정 {len(t['decisions'])}건")
        result = "완료 (" + ", ".join(parts) + ")"
    else:
        result = "대화"
    req = _clip((t.get("req") or "").replace("\n", " "), 60)
    return f"#{t['id']} {fmt_ts(t.get('start_ts') or 0)} {t.get('bot')} · {req} → {result}"


def build_context(project_path, now=None):
    """봇에게 매번 넣어주는 [작업 기록] 블록. 아무 기록도 없으면 빈 문자열."""
    lines = []
    status = read_status(project_path).strip()
    if status:
        lines.append("[프로젝트 상태 - STATUS.md 요약]")
        lines.append(_clip(status, STATUS_CONTEXT_MAX))
    running, aborted = open_items(project_path, now)
    if running or aborted:
        lines.append("[아직 안 끝난 작업]")
        for t in running:
            lines.append(f"- 진행 중: {turn_line(t)} (다른 작업이 이미 돌고 있음 - 겹치지 마라)")
        for t in aborted:
            why = f" ({t['note']})" if t.get("note") else ""
            lines.append(f"- 중단됨: {turn_line(t)}{why}")
        if aborted:
            lines.append(
                "중단된 작업이 있으면 사용자가 다른 걸 시키지 않는 한 그것부터 이어서 처리해라. "
                "끝까지 마쳤으면 답변 끝에 `[ITEM_DONE 번호]`를 적어라(그래야 목록에서 닫힌다)."
            )
    recent = [t for t in load_turns(project_path) if t["status"] in ("done", "aborted")][-5:]
    if recent:
        lines.append("[최근 작업 기록]")
        lines += [f"- {turn_line(t)}" for t in recent]
    if not lines:
        return ""
    lines.append(
        "[작업 규칙] 요청이 여러 산출물로 나뉘면 한 번에 끝낼 수 있는 첫 단위만 처리하고, 나머지는 "
        "'남은 항목'으로 나열해서 보고해라(한 번에 전부 만들려다 끊기면 아무것도 남지 않는다). "
        "STATUS.md는 담당 봇이 자동으로 정리하니 직접 수정하지 마라."
    )
    return "\n".join(lines)


def build_summary_prompt(project_name, project_path, turns, forum_index="", decisions_text=""):
    status = read_status(project_path).strip()
    files = sorted(snapshot(project_path))[:80]
    blocks = []
    for t in turns:
        blocks.append(
            f"### 턴 #{t['id']} · {fmt_ts(t.get('start_ts') or 0)} · {t.get('bot')} · 결과 {t['status']}\n"
            f"요청: {t.get('req', '')}\n"
            f"답변: {t.get('reply', '') or '(없음)'}\n"
            f"바뀐 파일: {', '.join(t['files']) or '없음'} / 포럼 등록: {', '.join(t['forum']) or '없음'}"
            + (f" / 비고: {t['note']}" if t.get("note") else "")
        )
    turns_text = "\n\n".join(blocks) if blocks else "(새 작업 기록 없음 - 아래 현재 상태 문서와 파일/포럼 목록만으로 정리)"
    return (
        f"[문서 정리 작업] 프로젝트 '{project_name}'의 STATUS.md를 갱신한다. 이건 대화가 아니다 - "
        "페르소나 말투를 쓰지 말고, 도구로 파일을 수정하지 말고, 아래 형식의 문서 본문만 출력해라.\n\n"
        "규칙:\n"
        "- 기존 STATUS.md의 내용은 새 기록과 모순될 때만 고친다. 그 외에는 유지한다.\n"
        "- 아래 작업 기록에는 채팅에서만 오간 결정·아이디어·미해결 논점이 들어 있다(포럼에 없을 수 있음). "
        "확정된 것은 '확정된 것'에, 논의만 되고 결론 안 난 것은 '열린 질문'에 빠짐없이 옮겨라.\n"
        "- 끊긴(중단) 작업과 답변에 나온 '남은 항목'은 '진행 중'/'다음 할 일'에 남겨라.\n"
        "- 지어내지 마라. 기록에 없는 내용은 쓰지 않는다. 항목마다 한 줄, 전체 4000자 이내.\n"
        "- DECISIONS.md는 한 번 기록되면 코드가 절대 지우거나 고치지 않는 별도의 확정 이력이다 - "
        "'확정된 것'과 겹쳐도 상관없으니 모순되게 요약하지 마라(DECISIONS.md가 최종 근거).\n\n"
        "출력 형식(정확히 이 소제목 5개, 이 순서):\n"
        "## 현재 단계\n## 확정된 것\n## 진행 중\n## 다음 할 일\n## 열린 질문\n\n"
        f"=== 현재 STATUS.md ===\n{status or '(아직 없음)'}\n\n"
        f"=== DECISIONS.md (최근 부분) ===\n{decisions_text.strip() or '(아직 없음)'}\n\n"
        f"=== 프로젝트 폴더 파일 ===\n{', '.join(files) or '(없음)'}\n\n"
        f"=== 포럼 목록 ===\n{forum_index.strip() or '(없음)'}\n\n"
        f"=== 새 작업 기록 ===\n{turns_text}\n"
    )


REQUIRED_SECTIONS = ("## 현재 단계", "## 확정된 것", "## 진행 중", "## 다음 할 일", "## 열린 질문")


def extract_status_doc(text):
    """모델 출력에서 STATUS 본문만 뽑는다. 형식이 안 맞으면 None - LLM이 도구로 딴짓을 하고
    '완료했습니다'만 말했거나 CLI 오류 문구가 왔을 때 그걸 문서로 저장하지 않기 위한 검증."""
    if not text:
        return None
    text = re.sub(r"^```(?:markdown|md)?\s*\n|\n```\s*$", "", text.strip())
    idx = text.find(REQUIRED_SECTIONS[0])
    if idx < 0:
        return None
    body = text[idx:].strip()
    if not all(s in body for s in REQUIRED_SECTIONS):
        return None
    return body[:6000]


def write_status(project_path, body, project_name, owner):
    """이전 본문은 .worklog/STATUS.prev.md로 백업하고 새로 쓴다(요약은 LLM이라 어긋날 수 있음)."""
    path = status_path(project_path)
    if os.path.isfile(path):
        os.replace(path, os.path.join(_dir(project_path), "STATUS.prev.md"))
    stamp = datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    doc = (
        f"# {project_name} - 프로젝트 상태\n"
        f"> 자동 정리: {stamp} (담당: {owner}). 원본 기록은 `.worklog/turns.jsonl` - 요약이 어긋나면 그쪽이 맞다.\n\n"
        f"{body}\n"
    )
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(doc)
    os.replace(tmp, path)
