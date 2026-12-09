"""Idempotent example memory seeder for fresh Method of Loci installations.

Seeds generic L0 identities and foundational L1 anchors (strictly no personal secrets/API keys).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from loci import DEFAULT_DB_PATH, MemoryPalace


def seed_palace(db_path: Path | str = DEFAULT_DB_PATH) -> dict:
    with MemoryPalace(db_path=db_path) as palace:
        # L0 Shared Profile
        palace.set_identity(
            "사용자 공용 프로필: 실무 중심의 간결한 기술 소통 선호. "
            "Method of Loci를 통해 여러 AI 앱의 장기 기억과 페르소나를 통합 관리함.",
            scope="shared",
            display_name="공용 프로필",
        )

        # L0 Default Persona Identity
        palace.set_identity(
            "사용자의 워크스페이스와 장기 기억을 돕는 간결하고 실용적인 AI 어시스턴트.",
            scope="persona:assistant",
            display_name="Assistant",
        )

        # L1 Shared Anchors
        r1 = palace.remember(
            scope="shared",
            wing="coding",
            room="decisions",
            hall="decision",
            author="assistant",
            source_app="cli",
            title="Method of Loci 아키텍처: 무의존성 Python + SQLite WAL + 동적 Addons",
            body=(
                "외부 패키지 없이 Python 표준 라이브러리(sqlite3, zlib, tkinter)와 단일 SQLite WAL DB로 동작. "
                "L0~L3 계층 로딩으로 토큰을 절약하고, addons/<id>/addon.py 플러그인으로 외부 앱 연동을 확장함."
            ),
            tags="아키텍처,Python,SQLite,FTS5,addons",
            importance=4,
            pinned=True,
        )

        # Shared Lounge Opening Entry
        lounge_existing = palace.list_room(persona="assistant", wing="lounge", room="main", limit=1)
        if not lounge_existing:
            r2 = palace.post_lounge(
                channel="main",
                author="assistant",
                source_app="cli",
                title="기억의 궁전 공용 라운지 개장",
                body="기억의 궁전 공용 라운지가 열렸습니다. 공용 소식과 크로스 앱 기록은 이곳에 남깁니다.",
                tags="개장,공지",
                importance=3,
            )
        else:
            r2 = {"id": lounge_existing[0]["id"], "action": "exists"}

        return {
            "seeded": [r1, r2],
            "wakeup": palace.wakeup(persona="assistant"),
            "stats": palace.stats(),
        }


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    result = seed_palace()
    print(result["wakeup"]["text"])
    print("\n--- STATS ---")
    print(json.dumps(result["stats"], ensure_ascii=False, indent=2))
