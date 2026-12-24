"""Invariant regression tests for anti-ratchet doctor() and orthogonal wakeup() packing.

Verifies the 4-member 3R Council Beta consensus:
- Mutually exclusive 3-way partition: pinned=1 / (pinned=0, imp=5) / (pinned=0, imp=4)
- Hard WARN / HEALTH[crowded] strictly on static invariants (S_pin>3, S_static>6, P_pin>3, P_static>4)
- Orthogonal shared/private SQL queries with deterministic id DESC tie-breaker
- Core-first 2000-char budget-aware packing with ~350-char compact MAP folding
- Zero WARN recurrence even after 200 dynamic imp=4 drawers + 20 rooms + 25 untagged drawers
- Constitution #97 privacy isolation across doctor(), advisories, and static overflow metadata

Uses strictly anonymous fixtures (`alpha`, `beta`) to preserve Constitution #53 neutrality.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from loci import MemoryPalace, PersonaStore
from loci.palace import (
    DEFAULT_MAX_PRIVATE_STATIC,
    DEFAULT_MAX_SHARED_STATIC,
    DEFAULT_WAKEUP_MAP_MAX_CHARS,
    DEFAULT_WAKEUP_MAX_CHARS,
)


class TestDoctorAntiRatchetInvariants(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.personas_dir = self.root / "personas"
        self.db_path = self.root / "data" / "palace.db"
        store = PersonaStore(self.personas_dir)
        store.ensure_initialized()
        store.save_persona(
            persona_id="alpha",
            display_name="Alpha",
            aliases=["alpha"],
            prompt="# Identity\nAlpha persona.\n\n# Speech Style\nNeutral.\n\n# Style Reminder\nStay crisp.",
        )
        store.save_persona(
            persona_id="beta",
            display_name="Beta",
            aliases=["beta"],
            prompt="# Identity\nBeta persona.\n\n# Speech Style\nNeutral.\n\n# Style Reminder\nStay calm.",
        )
        store.set_default_persona("alpha")
        self.palace = MemoryPalace(db_path=self.db_path, personas_dir=self.personas_dir)
        self.palace.set_identity("Shared owner profile summary for testing.", scope="shared")
        self.palace.set_identity("Alpha concise identity summary.", scope="persona:alpha")
        self.palace.set_identity("Beta concise identity summary.", scope="persona:beta")

    def tearDown(self) -> None:
        self.palace.close()
        self.tmp_dir.cleanup()

    def test_200_dynamic_imp4_and_20_rooms_zero_warn_and_budget_invariant(self) -> None:
        # Healthy static baseline: S_pin=3, S_imp5=1 (S_static=4<=6), P_pin=2, P_imp5=1 (P_static=3<=4)
        for i in range(3):
            self.palace.remember(
                scope="shared",
                wing="master",
                room="rules",
                hall="rule",
                title=f"Core Rule #{i}",
                body=f"Rule body {i}",
                tags="rule",
                importance=5,
                pinned=True,
                dedupe=False,
            )
        self.palace.remember(
            scope="shared",
            wing="projects",
            room="alpha",
            hall="decision",
            title="Active Unpinned Constitution",
            body="Important constitutional note",
            tags="constitution",
            importance=5,
            pinned=False,
        )
        for i in range(2):
            self.palace.remember(
                persona="alpha",
                wing="private",
                room="bond",
                hall="emotion",
                title=f"Alpha Pin #{i}",
                body=f"Bond note {i}",
                tags="bond",
                importance=4,
                pinned=True,
                dedupe=False,
            )
        self.palace.remember(
            persona="alpha",
            wing="private",
            room="profile",
            hall="fact",
            title="Alpha Profile Anchor",
            body="Profile fact",
            tags="profile",
            importance=5,
            pinned=False,
        )
        for i in range(3):
            self.palace.post_lounge(
                body=f"Recent lounge message #{i}",
                channel="main",
                author="alpha",
                title=f"Lounge msg {i}",
            )

        # Accumulate 200 dynamic imp=4 drawers across 20 rooms (with long room names)
        for i in range(200):
            room_name = f"workspace_topic_room_{i % 20:02d}"
            if i < 150:
                self.palace.remember(
                    scope="shared",
                    wing="projects",
                    room=room_name,
                    hall="decision",
                    title=f"Shared Decision #{i} about subsystem architecture update",
                    body=f"Decision details {i}",
                    tags="decision",
                    importance=4,
                    pinned=False,
                    dedupe=False,
                )
            else:
                self.palace.remember(
                    persona="alpha",
                    wing="private",
                    room=room_name,
                    hall="fact",
                    title=f"Alpha Note #{i} about personal workflow memo",
                    body=f"Personal details {i}",
                    tags="note",
                    importance=4,
                    pinned=False,
                    dedupe=False,
                )

        # Add 25 old untagged knowledge drawers (120 days old) -> must remain INFO, never WARN
        old_ts = "2026-08-01T00:00:00.000Z"
        for i in range(25):
            d = self.palace.remember(
                scope="shared",
                wing="coding",
                room="legacy_notes",
                hall="fact",
                title=f"Old Untagged Fact #{i}",
                body=f"Legacy body {i}",
                tags="",
                importance=2,
                pinned=False,
                dedupe=False,
            )
            with self.palace.storage.write_tx() as conn:
                conn.execute(
                    "UPDATE drawers SET created_at = ?, updated_at = ?, last_accessed_at = ? WHERE id = ?",
                    (old_ts, old_ts, old_ts, d["id"]),
                )

        # Mark 5 shared imp=4 drawers as stale (>90 days) to verify advisory detection
        with self.palace.storage.write_tx() as conn:
            conn.execute(
                """
                UPDATE drawers SET updated_at = ?, last_accessed_at = ?
                WHERE id IN (
                    SELECT id FROM drawers
                    WHERE scope = 'shared' AND pinned = 0 AND importance = 4
                    ORDER BY id ASC LIMIT 5
                )
                """,
                (old_ts, old_ts),
            )

        wake = self.palace.wakeup(persona="alpha")
        self.assertLessEqual(len(wake["text"]), DEFAULT_WAKEUP_MAX_CHARS)
        self.assertEqual(wake["health_warning"], "")
        self.assertFalse(wake["health_signal_included"])
        self.assertNotIn("HEALTH[crowded]", wake["text"])
        self.assertEqual(wake["anchor_overflow"], 0)
        map_lines = [ln for ln in wake["text"].splitlines() if ln.startswith("MAP:")]
        self.assertEqual(len(map_lines), 1)
        self.assertLessEqual(len(map_lines[0]), DEFAULT_WAKEUP_MAP_MAX_CHARS)
        self.assertIn("rooms", map_lines[0])

        rep = self.palace.doctor(persona="alpha")
        warn_or_crit = [f for f in rep["findings"] if f["level"] in ("warn", "critical")]
        self.assertEqual(warn_or_crit, [], f"Unexpected WARN/CRIT findings: {warn_or_crit}")
        self.assertEqual(rep["grade"], "HEALTHY")
        self.assertTrue(rep["healthy"])
        self.assertEqual(rep["l1_anchors"]["shared_static_count"], 4)
        self.assertEqual(rep["l1_anchors"]["private_static_count"], 3)
        self.assertEqual(rep["l1_anchors"]["dynamic_total_count"], 200)
        self.assertGreater(rep["l1_anchors"]["dynamic_graduated_count"], 0)
        self.assertEqual(rep["l1_anchors"]["overflow_count"], 0)
        self.assertEqual(rep["l1_anchors"]["stale_imp4_90d_count"], 5)
        self.assertFalse(rep["wakeup_budget"]["truncated"])
        self.assertLessEqual(rep["wakeup_budget"]["packed_chars"], DEFAULT_WAKEUP_MAX_CHARS)
        self.assertLessEqual(rep["wakeup_budget"]["map_chars"], DEFAULT_WAKEUP_MAP_MAX_CHARS)
        self.assertGreater(rep["wakeup_budget"]["map_folded_count"], 0)
        adv_codes = {a["code"] for a in rep.get("advisories", [])}
        self.assertIn("dynamic_l2_queue", adv_codes)
        self.assertIn("stale_imp4_review", adv_codes)

        # Untagged 25 old drawers remain INFO with recent 30d breakdown
        unt_f = next(f for f in rep["findings"] if f["code"] == "untagged_drawers")
        self.assertEqual(unt_f["level"], "info")
        self.assertEqual(rep["search_hygiene"]["untagged_active_count"], 25)
        self.assertEqual(rep["search_hygiene"]["untagged_recent_30d_count"], 0)

    def test_mutually_exclusive_static_thresholds_and_no_double_counting(self) -> None:
        self.assertEqual(DEFAULT_MAX_SHARED_STATIC, 6)
        self.assertEqual(DEFAULT_MAX_PRIVATE_STATIC, 4)

        # Shared: 3 pinned (two imp=4, one imp=5) + 3 unpinned imp=5 -> S_pin=3, S_imp5_unpin=3, S_static=6 (OK)
        self.palace.remember(scope="shared", wing="m", room="r", hall="rule", title="S Pin 1", body="b", tags="t", importance=4, pinned=True)
        self.palace.remember(scope="shared", wing="m", room="r", hall="rule", title="S Pin 2", body="b", tags="t", importance=4, pinned=True)
        self.palace.remember(scope="shared", wing="m", room="r", hall="rule", title="S Pin 3", body="b", tags="t", importance=5, pinned=True)
        for i in range(3):
            self.palace.remember(scope="shared", wing="m", room="r", hall="rule", title=f"S Imp5 {i}", body="b", tags="t", importance=5, pinned=False)

        # Private: 3 pinned (imp=4/5 mixed) + 1 unpinned imp=5 -> P_pin=3, P_imp5_unpin=1, P_static=4 (OK)
        self.palace.remember(persona="alpha", wing="private", room="bond", hall="emotion", title="P Pin 1", body="b", tags="t", importance=4, pinned=True)
        self.palace.remember(persona="alpha", wing="private", room="bond", hall="emotion", title="P Pin 2", body="b", tags="t", importance=5, pinned=True)
        self.palace.remember(persona="alpha", wing="private", room="profile", hall="fact", title="P Pin 3", body="b", tags="t", importance=4, pinned=True)
        self.palace.remember(persona="alpha", wing="private", room="notes", hall="rule", title="P Imp5 0", body="b", tags="t", importance=5, pinned=False)

        # Also add 15 dynamic imp=4 drawers -> must not distort static counts
        for i in range(15):
            self.palace.remember(scope="shared", wing="projects", room="d", hall="decision", title=f"Dyn {i}", body="b", tags="t", importance=4, pinned=False)

        rep_ok = self.palace.doctor(persona="alpha")
        self.assertEqual(rep_ok["grade"], "HEALTHY")
        a_ok = rep_ok["l1_anchors"]
        self.assertEqual(a_ok["shared_pinned_count"], 3)
        self.assertEqual(a_ok["shared_imp5_unpinned_count"], 3)
        self.assertEqual(a_ok["shared_static_count"], 6)
        self.assertEqual(a_ok["private_pinned_count"], 3)
        self.assertEqual(a_ok["private_imp5_unpinned_count"], 1)
        self.assertEqual(a_ok["private_static_count"], 4)
        self.assertEqual(a_ok["dynamic_total_count"], 15)
        self.assertEqual(self.palace.wakeup(persona="alpha")["health_warning"], "")

        # +1 unpinned shared imp=5 -> S_static=7/6 WARN (no S_pin= overload)
        extra_s = self.palace.remember(scope="shared", wing="m", room="r", hall="rule", title="S Imp5 Extra", body="b", tags="t", importance=5, pinned=False)
        w_s = self.palace.wakeup(persona="alpha")
        self.assertIn("S_static=7/6", w_s["health_warning"])
        self.assertNotIn("S_pin=", w_s["health_warning"])
        r_s = self.palace.doctor(persona="alpha")
        self.assertEqual(r_s["grade"], "WARN")
        self.assertIn("l1_anchor_overflow", {f["code"] for f in r_s["findings"]})
        self.assertNotIn("shared_pinned_overload", {f["code"] for f in r_s["findings"]})
        self.palace.archive(extra_s["id"], persona="alpha")

        # +1 unpinned private imp=5 -> P_static=5/4 WARN (no P_pin= overload, beta unaffected!)
        extra_p = self.palace.remember(persona="alpha", wing="private", room="notes", hall="rule", title="P Imp5 Extra", body="b", tags="t", importance=5, pinned=False)
        w_p_alpha = self.palace.wakeup(persona="alpha")
        self.assertIn("P_static=5/4", w_p_alpha["health_warning"])
        self.assertNotIn("P_pin=", w_p_alpha["health_warning"])
        w_p_beta = self.palace.wakeup(persona="beta")
        self.assertEqual(w_p_beta["health_warning"], "")
        self.assertEqual(self.palace.doctor(persona="beta")["grade"], "HEALTHY")
        self.palace.archive(extra_p["id"], persona="alpha")

        # +1 shared pin (even imp=4) -> S_pin=4/3 AND S_static=7/6 WARN
        self.palace.remember(scope="shared", wing="m", room="r", hall="rule", title="S Pin 4", body="b", tags="t", importance=4, pinned=True)
        w_pin4 = self.palace.wakeup(persona="alpha")
        self.assertIn("S_pin=4/3", w_pin4["health_warning"])
        self.assertIn("S_static=7/6", w_pin4["health_warning"])

    def test_orthogonal_sql_no_slot_starvation_and_deterministic_id_desc(self) -> None:
        same_ts = "2026-12-20T00:00:00.000Z"
        s_static_ids = []
        for i in range(4):
            d = self.palace.remember(
                scope="shared",
                wing="master",
                room="rules",
                hall="rule",
                title=f"Shared Static #{i}",
                body="b",
                tags="t",
                importance=5,
                pinned=(i < 3),
                dedupe=False,
            )
            s_static_ids.append(d["id"])
        dyn_ids = []
        for i in range(10):
            d = self.palace.remember(
                scope="shared",
                wing="projects",
                room="arch",
                hall="decision",
                title=f"Shared Dyn Tie {i:02d}",
                body="b",
                tags="t",
                importance=4,
                pinned=False,
                dedupe=False,
            )
            dyn_ids.append(d["id"])
        with self.palace.storage.write_tx() as conn:
            conn.execute(
                f"UPDATE drawers SET updated_at = ? WHERE id IN ({','.join('?' for _ in dyn_ids)})",
                (same_ts, *dyn_ids),
            )

        priv_ids = []
        for i in range(3):
            d = self.palace.remember(
                persona="alpha",
                wing="private",
                room="bond",
                hall="emotion",
                title=f"Alpha Private Pin #{i}",
                body="secret",
                tags="bond",
                importance=4,
                pinned=True,
                dedupe=False,
            )
            priv_ids.append(d["id"])

        wake_a = self.palace.wakeup(persona="alpha")
        wake_b = self.palace.wakeup(persona="beta")
        self.assertEqual(wake_a["health_warning"], "")
        self.assertEqual(wake_b["health_warning"], "")

        # Every shared static item appears in L1[anchors] for alpha (zero private slot starvation)
        anchors_block_a = wake_a["text"].split("L1[anchors]:\n", 1)[1].split("\nMAP:", 1)[0]
        for sid in s_static_ids:
            self.assertIn(f"#{sid}[S", anchors_block_a)
        # Private items appear ONLY in L1[private:alpha], never duplicated in L1[anchors] or leaked to beta
        for pid in priv_ids:
            self.assertNotIn(f"#{pid}[P", anchors_block_a)
            self.assertIn(f"#{pid}[P", wake_a["text"])
            self.assertNotIn(f"#{pid}[P", wake_b["text"])

        # Deterministic id DESC ordering on equal updated_at in both wakeup() and wakeup_split()
        dyn_order_a = [
            int(ln.split("#", 1)[1].split("[", 1)[0])
            for ln in anchors_block_a.splitlines()
            if "Shared Dyn Tie" in ln
        ]
        self.assertEqual(dyn_order_a, sorted(dyn_order_a, reverse=True))
        self.assertEqual(dyn_order_a[:3], sorted(dyn_ids, reverse=True)[:3])

        split_a = self.palace.wakeup_split(persona="alpha", max_static_tokens=800, max_dynamic_tokens=700)
        dyn_order_split = [
            int(ln.split("#", 1)[1].split("[", 1)[0])
            for ln in split_a["dynamic_text"].splitlines()
            if "Shared Dyn Tie" in ln
        ]
        self.assertEqual(dyn_order_split, sorted(dyn_order_split, reverse=True))
        self.assertEqual(dyn_order_split[:3], sorted(dyn_ids, reverse=True)[:3])

    def test_worst_case_budget_stays_under_2000_chars(self) -> None:
        # 6 shared static (max) + 4 private static (max) + 12 shared dynamic + 3 lounge + 20 long rooms
        for i in range(6):
            self.palace.remember(
                scope="shared",
                wing="master",
                room="constitution",
                hall="rule",
                title=f"장문 공용 정적 헌법 규칙 #{i} " + ("핵심설계원칙" * 10),
                body="b",
                tags="rule",
                importance=5,
                pinned=(i < 3),
                dedupe=False,
            )
        for i in range(4):
            self.palace.remember(
                persona="alpha",
                wing="private",
                room="bond",
                hall="emotion",
                title=f"장문 사적 정적 관계 기록 #{i} " + ("소중한기억" * 10),
                body="b",
                tags="bond",
                importance=5,
                pinned=(i < 3),
                dedupe=False,
            )
        for i in range(12):
            self.palace.remember(
                scope="shared",
                wing="projects",
                room=f"long_project_room_{i:02d}",
                hall="decision",
                title=f"공용 동적 아키텍처 결정 #{i} — " + ("모듈구조설계" * 6),
                body="b",
                tags="decision",
                importance=4,
                pinned=False,
                dedupe=False,
            )
        for i in range(8):
            self.palace.remember(
                scope="shared",
                wing="archive",
                room=f"extra_topic_room_{i:02d}",
                hall="fact",
                title=f"추가 방 사실 #{i}",
                body="b",
                tags="fact",
                importance=2,
                pinned=False,
                dedupe=False,
            )
        for i in range(3):
            self.palace.post_lounge(
                body=f"최근 공용 라운지 메시지 #{i}",
                channel="main",
                author="alpha",
                title=f"[SYNC] 최근 라운지 요약 메시지 #{i}",
            )

        wake = self.palace.wakeup(persona="alpha")
        self.assertLessEqual(len(wake["text"]), DEFAULT_WAKEUP_MAX_CHARS)
        self.assertEqual(wake["health_warning"], "")
        self.assertIn("MAP:", wake["text"])
        map_line = next(ln for ln in wake["text"].splitlines() if ln.startswith("MAP:"))
        self.assertLessEqual(len(map_line), DEFAULT_WAKEUP_MAP_MAX_CHARS)
        rep = self.palace.doctor(persona="alpha")
        self.assertEqual(rep["grade"], "HEALTHY")
        self.assertFalse(rep["wakeup_budget"]["truncated"])

    def test_privacy_97_isolation_in_static_overflow_and_advisories(self) -> None:
        a_room = "ALPHA_SECRET_ROOM_X9"
        a_title = "ALPHA_SECRET_TITLE_X9"
        a_body = "ALPHA_SECRET_BODY_X9"
        b_room = "BETA_SECRET_ROOM_Y7"
        b_title = "BETA_SECRET_TITLE_Y7"
        b_body = "BETA_SECRET_BODY_Y7"
        for i in range(5):
            self.palace.remember(
                persona="alpha",
                wing="private",
                room=a_room,
                hall="rule",
                title=f"{a_title}_{i}",
                body=f"{a_body}_{i}",
                tags="sec",
                importance=5,
                pinned=False,
                dedupe=False,
            )
            self.palace.remember(
                persona="beta",
                wing="private",
                room=b_room,
                hall="rule",
                title=f"{b_title}_{i}",
                body=f"{b_body}_{i}",
                tags="sec",
                importance=5,
                pinned=False,
                dedupe=False,
            )

        rep_a = self.palace.doctor(persona="alpha")
        payload = json.dumps(rep_a, ensure_ascii=False)
        for sentinel in (a_room, a_title, a_body, b_room, b_title, b_body):
            self.assertNotIn(sentinel, payload)
        self.assertEqual(rep_a["l1_anchors"]["private_static_count"], 5)
        self.assertEqual(rep_a["l1_anchors"]["private_static_overflow"], 1)
        ov = rep_a["l1_anchors"]["overflow_sample"][0]
        self.assertEqual(ov["scope_class"], "private")
        self.assertEqual(ov["persona_id"], "alpha")
        for forbidden in ("wing", "room", "title", "body"):
            self.assertNotIn(forbidden, ov)


if __name__ == "__main__":
    unittest.main()
