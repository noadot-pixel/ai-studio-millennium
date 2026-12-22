"""테스트는 로컬 studio.json(각자 정한 이름·페르소나)과 상관없이 같은 결과가 나와야 한다 -
중립 이름(기획봇/설계봇/문서봇/운영봇, 호칭 "사용자")의 고정 설정을 쓴다."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ["STUDIO_CONFIG"] = os.path.join(HERE, "fixtures", "studio.test.json")
os.environ.pop("STUDIO_ROLE", None)
sys.path.insert(0, os.path.dirname(HERE))
