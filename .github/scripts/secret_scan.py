#!/usr/bin/env python3
"""가벼운 비밀값 유출 스캔. 전문 도구(gitleaks 등)를 새로 붙이는 대신, 이 프로젝트에서
실제로 다루는 키 형식 위주로 정규식 몇 개만 본다 - 정교한 보안 도구가 아니라
"커밋에 진짜 키가 실수로 섞였는지" 마지막 안전망."""

import re
import subprocess
import sys

PATTERNS = {
    "Anthropic API key": re.compile(r"sk-ant-api\d{2}-[A-Za-z0-9_\-]{20,}"),
    "OpenAI API key": re.compile(r"sk-(proj-)?[A-Za-z0-9_\-]{20,}"),
    "Google API key": re.compile(r"AIza[0-9A-Za-z_\-]{35}"),
    "Discord bot token": re.compile(r"[MN][A-Za-z0-9_\-]{23,25}\.[A-Za-z0-9_\-]{6}\.[A-Za-z0-9_\-]{27,}"),
    "GitHub token": re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}"),
    "PEM private key": re.compile(r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "일반 secret= 대입": re.compile(
        r"(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*['\"][A-Za-z0-9_\-/+=]{16,}['\"]"
    ),
}

# 알려진 예시/샘플용 오탐 - 실제 키가 아니라 문서/코드 예시에 쓰인 더미값
ALLOWLIST_SUBSTRINGS = ["YOUR_API_KEY", "xxxxxxxx", "example", "placeholder"]


def scan_file(path):
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            text = f.read()
    except OSError:
        return []
    hits = []
    for name, pattern in PATTERNS.items():
        for m in pattern.finditer(text):
            snippet = m.group(0)
            if any(a.lower() in snippet.lower() for a in ALLOWLIST_SUBSTRINGS):
                continue
            line_no = text.count("\n", 0, m.start()) + 1
            hits.append((name, line_no, snippet[:12] + "…"))
    return hits


def tracked_files():
    out = subprocess.run(
        ["git", "ls-files"], capture_output=True, text=True, check=True
    ).stdout
    return [f for f in out.splitlines() if f]


def main():
    problems = []
    for path in tracked_files():
        for name, line_no, snippet in scan_file(path):
            problems.append(f"{path}:{line_no}  [{name}]  {snippet}")
    if problems:
        print("⚠️ 비밀값으로 의심되는 내용을 찾았습니다:")
        for p in problems:
            print(" -", p)
        sys.exit(1)
    print("비밀값 유출 스캔: 이상 없음")


if __name__ == "__main__":
    main()
