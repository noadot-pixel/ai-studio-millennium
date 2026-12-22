import json
import os

import setup_studio as ss
import studio_config as sc


def test_invite_url_and_permissions():
    url = ss.invite_url("123", "planner")
    assert url.startswith("https://discord.com/oauth2/authorize?client_id=123&scope=bot+applications.commands")
    assert ss.permissions_for("ops") == 8  # 운영 봇만 관리자
    p = ss.permissions_for("architect")
    assert p & ss.P["manage_channels"] and not p & ss.P["administrator"]
    assert not ss.permissions_for("planner") & ss.P["manage_channels"]


def test_missing_intents():
    assert ss.missing_intents(0) == ["MESSAGE CONTENT INTENT", "SERVER MEMBERS INTENT"]
    assert ss.missing_intents((1 << 19) | (1 << 15)) == []  # limited(100서버 미만) 플래그도 인정


def test_env_render_merge_roundtrip(tmp_path):
    p = tmp_path / ".env.planner"
    p.write_text("DISCORD_TOKEN=old\nOPENAI_API_KEY=keep\n", encoding="utf-8")
    vals = ss.merge_env(str(p), {"DISCORD_TOKEN": "new", "GUILD_ID": "9", "X": None})
    p.write_text(ss.render_env(vals), encoding="utf-8")
    back = sc.read_env(str(p))
    assert back == {"DISCORD_TOKEN": "new", "OPENAI_API_KEY": "keep", "GUILD_ID": "9"}


def test_unit_points_at_right_entry_and_env():
    u = ss.render_unit("ops", "/srv/studio", "/srv/studio/venv/bin/python", "/usr/bin")
    assert "ExecStart=/srv/studio/venv/bin/python rio_bot.py" in u
    assert "EnvironmentFile=/srv/studio/.env.ops" in u
    assert "bot.py" in ss.render_unit("planner", "/r", "/r/venv/bin/python", "/usr/bin")


def test_studio_json_keeps_unknown_fields_and_marks_skipped_roles():
    existing = {"extra_services": {"web": "웹"}, "roles": {"planner": {"service": "my-svc"}}}
    names = {"planner": "하루", "architect": "설계봇", "docs": "문서봇", "ops": "운영봇"}
    engines = {"planner": "codex", "architect": "claude", "docs": "gemini", "ops": "code"}
    cfg = ss.build_studio_json("팀장님", names, engines, {"planner": "personas/local/planner.md"},
                               {"docs": False}, existing)
    assert cfg["extra_services"] == {"web": "웹"} and cfg["roles"]["planner"]["service"] == "my-svc"
    assert cfg["roles"]["docs"]["enabled"] is False and "enabled" not in cfg["roles"]["ops"]
    assert cfg["roles"]["architect"]["persona"] is None


def test_claude_status_parsing():
    assert ss.claude_logged_in(json.dumps({"loggedIn": True}))
    assert not ss.claude_logged_in(json.dumps({"loggedIn": False}))
    assert not ss.claude_logged_in("Error: something")


def test_status_flag_lists_steps(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ss, "STATE_PATH", str(tmp_path / "s.json"))
    ss.main(["--status"])
    out = capsys.readouterr().out
    assert "[ ] prereq" in out and "[ ] verify" in out
    assert not os.path.exists(tmp_path / "s.json")
