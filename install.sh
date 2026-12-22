#!/usr/bin/env bash
# AI 스튜디오 설치 (Linux 전용)
#   git clone <이 저장소> && cd <폴더> && ./install.sh
# 파이썬 가상환경을 만들고 패키지를 설치한 뒤, 대화형 설치 마법사(setup_studio.py)를 실행한다.
# 중간에 멈춰도 다시 ./install.sh 하면 끝난 단계는 건너뛰고 이어서 한다.
set -euo pipefail
cd "$(dirname "$0")"

if [[ "$(uname -s)" != "Linux" ]]; then
  echo "Linux 전용입니다." >&2
  exit 1
fi

PY="${PYTHON:-python3}"
if ! command -v "$PY" >/dev/null; then
  echo "python3가 필요합니다 (예: sudo apt install python3 python3-venv)" >&2
  exit 1
fi
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "Python 3.10 이상이 필요합니다 (지금: $("$PY" --version))" >&2
  exit 1
fi
for tool in git node npm; do
  command -v "$tool" >/dev/null || echo "참고: $tool 이(가) 없습니다. AI CLI 설치에 필요합니다 (node 18+)."
done

if [[ ! -x venv/bin/python ]]; then
  echo "가상환경 만드는 중 (venv/)"
  "$PY" -m venv venv || { echo "venv 생성 실패 - 예: sudo apt install python3-venv" >&2; exit 1; }
fi
venv/bin/python -m pip install --quiet --upgrade pip
venv/bin/python -m pip install --quiet -r requirements.txt
echo "패키지 설치 완료"

exec venv/bin/python setup_studio.py "$@"
