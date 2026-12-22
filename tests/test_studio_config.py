import json
import os
import re

import studio_config as sc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PRIVATE_WORDS = re.compile(r"(?<![가-힣])(?:유우카|노아|코유키|리오)(?![가-힣])|선생님|/home/noa|여행만들기")


def test_defaults_are_role_names_and_neutral():
    assert sc.names() == {"planner": "기획봇", "architect": "설계봇", "docs": "문서봇", "ops": "운영봇"}
    assert sc.human() == "사용자"
    assert sc.ai_names() == ["기획봇", "설계봇", "문서봇"]
    assert sc.role_of_name("설계봇") == "architect" and sc.role_of_name("없는봇") is None


def test_system_text_works_without_persona_and_fills_placeholders():
    for role in sc.AI_ROLES:
        t = sc.system_text(role)
        assert t.startswith(f"너는 {sc.name(role)}이다.")  # 받침 있는 이름 -> 이다
        assert "[역할]" in t and "[페르소나" not in t
        assert not re.search(r"\{(planner|architect|docs|ops|human)\}", t)
    assert "설계봇" in sc.system_text("planner")  # 다른 역할 이름이 채워짐


def test_persona_overlay_is_optional_extra(tmp_path, monkeypatch):
    persona = tmp_path / "p.md"
    persona.write_text("## 말투\n- {human}에게 존댓말, {architect}에게 반말", encoding="utf-8")
    cfg = tmp_path / "studio.json"
    cfg.write_text(json.dumps({"human_title": "팀장님",
                               "roles": {"planner": {"name": "하루", "persona": str(persona)}}}), encoding="utf-8")
    monkeypatch.setenv("STUDIO_CONFIG", str(cfg))
    sc.load(refresh=True)
    try:
        t = sc.system_text("planner")
        assert t.startswith("너는 하루다.") and "팀장님에게 존댓말, 설계봇에게 반말" in t
        assert "[역할]" in t  # 페르소나가 있어도 역할 문서는 그대로
    finally:
        monkeypatch.undo()
        sc.load(refresh=True)


def test_current_role_from_env(monkeypatch):
    monkeypatch.setenv("STUDIO_ROLE", "docs")
    assert sc.current_role() == "docs"
    monkeypatch.delenv("STUDIO_ROLE")
    monkeypatch.setenv("BOT_NAME", "설계봇")  # 예전 설치: 역할 변수 없이 이름만
    assert sc.current_role() == "architect"


def test_public_files_carry_no_private_names():
    """공개 저장소에 나가는 역할 문서·예시 설정·템플릿에는 특정 캐릭터 이름이나 개인 경로가 없어야 한다."""
    files = [os.path.join(ROOT, "roles", f) for f in os.listdir(os.path.join(ROOT, "roles"))]
    files += [os.path.join(ROOT, f) for f in ("studio.example.json", "README.md", "install.sh", "setup_studio.py",
                                              "design_reference.md", "doc_style.md", "projects/README.md")]
    files += [os.path.join(ROOT, "personas", "example.md")]
    for p in files:
        hits = PRIVATE_WORDS.findall(open(p, encoding="utf-8").read())
        assert not hits, (p, hits)


def test_particles_follow_the_actual_name():
    assert sc.with_particle("유우카", "이") == "유우카가" and sc.with_particle("기획봇", "가") == "기획봇이"
    assert sc.with_particle("노아", "은") == "노아는" and sc.with_particle("설계봇", "는") == "설계봇은"
    assert sc.with_particle("코유키", "을") == "코유키를" and sc.with_particle("문서봇", "를") == "문서봇을"
    assert sc.with_particle("하루", "으로") == "하루로" and sc.with_particle("미알", "으로") == "미알로"
    assert sc.with_particle("설계봇", "로") == "설계봇으로" and sc.with_particle("Bot", "이") == "Bot가"
    assert sc.fill("{planner}가 {architect}에게, {human}이") == "기획봇이 설계봇에게, 사용자가"
    assert sc.fill("{docs}랑 {ops}라는") == "문서봇이랑 운영봇이라는"


def test_injected_design_docs_have_no_raw_placeholders():
    import design_docs
    for role in ("planner", "docs"):
        block = design_docs.inject_for_bot(sc.name(role))
        assert block and not re.search(r"\{(planner|architect|docs|ops|human)\}", block)


def test_disabled_roles_drop_out_of_the_conversation(tmp_path, monkeypatch):
    cfg = tmp_path / "studio.json"
    cfg.write_text(json.dumps({"roles": {"architect": {"enabled": False}, "docs": {"enabled": False},
                                         "ops": {"enabled": False}}}), encoding="utf-8")
    monkeypatch.setenv("STUDIO_CONFIG", str(cfg))
    sc.load(refresh=True)
    try:
        assert sc.ai_names() == ["기획봇"]
        assert sc.active_roles() == ["planner", "ops"]  # 운영 봇은 끌 수 없다
        t = sc.system_text("planner")
        assert "[지금 없는 역할] 설계봇(architect), 문서봇(docs)" in t and "사용자에게 물어라" in t
    finally:
        monkeypatch.undo()
        sc.load(refresh=True)


def test_persona_template_comment_is_not_sent_to_the_model(tmp_path, monkeypatch):
    cfg = tmp_path / "studio.json"
    cfg.write_text(json.dumps({"roles": {"docs": {"persona": os.path.join(ROOT, "personas", "example.md")}}}),
                   encoding="utf-8")
    monkeypatch.setenv("STUDIO_CONFIG", str(cfg))
    sc.load(refresh=True)
    try:
        t = sc.system_text("docs")
        assert "<!--" not in t and "템플릿" not in t and "[페르소나" in t
    finally:
        monkeypatch.undo()
        sc.load(refresh=True)
