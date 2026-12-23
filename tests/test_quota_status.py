import json
import os
import time
from types import SimpleNamespace

import quota_status as q

NOW = 1_000_000


def _rollout(home, primary, secondary, name="rollout-x.jsonl", mtime=None):
    d = home / "sessions" / "2026" / "12" / "23"
    d.mkdir(parents=True, exist_ok=True)
    line = {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
        "primary": primary, "secondary": secondary}}}
    p = d / name
    p.write_text(json.dumps({"x": 1}) + "\n" + json.dumps(line) + "\n" + json.dumps({"y": 2}) + "\n")
    if mtime:
        os.utime(p, (mtime, mtime))
    return p


def test_codex_reads_latest_rate_limits(tmp_path):
    _rollout(tmp_path, {"used_percent": 3.0, "resets_at": NOW + 100}, {"used_percent": 91.0, "resets_at": NOW + 999})
    assert q.codex_windows(str(tmp_path), NOW) == {"5h": 3, "주간": 91}
    assert q.status_for("codex", "planner", str(tmp_path), NOW) == "⚠️ 5h 3% · 주간 91%"


def test_codex_window_already_reset_counts_as_zero(tmp_path):
    _rollout(tmp_path, {"used_percent": 80.0, "resets_at": NOW - 5}, {"used_percent": 10.0, "resets_at": NOW + 5})
    assert q.codex_windows(str(tmp_path), NOW) == {"5h": 0, "주간": 10}


def test_codex_prefers_newest_file_and_handles_missing(tmp_path):
    _rollout(tmp_path, {"used_percent": 50, "resets_at": NOW + 1}, {"used_percent": 50, "resets_at": NOW + 1}, "rollout-old.jsonl", mtime=1)
    _rollout(tmp_path, {"used_percent": 7, "resets_at": NOW + 1}, {"used_percent": 8, "resets_at": NOW + 1}, "rollout-new.jsonl")
    assert q.codex_windows(str(tmp_path), NOW) == {"5h": 7, "주간": 8}
    assert q.codex_windows(str(tmp_path / "none"), NOW) is None
    assert q.codex_windows(None, NOW) is None


def test_claude_roundtrip_and_stale(tmp_path, monkeypatch):
    monkeypatch.setattr(q, "HERE", str(tmp_path))
    info = lambda t, u, r: SimpleNamespace(rate_limit_type=t, utilization=u, resets_at=r)
    assert q.status_for("claude", "architect", now=NOW) is None  # 아직 기록 없음
    q.record_claude("architect", info("five_hour", 0.12, NOW + 10))
    q.record_claude("architect", info("seven_day", 0.4, NOW + 10))
    q.record_claude("architect", info("overage", 0.9, NOW + 10))  # 모르는 창은 무시
    assert q.status_for("claude", "architect", now=NOW) == "5h 12% · 주간 40%"
    assert q.claude_windows("architect", now=NOW + 20) == {"5h": 0, "주간": 0}


def test_claude_reads_unified_windows_from_raw(tmp_path, monkeypatch):
    monkeypatch.setattr(q, "HERE", str(tmp_path))
    raw = {"rateLimitType": "five_hour", "unifiedWindows": {
        "five_hour": {"utilization": 0.03, "resetsAt": NOW + 10},
        "seven_day": {"utilization": 0, "resetsAt": NOW + 10}}}
    info = SimpleNamespace(raw=raw, rate_limit_type="five_hour", utilization=None, resets_at=NOW + 10)
    q.record_claude("architect", info)
    assert q.status_for("claude", "architect", now=NOW) == "5h 3% · 주간 0%"


def test_engines_without_data_leave_status_alone():
    assert q.status_for("gemini", "docs") is None and q.status_for("code", "ops") is None
