"""공유 상태 - #기획 대화의 "지금까지 정해진 것"을 모든 AI가 같은 내용으로 본다.

예전엔 각 AI가 최근 메시지 10개로 매번 맥락을 다시 짜서, 라운드가 바뀌면 앞서 정한 것을
다시 묻거나 서로 다른 전제로 말했다.

원칙: 상태 파일은 코드가 관리하고, AI는 답 안의 표시로 "바꾸자"고 제안만 한다.
  [목표: 한 줄]            목표 교체
  [확정: 내용]             확정 목록에 추가 (D번호)
  [질문: 내용]             열린 질문에 추가 (Q번호)
  [해결: Q2 | 결론]        질문을 닫고 결론을 확정으로
  [철회: D3 | 이유]        확정을 되돌림(대화가 앞의 결정과 어긋날 때)
  [할일: 내용]             다음 할 일 추가 (T번호)
  [완료: T1]               할 일 지움
표시는 사람에게 보이는 본문에서 지우고, 무엇이 바뀌었는지 한 줄 요약만 붙인다.

원본은 JSON, 사람·AI가 읽는 .md는 거기서 만들어 낸다. AI가 .md를 직접 고쳐도 다음 갱신 때
JSON 기준으로 다시 덮어써진다.
"""
import fcntl
import json
import os
import re
import time

import studio_config

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECTS_DIR = os.path.join(HERE, "projects")
RUNTIME_STATE_DIR = os.path.join(HERE, "runtime", "state")
PROJECT_TOPIC_RE = re.compile(r"\[프로젝트:([^\]]+)\]")

MARKER_RE = re.compile(r"\[\s*(목표|확정|질문|해결|철회|할일|완료)\s*[:：]\s*([^\]\n]+?)\s*\]")
RETRACTED_KEEP = 5


def paths_for(channel_id, topic=None, project=None, kind="channel"):
    """상태 파일 위치. 프로젝트를 알면(포럼 스레드는 포럼 이름, 채널은 주제의 [프로젝트:X])
    projects/<프로젝트>/state/<kind>-<id>, 모르면 runtime/state/.
    kind: "channel"(#기획 같은 채널) 또는 "thread"(프로젝트 포럼의 스레드 = 시스템 하나)."""
    if project is None:
        m = PROJECT_TOPIC_RE.search(topic or "")
        project = m.group(1).strip() if m else None
    proj_dir = os.path.join(PROJECTS_DIR, project) if project else None
    base = os.path.join(proj_dir, "state") if proj_dir and os.path.isdir(proj_dir) else RUNTIME_STATE_DIR
    stem = os.path.join(base, f"{kind}-{channel_id}")
    return stem + ".json", stem + ".md"


def paths_for_channel(channel):
    """디스코드 채널/스레드 객체로 상태 파일 위치를 정한다(bot.py, publisher 공용)."""
    parent = getattr(channel, "parent", None)
    if getattr(parent, "available_tags", None) is not None:  # 포럼 스레드
        return paths_for(channel.id, project=parent.name, kind="thread")
    return paths_for(channel.id, topic=getattr(channel, "topic", None))


def empty_state():
    return {"goal": "", "decided": [], "questions": [], "todos": [], "retracted": [],
            "next_ids": {"D": 1, "Q": 1, "T": 1}, "updated_ts": None, "updated_by": None}


def load(json_path):
    try:
        with open(json_path, encoding="utf-8") as f:
            st = json.load(f)
        base = empty_state()
        base.update(st)
        return base
    except (FileNotFoundError, json.JSONDecodeError):
        return empty_state()


def _new_id(state, kind):
    n = state["next_ids"].get(kind, 1)
    state["next_ids"][kind] = n + 1
    return f"{kind}{n}"


def _split(arg):
    if "|" in arg:
        a, b = arg.split("|", 1)
        return a.strip(), b.strip()
    return arg.strip(), ""


def apply_markers(state, text, by, now=None):
    """text 안의 표시를 state에 반영하고 (표시를 지운 본문, 바뀐 것 요약 목록)을 돌려준다. state는 제자리 수정."""
    now = now or time.time()
    changes = []

    def find(lst, item_id):
        return next((x for x in lst if x["id"].upper() == item_id.upper()), None)

    for m in MARKER_RE.finditer(text or ""):
        kind, arg = m.group(1), m.group(2).strip()
        if not arg:
            continue
        if kind == "목표":
            state["goal"] = arg
            changes.append("목표 변경")
        elif kind == "확정":
            i = _new_id(state, "D")
            state["decided"].append({"id": i, "text": arg, "by": by, "ts": now})
            changes.append(f"확정 {i}")
        elif kind == "질문":
            i = _new_id(state, "Q")
            state["questions"].append({"id": i, "text": arg, "by": by, "ts": now})
            changes.append(f"질문 {i}")
        elif kind == "할일":
            i = _new_id(state, "T")
            state["todos"].append({"id": i, "text": arg, "by": by, "ts": now})
            changes.append(f"할 일 {i}")
        elif kind == "완료":
            item = find(state["todos"], _split(arg)[0])
            if item:
                state["todos"].remove(item)
                changes.append(f"완료 {item['id']}")
        elif kind == "해결":
            qid, answer = _split(arg)
            q = find(state["questions"], qid)
            if q and answer:
                state["questions"].remove(q)
                i = _new_id(state, "D")
                state["decided"].append({"id": i, "text": f"{q['text']} → {answer}", "by": by, "ts": now})
                changes.append(f"해결 {q['id']}→{i}")
        elif kind == "철회":
            did, reason = _split(arg)
            d = find(state["decided"], did)
            if d:
                state["decided"].remove(d)
                state["retracted"].append({**d, "reason": reason, "retracted_by": by, "retracted_ts": now})
                state["retracted"] = state["retracted"][-RETRACTED_KEEP:]
                changes.append(f"철회 {d['id']}")
    if changes:
        state["updated_ts"] = now
        state["updated_by"] = by
    clean = MARKER_RE.sub("", text or "")
    clean = re.sub(r"[ \t]+\n", "\n", clean)
    clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
    return clean, changes


def render(state, title="기획 공유 상태"):
    lines = [f"# {title}", ""]
    lines.append(f"**목표**: {state['goal'] or '(아직 없음)'}")
    for head, key in (("확정된 것", "decided"), ("열린 질문", "questions"), ("다음 할 일", "todos")):
        lines += ["", f"**{head}**"]
        items = state[key]
        lines += [f"- {x['id']} {x['text']}" for x in items] if items else ["- (없음)"]
    if state["retracted"]:
        lines += ["", "**최근 철회**"]
        lines += [f"- ~~{x['id']} {x['text']}~~ ({x.get('reason') or '이유 없음'})" for x in state["retracted"]]
    if state["updated_ts"]:
        t = time.strftime("%m-%d %H:%M", time.localtime(state["updated_ts"]))
        lines += ["", f"_마지막 갱신 {t} · {state['updated_by']}_"]
    return "\n".join(lines)


def prompt_block(state):
    """AI 프롬프트에 넣는 형태."""
    return ("[공유 상태 - 모든 AI가 같은 내용을 보고, 진행자 코드가 관리한다. 여기 확정된 것은 다시 묻지 말고 "
            "전제로 삼아라]\n" + render(state).split("\n", 2)[2])


def update(json_path, md_path, text, by):
    """파일 잠금 아래에서 읽기 -> 표시 반영 -> 저장. (본문, 바뀐 것) 반환."""
    os.makedirs(os.path.dirname(json_path), exist_ok=True)
    with open(json_path + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load(json_path)
        clean, changes = apply_markers(state, text, by)
        if changes:
            tmp = json_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
            os.replace(tmp, json_path)
            with open(md_path, "w", encoding="utf-8") as f:
                f.write(render(state) + "\n")
    return clean, changes


def change_summary(changes):
    return ("📌 " + " · ".join(changes)) if changes else ""


def grant_rules():
    return GRANT_RULES.replace("{human}", studio_config.human())


GRANT_RULES = (
    "- 공유 상태를 바꿀 때는 본문 안에 표시를 넣어라(사람에게는 표시 대신 요약만 보인다): "
    "[확정: 내용] [질문: 내용] [해결: Q번호 | 결론] [철회: D번호 | 이유] [할일: 내용] [완료: T번호] [목표: 한 줄]\n"
    "- {human}이 정한 것도 네가 [확정]으로 남겨라. 확정된 것과 어긋나는 말을 하려면 먼저 [철회: D번호 | 이유]를 남겨라.\n"
    "- 이미 열린 질문과 같은 질문을 또 [질문]으로 만들지 마라. 답이 나왔으면 [해결]로 닫아라."
)
