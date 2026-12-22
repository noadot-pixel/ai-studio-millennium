#!/usr/bin/env python3
"""git 커밋이 생길 때마다(사람이든 설계 봇 자신이든) 디스코드 "git 전용" 채널에 요약을 남긴다.
`.git/hooks/post-commit`(git이 자동으로 실행, 버전관리 대상 아님)이 이 파일을 호출한다 -
실제 로직은 이렇게 저장소 안(버전관리 대상)에 둬서 훅 스크립트 자체도 추적되게 한다.

토큰/채널은 `.env.rio`에서 읽는다 - git 알림은 운영 봇(git 담당 봇) 이름으로 나가야 하므로,
설계 봇 토큰이 아니라 운영 봇 자신의 토큰을 쓴다. 채널도 서버 점검용 터미널 채널과 분리된
GIT_CHANNEL_ID."""

import subprocess
import sys

import requests

import os

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import discord_layout  # noqa: E402
import studio_config  # noqa: E402

ENV_FILE = studio_config.env_file_for("ops")


def load_env(path):
    env = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k] = v
    return env


def run(args):
    return subprocess.run(args, cwd=REPO, capture_output=True, text=True).stdout.strip()


def main():
    env = load_env(ENV_FILE)
    token = env["DISCORD_TOKEN"]
    channel_id = discord_layout.channel_id("git") or env.get("GIT_CHANNEL_ID")
    if not channel_id:
        return

    commit_hash = run(["git", "rev-parse", "--short", "HEAD"])
    author = run(["git", "log", "-1", "--pretty=%an"])
    message = run(["git", "log", "-1", "--pretty=%B"]).strip()
    stat = run(["git", "show", "--stat", "--format=", "HEAD"]).strip()

    body = f"📝 **git 커밋** `{commit_hash}` - {author}\n{message}"
    if stat:
        body += f"\n```\n{stat[:1200]}\n```"
    if len(body) > 1900:
        body = body[:1900] + "\n...(생략)"

    requests.post(
        f"https://discord.com/api/v10/channels/{channel_id}/messages",
        headers={"Authorization": f"Bot {token}"},
        json={"content": body},
        timeout=15,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # 알림 실패가 커밋 자체를 막으면 안 된다 - 조용히 로그만 남긴다.
        print(f"[git-notify] 알림 전송 실패: {e}", file=sys.stderr)
