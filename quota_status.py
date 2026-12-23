"""구독 한도 사용량 -> 봇 상태 표시줄 문구.

질문을 보내지 않고 이미 있는 기록에서 읽는다(추가 호출·사용량 없음).
- codex: CODEX_HOME/sessions 의 최신 세션 기록(rollout)에 들어 있는 rate_limits
- claude: query() 중 받은 RateLimitEvent를 runtime/quota_<role>.json 에 보관
- gemini 등: 읽을 값이 없어 None -> 상태를 건드리지 않는다
"""
import glob
import json
import os
import time

HERE = os.path.dirname(os.path.abspath(__file__))
TAIL_BYTES = 400_000  # 세션 기록 끝부분만 읽는다(기록이 커도 가볍게)


def _pct(used, resets_at, now):
    """창이 이미 초기화됐으면(기록이 낡았으면) 0%."""
    if used is None:
        return None
    if resets_at and resets_at <= now:
        return 0
    return round(used)


def codex_windows(codex_home, now=None):
    """{'5h': %, '주간': %} - 없으면 None."""
    now = now or time.time()
    files = glob.glob(os.path.join(codex_home or "", "sessions", "*", "*", "*", "rollout-*.jsonl"))
    for path in sorted(files, key=os.path.getmtime, reverse=True)[:5]:
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - TAIL_BYTES))
                lines = f.read().decode("utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if '"rate_limits"' not in line:
                continue
            try:
                rl = _find(json.loads(line), "rate_limits")
            except ValueError:
                continue
            if not rl or not rl.get("primary"):
                continue
            out = {}
            for key, label in (("primary", "5h"), ("secondary", "주간")):
                w = rl.get(key) or {}
                p = _pct(w.get("used_percent"), w.get("resets_at"), now)
                if p is not None:
                    out[label] = p
            return out or None
    return None


def _find(obj, key):
    if isinstance(obj, dict):
        if key in obj and isinstance(obj[key], dict):
            return obj[key]
        for v in obj.values():
            r = _find(v, key)
            if r:
                return r
    return None


CLAUDE_LABELS = {"five_hour": "5h", "seven_day": "주간"}


def claude_store_path(role):
    return os.path.join(HERE, "runtime", f"quota_{role}.json")


def record_claude(role, info, now=None):
    """RateLimitEvent.rate_limit_info -> 파일. 이벤트의 raw.unifiedWindows에 5시간·주간 값이 함께 들어 있다
    (SDK의 utilization 필드는 비어 있는 경우가 많아서 raw를 읽는다)."""
    windows = (getattr(info, "raw", None) or {}).get("unifiedWindows") or {}
    found = {}
    for typ, label in CLAUDE_LABELS.items():
        w = windows.get(typ)
        if w and w.get("utilization") is not None:
            found[label] = {"used": w["utilization"] * 100, "resets_at": w.get("resetsAt")}
    if not found:  # 예전 형식: 이벤트 자체의 창 하나
        label = CLAUDE_LABELS.get(getattr(info, "rate_limit_type", None))
        if label and getattr(info, "utilization", None) is not None:
            found[label] = {"used": info.utilization * 100, "resets_at": info.resets_at}
    if not found:
        return
    path = claude_store_path(role)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    data.update(found)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)


def claude_windows(role, now=None):
    now = now or time.time()
    try:
        with open(claude_store_path(role), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    out = {}
    for label in ("5h", "주간"):
        w = data.get(label)
        if w:
            p = _pct(w.get("used"), w.get("resets_at"), now)
            if p is not None:
                out[label] = p
    return out or None


def format_status(windows):
    if not windows:
        return None
    text = " · ".join(f"{k} {v}%" for k, v in windows.items())
    return ("⚠️ " if max(windows.values()) >= 90 else "") + text


def status_for(engine, role, codex_home=None, now=None):
    if engine == "codex":
        return format_status(codex_windows(codex_home, now))
    if engine == "claude":
        return format_status(claude_windows(role, now))
    return None
