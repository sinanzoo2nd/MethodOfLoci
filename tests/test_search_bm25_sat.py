"""Anonymous, synthetic regression suite for BM25 saturation ranking (v4.7.6).

Split into 3 contract checks (strictly #53-neutral, zero real-DB dependencies):
1. Pure `_bm25_strength()` monotonicity, `[0.0, 1.0)` bounds, non-finite/non-negative guards,
   and `fts5_and` vs `fts5_or` band separation.
2. Bonus-included `hybrid_search()` relevance ranking, `explain` schema integrity,
   `AND > OR` priority, and Pass 1 line-256 early-stop preservation.
3. Documented residual constraint: low-IDF FTS5 matches (`abs(bm25) < 0.529`) can be
   overwritten by `like_meta` (`4.3`) while line-284 scoring remains frozen.
"""

from __future__ import annotations

import math
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from loci import MemoryPalace, PersonaStore
from loci.search import _BM25_SAT_K, _bm25_strength


def _make_palace(root: Path) -> MemoryPalace:
    pdir = root / "personas"
    store = PersonaStore(pdir)
    store.ensure_initialized(bootstrap_example=False)
    store.save_persona(persona_id="alpha", display_name="Alpha", prompt="# Role\n- alpha")
    store.set_default_persona("alpha")
    return MemoryPalace(db_path=root / "palace.db", personas_dir=pdir)


class TestSearchBm25Saturation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # 1. Pure monotonicity & boundary guards
    def test_bm25_strength_monotonic_bounded_and_guarded(self) -> None:
        self.assertEqual(_BM25_SAT_K, 3.0)
        self.assertAlmostEqual(_bm25_strength(-3.0), 0.5, places=12)

        # More negative SQLite FTS5 bm25() ranks must produce strictly higher strength
        ranks = [-0.001, -0.5, -2.7, -6.0, -13.5, -100.0, -1e6]
        strengths = [_bm25_strength(r) for r in ranks]
        for s in strengths:
            self.assertGreater(s, 0.0)
            self.assertLess(s, 1.0)
        for lo, hi in zip(strengths, strengths[1:]):
            self.assertLess(lo, hi)

        # Non-negative, missing, non-finite, and invalid inputs safely collapse to 0.0
        for bad in (None, 0, 0.0, -0.0, 0.5, 10.0, math.nan, math.inf, -math.inf, "bad"):
            self.assertEqual(_bm25_strength(bad), 0.0, f"expected 0.0 for {bad!r}")

        # Strict AND [4.0, 6.0) > OR [2.0, 4.0) band separation across entire domain
        for r in (0.0, -0.1, -3.0, -1e6):
            and_score = 4.0 + _bm25_strength(r) * 2.0
            or_score = 2.0 + _bm25_strength(r) * 2.0
            self.assertGreaterEqual(and_score, 4.0)
            self.assertLess(and_score, 6.0)
            self.assertGreaterEqual(or_score, 2.0)
            self.assertLess(or_score, 4.0)
            self.assertGreater(and_score, or_score)

    # 2. Bonus-included contract, explain schema, AND > OR, and Pass 1 early stop
    def test_hybrid_search_relevance_order_explain_and_early_stop(self) -> None:
        fixed_now = datetime(2026, 6, 1, 0, 0, 0, tzinfo=timezone.utc)
        fixed_iso = "2026-06-01T00:00:00.000Z"
        with _make_palace(self.root) as palace:
            # Two equal-importance drawers matching FTS5 '쿼츠알고': concise title/tag match vs noisy body
            focused = palace.remember(
                scope="shared",
                wing="projects",
                room="search",
                hall="decision",
                title="쿼츠알고 핵심 규격",
                body="쿼츠알고 요약",
                tags="쿼츠알고",
                importance=3,
            )
            noisy = palace.remember(
                scope="shared",
                wing="projects",
                room="search",
                hall="decision",
                title="일반 회의 기록",
                body=("일반 배경 설명 문장입니다. " * 25) + "쿼츠알고 언급",
                tags="기록,잡담",
                importance=3,
            )
            # Align timestamps/access_count so vitality/recency are identical
            with palace.storage.write_tx() as conn:
                conn.execute(
                    "UPDATE drawers SET created_at=?, updated_at=?, last_accessed_at=?, access_count=0",
                    (fixed_iso, fixed_iso, fixed_iso),
                )

            hits = palace.recall(
                persona="alpha",
                query="쿼츠알고",
                limit=5,
                explain=True,
                now=fixed_now,
            )
            self.assertEqual([h["id"] for h in hits[:2]], [focused["id"], noisy["id"]])
            self.assertGreater(hits[0]["explain"]["text_score"], hits[1]["explain"]["text_score"])
            self.assertGreater(hits[0]["score"], hits[1]["score"])
            expected_keys = {
                "match_source",
                "matched_tokens",
                "text_score",
                "importance_bonus",
                "vitality_bonus",
                "pin_bonus",
                "total_score",
                "age_days",
                "access_count",
                "half_life_days",
                "vitality",
                "protected",
                "protection_reason",
                "superseded",
            }
            self.assertTrue(expected_keys.issubset(hits[0]["explain"].keys()))

            # Multi-token AND > OR separation and Pass 1 line-256 early stop
            and_a = palace.remember(
                scope="shared",
                wing="projects",
                room="arch",
                hall="decision",
                title="합성알파 합성베타 기준",
                body="합성알파 합성베타 상세 규격",
                tags="합성알파,합성베타",
                importance=3,
            )
            and_b = palace.remember(
                scope="shared",
                wing="projects",
                room="arch",
                hall="decision",
                title="합성알파 합성베타 검증",
                body="합성알파 합성베타 테스트 항목",
                tags="합성알파,합성베타",
                importance=3,
            )
            # Add unrelated background docs so FTS5 IDF is positive, and match 'or_pinned' in body
            # so Pass 2 like_meta (metadata-only) cannot mask the fts5_or [2.0, 4.0) band check.
            for i in range(8):
                palace.remember(
                    scope="shared",
                    wing="projects",
                    room="misc",
                    hall="note",
                    title=f"배경 문서 {i}",
                    body=f"검색어와 무관한 일반 기록 번호 {i}",
                    tags="배경,기타",
                    importance=3,
                )
            or_pinned = palace.remember(
                scope="shared",
                wing="projects",
                room="arch",
                hall="decision",
                title="단독 고정 문서",
                body="합성알파만 본문에 포함하고 두 번째 토큰은 없음",
                tags="단독,고정",
                importance=5,
                pinned=True,
            )
            with palace.storage.write_tx() as conn:
                conn.execute(
                    "UPDATE drawers SET created_at=?, updated_at=?, last_accessed_at=?, access_count=0",
                    (fixed_iso, fixed_iso, fixed_iso),
                )

            # limit=2 filled by 2 fts5_and rows (no short_tokens) -> early stop skips fts5_or
            early = palace.recall(
                persona="alpha",
                query="합성알파 합성베타",
                limit=2,
                explain=True,
                now=fixed_now,
            )
            early_ids = {h["id"] for h in early}
            self.assertEqual(early_ids, {and_a["id"], and_b["id"]})
            self.assertNotIn(or_pinned["id"], early_ids)
            for h in early:
                self.assertEqual(h["explain"]["match_source"], "fts5_and")
                self.assertGreaterEqual(h["explain"]["text_score"], 4.0)
                self.assertLess(h["explain"]["text_score"], 6.0)

            # Larger limit pulls fts5_or row whose text_score stays strictly in [2.0, 4.0)
            wider = palace.recall(
                persona="alpha",
                query="합성알파 합성베타",
                limit=5,
                explain=True,
                now=fixed_now,
            )
            by_id = {h["id"]: h for h in wider}
            self.assertEqual(by_id[or_pinned["id"]]["explain"]["match_source"], "fts5_or")
            self.assertGreaterEqual(by_id[or_pinned["id"]]["explain"]["text_score"], 2.0)
            self.assertLess(by_id[or_pinned["id"]]["explain"]["text_score"], 4.0)

    # 3. Documented known residual constraint: mag < 0.529 allows like_meta (4.3) overwrite
    def test_low_idf_like_meta_overwrite_known_constraint(self) -> None:
        # Analytical crossover between fts5_and (4.0 + 2 * mag/(3+mag)) and like_meta max (4.3)
        self.assertLess(4.0 + 2.0 * _bm25_strength(-0.52), 4.3)
        self.assertGreater(4.0 + 2.0 * _bm25_strength(-0.53), 4.3)

        fixed_now = datetime(2026, 6, 1, 0, 0, 0, tzinfo=timezone.utc)
        with _make_palace(self.root) as palace:
            # Make '공통토큰' ubiquitous across 10/10 drawers so FTS5 IDF clamps near 1e-6 (mag << 0.529)
            ids = []
            for i in range(10):
                d = palace.remember(
                    scope="shared",
                    wing="projects",
                    room="common",
                    hall="fact",
                    title=f"공통토큰 항목 {i}",
                    body=f"공통토큰 설명 본문 {i}",
                    tags="공통토큰",
                    importance=3,
                )
                ids.append(d["id"])
            # Force Pass 2 via an accompanying short token ('항') while matching all tokens in metadata
            hits = palace.recall(
                persona="alpha",
                query="공통토큰 항",
                limit=5,
                explain=True,
                now=fixed_now,
            )
            self.assertTrue(hits)
            # Known v4.7.6 constraint: frozen like_meta (4.3) overrides low-IDF fts5_and (< 4.3)
            self.assertEqual(hits[0]["explain"]["match_source"], "like_meta")
            self.assertEqual(hits[0]["explain"]["text_score"], 4.3)


if __name__ == "__main__":
    unittest.main()
