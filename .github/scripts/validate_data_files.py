#!/usr/bin/env python3
"""CI용: projects/*/data/*.json|csv에 목적(purpose)이 빠진 파일이 있으면 빌드를 실패시킨다.
검사 로직 자체는 data_validate.py(런타임에서 /개발시작 판정에도 쓰는 것과 동일)를 그대로 재사용 -
"CI에서 막는 기준"과 "개발 착수를 막는 기준"이 따로 놀지 않게 하기 위함."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import data_validate  # noqa: E402

PROJECTS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "projects")


def main():
    if not os.path.isdir(PROJECTS_DIR):
        print("projects/ 폴더가 없어서 건너뜀")
        return 0
    problems = []
    for name in sorted(os.listdir(PROJECTS_DIR)):
        project_path = os.path.join(PROJECTS_DIR, name)
        if not os.path.isdir(project_path):
            continue
        for rel, reason in data_validate.validate_project(project_path):
            problems.append(f"{name}/{rel}: {reason}")
    if problems:
        print("데이터 파일 목적(purpose) 검증 실패:")
        for p in problems:
            print(f"  - {p}")
        return 1
    print("데이터 파일 목적 검증: 이상 없음")
    return 0


if __name__ == "__main__":
    sys.exit(main())
