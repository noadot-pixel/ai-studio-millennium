"""봇 모듈이 실제로 import되는지(= 서비스가 시작될 수 있는지) 검사한다.

py_compile은 문법만 보므로, 커밋에서 빠진 모듈(2026-12-18 stage1_notes.py 누락)이나
잘못된 import는 잡지 못한다. 여기서는 토큰 없이 더미 환경변수로 모듈을 실제로 import한다.
client.run은 `if __name__ == "__main__"` 아래에 있어서 import만으로는 접속하지 않는다.
"""
import importlib
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DUMMY_ENV = {
    "DISCORD_TOKEN": "dummy",
    "GUILD_ID": "1",
    "GIT_CHANNEL_ID": "1",
    "BOT_NAME": "_boot_test",
    "LLM_PROVIDER": "claude",
}


@pytest.mark.parametrize("module", ["bot", "rio_bot"])
def test_module_imports_without_token(module, monkeypatch, tmp_path):
    for k, v in DUMMY_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.delenv("PERSONA_FILE", raising=False)
    monkeypatch.chdir(tmp_path)  # 로그 파일 등 부수 효과가 저장소를 더럽히지 않게
    monkeypatch.syspath_prepend(ROOT)
    sys.modules.pop(module, None)
    importlib.import_module(module)
    leftover = os.path.join(ROOT, "logs", "_boot_test.log")
    if os.path.exists(leftover) and os.path.getsize(leftover) == 0:
        os.remove(leftover)
