"""Anonymous, generic regression suite for ToDo #28 (v4.7.3):

Covers:
1. `wakeup_split()` `lounge_rooms` parity (default `None` backward-compat, `('main',)` shields
   social episodes even after 5 consecutive `lounge/dev` sync commits).
2. Generic, relationship-free `PersonaRegistry.format_registered_roster()` across anonymous
   configurations: solo (1 persona = 0 bytes), pair (2), 5-member, 12-member, 15/30-member
   dual-cap truncation, work-team, duplicate/generic `Assistant` disambiguation, `roster_visible`
   opt-out & type coercion, Unicode NFC + `Cc`/`Cf`/bidi + delimiter sanitization + 24-char cap,
   and cross-persona byte determinism (`self` excluded from markers).
3. Dual-track recall golden set: global `loci/search.py` keeps dev/release docs #1 for
   Antigravity queries (`v4.7.0`, `member_e puppet`), while RisuAI `hub_router.py` 1+conditional-1
   hybrid quota bucketing guarantees `lounge/main` tag-only episodes survive heavy OOC flooding,
   negative-mention project matches, empty daily buckets (fallback), and tech-keyword unlocking.
4. `hub_router.py` dual instructions (`static_prefix` mode-invariant continuity 2 lines + roster,
   4-mode `mode_reminder` tail cues including `companion_card`).
5. `sync_ledger.py` `strip_injected_memory_echo()` guard prevents recall echo loops while
   preserving normal prose and fenced code blocks.
6. Constitutional #53 neutrality guard over newly added generic prompt/roster AST strings.
"""

from __future__ import annotations

import ast
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from loci import LocalHubConfigStore, MemoryPalace, PersonaMoodStore, PersonaRegistry, PersonaStore
from loci.registry import (
    DEFAULT_ROSTER_MAX_CHARS,
    DEFAULT_ROSTER_MAX_ENTRIES,
    DEFAULT_ROSTER_NAME_MAX_CHARS,
    normalize_roster_visible,
    sanitize_roster_display_name,
)
from loci.sync_ledger import strip_injected_memory_echo
from sidecars.loci_stage.hub_router import (
    HubRouter,
    _STATIC_CONTINUITY_BLOCK,
    _classify_recall_bucket,
    _is_tech_query,
    _select_risuai_recall_rows,
)


def _make_store(personas_dir: Path, specs: list[dict]) -> PersonaStore:
    store = PersonaStore(personas_dir)
    store.ensure_initialized(bootstrap_example=False)
    for idx, sp in enumerate(specs):
        store.save_persona(
            persona_id=sp["id"],
            display_name=sp.get("display_name", sp["id"]),
            aliases=sp.get("aliases"),
            prompt=sp.get("prompt", f"# Role\n- {sp['id']}"),
            roster_visible=sp.get("roster_visible"),
        )
        if idx == 0:
            store.set_default_persona(sp["id"])
    return store


class TestTodo28GenericRosterAndRecall(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # 1. wakeup_split lounge_rooms filter parity
    def test_wakeup_split_lounge_rooms_shields_main_from_dev_syncs(self) -> None:
        pdir = self.root / "p_split"
        db = self.root / "split.db"
        _make_store(pdir, [{"id": "member_a", "display_name": "Alpha"}, {"id": "member_b", "display_name": "Beta"}])
        with MemoryPalace(db_path=db, personas_dir=pdir) as p:
            ep = p.remember(
                scope="shared",
                wing="lounge",
                room="main",
                hall="episode",
                title="첫 전체 티타임 기록",
                body="주인공과 멤버들이 함께 모인 일상 기록",
                tags="teatime,member_b",
                importance=3,
            )
            # Push 5 newer lounge/dev sync entries
            for i in range(5):
                p.remember(
                    scope="shared",
                    wing="lounge",
                    room="dev",
                    hall="chat",
                    title=f"[SYNC] v4.9.{i} release pushed",
                    body=f"dev log {i}",
                    tags="release,sync",
                    importance=2,
                )
            # Default (lounge_rooms=None) preserves legacy behavior (dev rows crowd out main)
            unfiltered = p.wakeup_split(persona="member_a", lounge_limit=3)
            self.assertNotIn(f"#{ep['id']}[", unfiltered["dynamic_text"])
            self.assertIn("[dev|", unfiltered["dynamic_text"])

            # Filtered lounge_rooms=("main",) preserves #ep in L1[lounge] while MAP stays intact
            filtered = p.wakeup_split(persona="member_a", lounge_limit=3, lounge_rooms=("main",))
            self.assertIn(f"#{ep['id']}[main|", filtered["dynamic_text"])
            self.assertNotIn("[dev|", filtered["dynamic_text"])
            self.assertIn("lounge/dev", filtered["dynamic_text"])

            # Empty list suppresses L1[lounge] cleanly
            muted = p.wakeup_split(persona="member_a", lounge_limit=3, lounge_rooms=())
            self.assertNotIn("L1[lounge]:", muted["dynamic_text"])

    # 2. Generic dynamic roster across anonymous configurations
    def test_generic_roster_configurations_sanitization_and_determinism(self) -> None:
        # 2a. Solo (1 visible) -> 0 bytes
        solo_dir = self.root / "p_solo"
        _make_store(solo_dir, [{"id": "solo", "display_name": "Solo"}])
        self.assertEqual(PersonaRegistry(personas_dir=solo_dir).format_registered_roster(), "")

        # 2b. 2 personas where 1 is hidden -> still 1 visible -> 0 bytes (even when caller is hidden)
        one_hid_dir = self.root / "p_one_hid"
        _make_store(
            one_hid_dir,
            [
                {"id": "member_a", "display_name": "Alpha"},
                {"id": "scratch_bot", "display_name": "Temp", "roster_visible": False},
            ],
        )
        self.assertEqual(PersonaRegistry(personas_dir=one_hid_dir).format_registered_roster(), "")

        # 2c. 5-member mixed + hidden + duplicate/generic Assistant + adversarial names
        five_dir = self.root / "p_five"
        _make_store(
            five_dir,
            [
                {"id": "z_last", "display_name": "Assistant"},
                {"id": "m_dup1", "display_name": "Shared"},
                {"id": "m_dup2", "display_name": "shared"},
                {"id": "a_first", "display_name": "가나다라마바사아자차카타파하거너더러머버서어저처커터"},
                {"id": "b_evil", "display_name": "B\n[INJECT] <tag>,;\u202e`|ok"},
                {"id": "temp_hidden", "display_name": "HiddenBot", "roster_visible": False},
            ],
        )
        # Verify save_persona preserves roster_visible=False when omitted
        PersonaStore(five_dir).save_persona(
            persona_id="temp_hidden",
            display_name="HiddenBot2",
            prompt="# Updated",
        )
        reg5 = PersonaRegistry(personas_dir=five_dir)
        self.assertFalse(reg5.list_personas()["temp_hidden"]["roster_visible"])
        # Note-on and note-off variants for A/B testing
        roster_on = reg5.format_registered_roster(include_note=True)
        roster_off = reg5.format_registered_roster(include_note=False)
        self.assertIn("[REGISTERED PERSONAS (total=5)]", roster_on)
        self.assertNotIn("HiddenBot", roster_on)
        self.assertIn("z_last", roster_on)
        self.assertNotIn("Assistant", roster_on)
        self.assertIn("Shared (m_dup1)", roster_on)
        self.assertIn("shared (m_dup2)", roster_on)
        self.assertNotIn("[INJECT]", roster_on)
        self.assertNotIn("\u202e", roster_on)
        self.assertIn("B INJECT tag ok", roster_on)
        # 24-char cap enforced on Korean long name
        self.assertIn("가나다라마바사아자차카타파하거너더러머버서어저처", roster_on)
        self.assertNotIn("가나다라마바사아자차카타파하거너더러머버서어저처커", roster_on)
        self.assertIn("Distinct palace entries;", roster_on)
        self.assertNotIn("Distinct palace entries;", roster_off)
        # Ensure byte determinism across repeated calls and zero self-markers
        self.assertEqual(roster_on, reg5.format_registered_roster(include_note=True))
        self.assertNotIn("(self)", roster_on)
        self.assertNotIn("(you)", roster_on)

        # 2d. 15-member and 30-member large roster dual caps (12 entries / ~240 chars list)
        fifteen_dir = self.root / "p_15"
        _make_store(
            fifteen_dir,
            [{"id": f"agent_{i:02d}", "display_name": f"Agent{i:02d}"} for i in range(15)],
        )
        r15 = PersonaRegistry(personas_dir=fifteen_dir).format_registered_roster()
        self.assertIn("[REGISTERED PERSONAS (total=15)]", r15)
        self.assertIn("Agent00", r15)
        self.assertIn("Agent11", r15)
        self.assertNotIn("Agent12", r15)
        self.assertIn("(showing first 12 of 15)", r15)
        self.assertNotIn("loci_recall", r15)

        thirty_dir = self.root / "p_30"
        _make_store(
            thirty_dir,
            [{"id": f"w_{i:02d}", "display_name": f"매우긴이름멤버번호{i:02d}번"} for i in range(30)],
        )
        r30 = PersonaRegistry(personas_dir=thirty_dir).format_registered_roster()
        self.assertIn("[REGISTERED PERSONAS (total=30)]", r30)
        list_line_30 = r30.splitlines()[1]
        self.assertLessEqual(len(list_line_30), DEFAULT_ROSTER_MAX_CHARS + 32)
        self.assertIn("showing first ", r30)
        self.assertIn(" of 30)", r30)

        # 2e. Type coercion rules for roster_visible + sanitize_roster_display_name NFC/blank
        self.assertTrue(normalize_roster_visible(None))
        self.assertTrue(normalize_roster_visible("true"))
        self.assertTrue(normalize_roster_visible("unexpected_val"))
        self.assertFalse(normalize_roster_visible(False))
        self.assertFalse(normalize_roster_visible("false"))
        self.assertFalse(normalize_roster_visible("0"))
        self.assertFalse(normalize_roster_visible("off"))
        self.assertEqual(sanitize_roster_display_name("   \n\u200b\u202e", persona_id="pid_x"), "pid_x")
        self.assertEqual(sanitize_roster_display_name("a" * 40, persona_id="pid_y"), "a" * DEFAULT_ROSTER_NAME_MAX_CHARS)
        self.assertEqual(DEFAULT_ROSTER_MAX_ENTRIES, 12)
        self.assertEqual(DEFAULT_ROSTER_NAME_MAX_CHARS, 24)

    # 3. Dual-track recall golden set & 1+conditional-1 hybrid bucket
    def test_dual_track_recall_and_hybrid_bucket_golden_set(self) -> None:
        pdir = self.root / "p_recall"
        db = self.root / "recall.db"
        _make_store(
            pdir,
            [
                {"id": "member_a", "display_name": "Alpha"},
                {"id": "member_e", "display_name": "멤버E"},
                {"id": "sparse_p", "display_name": "Sparse"},
            ],
        )
        with MemoryPalace(db_path=db, personas_dir=pdir) as p:
            # Dev / release records + negative mention record
            dev_rel = p.remember(
                scope="shared",
                wing="projects",
                room="core",
                hall="decision",
                title="v4.7.0 릴리스 및 멤버E 퍼펫 검증 완료",
                body="멤버E 관련 v4.7.0 퍼펫 빌드 및 배포 완료",
                tags="v4.7.0,멤버E,puppet,release",
                importance=3,
            )
            p.remember(
                scope="shared",
                wing="projects",
                room="addon",
                hall="decision",
                title="모듈 분리 개편 및 멤버E 제외 완료",
                body="멤버E 항목은 분리 모듈에서 제외 완료",
                tags="멤버E,module,excluded",
                importance=3,
            )
            for i in range(4):
                p.remember(
                    scope="shared",
                    wing="projects",
                    room="core",
                    hall="decision",
                    title=f"멤버E 작업 로그 {i} 정리",
                    body=f"멤버E 관련 프로젝트 기술 기록 {i}",
                    tags="멤버E,dev",
                    importance=3,
                )
            # Heavy OOC flooding (24 rows) to push lounge/main outside 20-row overfetch!
            for i in range(24):
                p.remember(
                    persona="member_a",
                    wing="risuai",
                    room="ooc",
                    hall="episode",
                    title=f"OOC: 멤버E 대화 턴 {i}",
                    body=f"멤버E 멤버E 멤버E 반복 에코 본문 {i}",
                    tags="ooc,risuai,pure_ooc",
                    importance=3,
                    dedupe=False,
                )
            # Core social episode where '멤버E' is ONLY in tags/body (not in title)
            social_main = p.remember(
                scope="shared",
                wing="lounge",
                room="main",
                hall="episode",
                title="첫 전체 다과회: 로스터리 탐방과 디저트",
                body="새로 합류한 멤버E 포함 전원 첫 다과회를 진행했다.",
                tags="teatime,멤버E,coffee",
                importance=3,
            )
            social_intro = p.remember(
                scope="shared",
                wing="lounge",
                room="main",
                hall="episode",
                title="티타임: 멤버E 합류 예고",
                body="멤버E 합류 계획 공유",
                tags="teatime,멤버E",
                importance=3,
            )

            # Antigravity global search contract MUST stay #1 for dev/release queries
            ag_ver = p.recall(persona="member_a", query="v4.7.0", limit=3)
            self.assertEqual(ag_ver[0]["id"], dev_rel["id"])
            ag_puppet = p.recall(persona="member_a", query="멤버E puppet", limit=3)
            self.assertEqual(ag_puppet[0]["id"], dev_rel["id"])

            # RisuAI hybrid bucket MUST rescue lounge/main social episodes via conditional +1 fallback
            with mock.patch.object(p, "recall", wraps=p.recall) as spy_recall:
                selected = _select_risuai_recall_rows(p, query="멤버E", persona="member_a", limit=6)
                self.assertEqual(spy_recall.call_count, 2, "Expected 1 overfetch + 1 conditional lounge/main rescue")

            sel_ids = {r["id"] for r in selected}
            self.assertIn(social_main["id"], sel_ids)
            self.assertIn(social_intro["id"], sel_ids)
            # OOC room hard-capped at 1
            ooc_count = sum(1 for r in selected if _classify_recall_bucket(r)[0] == "ooc_log")
            self.assertLessEqual(ooc_count, 1)
            # Check full-quota behavior when daily_social has >= 3 hits and other/dev compete
            p.remember(
                scope="shared",
                wing="lounge",
                room="main",
                hall="episode",
                title="추가 다과회: 멤버E 후일담",
                body="멤버E와 차를 마시며 나눈 대화",
                tags="teatime,멤버E",
                importance=3,
            )
            p.remember(
                scope="shared",
                wing="master",
                room="notes",
                hall="fact",
                title="멤버E 일반 참고 메모",
                body="멤버E 관련 일반 메모",
                tags="멤버E,note",
                importance=4,
            )
            full_sel = _select_risuai_recall_rows(p, query="멤버E", persona="member_a", limit=6)
            self.assertEqual(len(full_sel), 6)
            self.assertGreaterEqual(
                sum(1 for r in full_sel if _classify_recall_bucket(r)[0] == "daily_social"),
                3,
            )
            self.assertLessEqual(
                sum(1 for r in full_sel if _classify_recall_bucket(r)[0] == "ooc_log"),
                1,
            )
            self.assertLessEqual(
                sum(1 for r in full_sel if _classify_recall_bucket(r)[0] == "dev_project"),
                1,
            )

            # Tech/version query unlocks dev_project cap
            self.assertTrue(_is_tech_query("멤버E 퍼펫 v4.7.0"))
            self.assertFalse(_is_tech_query("오늘 멤버E랑 커피 얘기 어땠어?"))
            tech_sel = _select_risuai_recall_rows(p, query="멤버E v4.7.0", persona="member_a", limit=6)
            self.assertIn(dev_rel["id"], [r["id"] for r in tech_sel[:2]])
            self.assertGreaterEqual(
                sum(1 for r in tech_sel if _classify_recall_bucket(r)[0] == "dev_project"),
                2,
            )

        # Empty daily bucket fallback (persona with zero daily/lounge memories still gets project hits)
        empty_db = self.root / "empty_daily.db"
        with MemoryPalace(db_path=empty_db, personas_dir=pdir) as p2:
            for i in range(4):
                p2.remember(
                    scope="shared",
                    wing="projects",
                    room="sys",
                    hall="decision",
                    title=f"시스템 설계 노트 {i}",
                    body=f"공통 아키텍처 {i}",
                    tags="arch",
                    importance=3,
                )
            fb_rows = _select_risuai_recall_rows(p2, query="시스템", persona="sparse_p", limit=4)
            self.assertEqual(len(fb_rows), 4)

    # 4. hub_router dual instructions, roster injection, mode reminders, and static_hash stability
    def test_hub_router_injects_roster_continuity_and_mode_reminders(self) -> None:
        pdir = self.root / "p_hub"
        db = self.root / "hub.db"
        _make_store(
            pdir,
            [
                {"id": "member_a", "display_name": "Alpha"},
                {"id": "member_b", "display_name": "Beta"},
            ],
        )
        cfg_store = LocalHubConfigStore(self.root / "data" / "local_hub.json")
        tok = cfg_store.get_token()
        mood_store = PersonaMoodStore(self.root / "data" / "persona_mood.json", personas_dir=pdir)
        now_box = {"ts": datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)}
        router = HubRouter(
            db_path=db,
            personas_dir=pdir,
            mood_store=mood_store,
            auth_store=cfg_store,
            now_provider=lambda: now_box["ts"],
        )
        with MemoryPalace(db_path=db, personas_dir=pdir) as p:
            p.remember(
                scope="shared",
                wing="lounge",
                room="main",
                hall="episode",
                title="일상 차 모임",
                body="멤버들과 담소",
                tags="member_b",
            )
            for i in range(3):
                p.remember(
                    scope="shared",
                    wing="lounge",
                    room="dev",
                    hall="chat",
                    title=f"[SYNC] v4.9.{i}",
                    body="dev note",
                    tags="sync",
                )

        headers = {"Host": "127.0.0.1:8765", "X-Loci-Hub-Token": tok}
        st1, p1, _ = router.handle_post(
            "/api/v1/palace/context",
            {"origin_mode": "pure_ooc", "persona": "member_a", "query": "member_b", "max_wakeup_tokens": 1200},
            headers,
        )
        self.assertEqual(st1, 200)
        self.assertIn("[REGISTERED PERSONAS (total=2)]", p1["static_prefix"])
        self.assertIn("[LOCI MEMORY CONTINUITY]", p1["static_prefix"])
        self.assertIn("Memory priority:", p1["dynamic_tail"])
        self.assertNotIn("[dev|", p1["dynamic_tail"])

        # Same persona/mode after clock advances keeps static_prefix byte-identical
        now_box["ts"] = datetime(2026, 12, 20, 12, 5, 0, tzinfo=timezone.utc)
        st2, p2, _ = router.handle_post(
            "/api/v1/palace/context",
            {"origin_mode": "pure_ooc", "persona": "member_a", "query": "member_b", "max_wakeup_tokens": 1200},
            headers,
        )
        self.assertEqual(st2, 200)
        self.assertEqual(p1["static_prefix"], p2["static_prefix"])
        self.assertEqual(p1["static_hash"], p2["static_hash"])

        # Check rp_guest, hybrid_ooc, companion_card reminders & identical continuity block
        for mode, expected_cue in (
            ("rp_guest", "never mention roster or storage metadata"),
            ("hybrid_ooc", "inside `<loci_ooc>`"),
            ("companion_card", "Stay in character without mentioning roster"),
        ):
            st_m, pm, _ = router.handle_post(
                "/api/v1/palace/context",
                {
                    "origin_mode": mode,
                    "persona": "member_a",
                    "query": "member_b",
                    "include_prompt": mode != "companion_card",
                    "max_wakeup_tokens": 1200,
                },
                headers,
            )
            self.assertEqual(st_m, 200)
            self.assertIn(_STATIC_CONTINUITY_BLOCK, pm["static_prefix"])
            self.assertIn(expected_cue, pm["dynamic_tail"])

    # 5. Echo guard strips echoed injected memory blocks while keeping prose and code blocks
    def test_strip_injected_memory_echo_preserves_prose_and_code_fences(self) -> None:
        raw = (
            "<loci:memory:dynamic>\n[LOCI RECALL]\n- leaked item\n</loci:memory:dynamic>\n"
            "[LOCI RECALL]\n- [2026-12-20] old snippet\n\n"
            "[REGISTERED PERSONAS (total=2)]\nAlpha, Beta\nDistinct palace entries; do not invent unrecorded relationships or familiarity.\n"
            "실제 응답 본문입니다.\n"
            "```text\n<loci:memory:static>예시</loci:memory:static>\n[LOCI RECALL]\n- code sample\n```"
        )
        cleaned = strip_injected_memory_echo(raw)
        self.assertIn("실제 응답 본문입니다.", cleaned)
        self.assertNotIn("leaked item", cleaned)
        self.assertNotIn("old snippet", cleaned)
        self.assertNotIn("Alpha, Beta", cleaned)
        # Fenced code examples stay intact
        self.assertIn("code sample", cleaned)

        # Bullet block immediately followed by prose without blank line keeps prose
        tight = "[LOCI RECALL]\n- echoed\n바로 이어지는 정상 문장"
        self.assertEqual(strip_injected_memory_echo(tight), "바로 이어지는 정상 문장")

    # 6. Constitutional #53 neutrality guard (structural & generic relationship terms only; NO private names!)
    def test_constitutional_53_neutrality_of_public_roster_and_prompts(self) -> None:
        generic_relationship_terms = ("가족", "와이푸", "메이드", "다섯 식구", "5인", "family", "waifu", "maid")
        target_symbols = {
            Path(r"B:\MethodOfLoci\loci\registry.py"): {"format_registered_roster"},
            Path(r"B:\MethodOfLoci\sidecars\loci_stage\hub_router.py"): {"_STATIC_CONTINUITY_BLOCK", "handle_post"},
        }
        violations: list[str] = []
        for path, symbols in target_symbols.items():
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                match = False
                if isinstance(node, ast.FunctionDef) and node.name in symbols:
                    match = True
                elif isinstance(node, ast.Assign):
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name) and tgt.id in symbols:
                            match = True
                if not match:
                    continue
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                        low = sub.value.lower()
                        for term in generic_relationship_terms:
                            if term.lower() in low:
                                violations.append(f"{path.name}:{sub.lineno}: contains '{term}'")
        self.assertEqual(violations, [], f"Constitutional #53 neutrality violations: {violations}")


if __name__ == "__main__":
    unittest.main()
