#!/usr/bin/env python3
"""git_push_notify.sh가 push 성공 뒤 호출 - post_commit_notify.py와 같은 패턴으로
git 전용 채널에 "원격에 올라갔다"는 걸 남기고, 이어서 그 커밋에 대해 트리거된 GitHub
Actions CI 결과까지 같은 채널에 남긴다(새 웹훅을 안 만들고, 이미 인증된 gh CLI로
`gh run watch`해서 기다린 결과를 기존 알림 경로에 그대로 얹는 방식)."""

import json
import subprocess
import sys
import time

import requests

import os

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import discord_layout  # noqa: E402
import studio_config  # noqa: E402

ENV_FILE = studio_config.env_file_for("ops")
FIND_RUN_TIMEOUT = 60   # push 후 GitHub이 워크플로 실행을 등록할 때까지 기다리는 최대 시간(초)
WATCH_TIMEOUT = 300     # CI 실행 자체를 기다리는 최대 시간(초)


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


def run(args, timeout=None):
    return subprocess.run(
        args, cwd=REPO, capture_output=True, text=True, timeout=timeout
    ).stdout.strip()


def send(token, channel_id, body):
    if len(body) > 1900:
        body = body[:1900] + "\n...(생략)"
    requests.post(
        f"https://discord.com/api/v10/channels/{channel_id}/messages",
        headers={"Authorization": f"Bot {token}"},
        json={"content": body},
        timeout=15,
    )


def find_run_id(commit_sha):
    deadline = time.time() + FIND_RUN_TIMEOUT
    while time.time() < deadline:
        out = run(["gh", "run", "list", "--commit", commit_sha, "--json", "databaseId"], timeout=20)
        try:
            runs = json.loads(out or "[]")
        except json.JSONDecodeError:
            runs = []
        if runs:
            return runs[0]["databaseId"]
        time.sleep(3)
    return None


def main():
    env = load_env(ENV_FILE)
    token = env["DISCORD_TOKEN"]
    channel_id = discord_layout.channel_id("git") or env.get("GIT_CHANNEL_ID")
    if not channel_id:
        return

    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    commit_full = run(["git", "rev-parse", "HEAD"])
    commit_hash = commit_full[:7]
    remote_url = run(["git", "remote", "get-url", "origin"]).removesuffix(".git")

    send(token, channel_id, f"⬆️ **git push 완료** `{branch}` → `{commit_hash}`\n{remote_url}")

    run_id = find_run_id(commit_full)
    if run_id is None:
        send(token, channel_id, f"⚠️ CI 실행을 {FIND_RUN_TIMEOUT}초 안에 찾지 못했어요(워크플로가 없을 수도 있어요).")
        return

    run_url = f"{remote_url}/actions/runs/{run_id}"
    try:
        result = subprocess.run(
            ["gh", "run", "watch", str(run_id), "--exit-status"],
            cwd=REPO, capture_output=True, text=True, timeout=WATCH_TIMEOUT,
        )
        ok = result.returncode == 0
        send(token, channel_id, f"{'✅ CI 통과' if ok else '❌ CI 실패'} `{commit_hash}`\n{run_url}")
    except subprocess.TimeoutExpired:
        send(token, channel_id, f"⚠️ CI가 {WATCH_TIMEOUT}초 안에 끝나지 않았어요 - 직접 확인해주세요.\n{run_url}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[git-notify] push 알림 전송 실패: {e}", file=sys.stderr)
