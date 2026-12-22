#!/bin/bash
# git엔 "push 후" 훅이 없어서(pre-push만 있음), push 자체를 이 스크립트로 감싼다.
# 실제 push를 실행한 뒤 성공하면 #git 채널에 알림과 CI 결과를 남긴다. 운영 봇의 /푸시가
# `git push ...` 대신 이 스크립트를 쓴다: `.git-hooks/git_push_notify.sh <나머지 인자>`
set -e
REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"
git push "$@"
"$REPO/venv/bin/python" "$REPO/.git-hooks/post_push_notify.py"
