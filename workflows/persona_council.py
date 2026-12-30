"""Method of Loci — Multi-Persona 3-Round Council Workflow (`run_workflow`).

Hybrid orchestration engine:
- When all participants use native tiers (`inherit` | `pro` | `flash` | `flash_lite`) with
  `effort="auto"`, runs natively via `run_workflow` persistent `agent()` sessions.
- When any participant specifies an exact model ID (e.g. `gemini-4-neon-xhigh`,
  `claude-opus-5-5-high`, `claude-sonnet-5-5`) or explicit reasoning effort (`low`..`max`),
  automatically routes to the `agy` CLI parallel runner (`--model`, `--effort`, `--resume`,
  `--json-schema`) using the user's Antigravity subscription quota.
"""

import os
import sys
from pathlib import Path


def _resolve_loci_root(raw_args):
    candidates = []
    explicit = str(raw_args.get("loci_root") or "").strip()
    if explicit:
        candidates.append(Path(explicit))
    env_root = os.environ.get("LOCI_ROOT_DIR", "").strip()
    if env_root:
        candidates.append(Path(env_root))
    if "__file__" in globals():
        candidates.append(Path(__file__).resolve().parent.parent)
    for ws in globals().get("WORKSPACES") or ():
        candidates.append(Path(ws))
    candidates.append(Path.cwd())

    for cand in candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if (resolved / "loci" / "council.py").is_file():
            return resolved
    raise RuntimeError(
        "Could not locate Method of Loci root containing loci/council.py. "
        "Pass Args.loci_root explicitly."
    )


raw_args = globals().get("args") or {}
if not isinstance(raw_args, dict):
    raise ValueError("Workflow Args must be a JSON object.")

topic = str(raw_args.get("topic") or "").strip()
if not topic:
    raise ValueError("Args['topic'] is required for Persona Council.")

loci_root = _resolve_loci_root(raw_args)
if str(loci_root) not in sys.path:
    sys.path.insert(0, str(loci_root))

from loci.council import (  # noqa: E402
    CASUAL_DEFAULT_MAX_SPEAKERS,
    CASUAL_MODE,
    CASUAL_MODE_LABEL,
    CASUAL_TURN_SCHEMA,
    CONSENSUS_SCHEMA,
    COUNCIL_PROFILE_BETA,
    CasualSessionStore,
    CouncilReplayLogger,
    DEFAULT_AGY_TURN_TIMEOUT_SEC,
    DEFAULT_CASUAL_TIMEOUT_SEC,
    ROUND1_SCHEMA,
    ROUND2_BETA_SCHEMA,
    ROUND2_SCHEMA,
    ROUND3_BETA_SCHEMA,
    ROUND3_SCHEMA,
    CouncilStateStore,
    _build_absent_member_result,
    append_council_metrics_record,
    apply_casual_efforts,
    build_casual_standing_prompt,
    build_casual_turn_prompt,
    build_consensus_prompt,
    build_council_metrics_record,
    build_round1_turn_prompt,
    build_round2_turn_prompt,
    build_round3_turn_prompt,
    build_standing_prompt,
    capture_workspace_snapshot,
    diff_workspace_snapshots,
    format_casual_transcript,
    format_council_report,
    format_model_spec_label,
    load_cached_model_catalog,
    mask_sensitive_text,
    order_casual_speakers,
    requires_agy_backend,
    resolve_chair_id,
    resolve_council_participants,
    run_casual_async,
    run_council_async,
    safe_sync_persona_mood,
    sanitize_casual_turn_output,
    sanitize_council_turn_output,
    summarize_casual_metrics,
    truncate_context_with_offload,
)
from loci.mood import PersonaMoodStore  # noqa: E402
from loci.registry import (  # noqa: E402
    PersonaStore,
    is_council_tier,
    max_participants_for_mode,
    normalize_casual_effort_pref,
    normalize_council_mode,
    normalize_council_profile,
)

personas_dir = Path(str(raw_args.get("personas_dir") or (loci_root / "personas")))
data_dir = Path(str(raw_args.get("data_dir") or (loci_root / "data")))

raw_personas = raw_args.get("personas")
explicit_all_personas = False
if isinstance(raw_personas, str):
    if raw_personas.strip().lower() in ("all", "*"):
        explicit_all_personas = True
        requested_personas = None
    else:
        requested_personas = [x.strip() for x in raw_personas.split(",") if x.strip()]
elif isinstance(raw_personas, list):
    cleaned_list = [str(x).strip() for x in raw_personas if str(x).strip()]
    if cleaned_list in (["all"], ["*"]):
        explicit_all_personas = True
        requested_personas = None
    else:
        requested_personas = cleaned_list or None
else:
    requested_personas = None

context_text = str(raw_args.get("context") or "").strip()
readonly = bool(raw_args.get("readonly", True))
include_memory = bool(raw_args.get("include_memory", True))
include_consensus = bool(raw_args.get("include_consensus", True))
save_state = bool(raw_args.get("save_state", True))
mood_ttl = float(raw_args.get("mood_ttl") or 180.0)
backend_pref = str(raw_args.get("backend") or "auto").strip().lower()
preferred_runner = str(raw_args.get("runner") or "").strip() or None
if backend_pref not in ("auto", "workflow", "agy", "runner") and preferred_runner is None:
    preferred_runner = backend_pref
turn_timeout = int(raw_args.get("turn_timeout") or DEFAULT_AGY_TURN_TIMEOUT_SEC)

store = PersonaStore(personas_dir)
stage_council_prefs = store.get_council_prefs()
if requested_personas is None and not explicit_all_personas:
    pref_members = stage_council_prefs.get("personas") or []
    if pref_members:
        requested_personas = list(pref_members)

raw_mode = raw_args.get("mode")
mode = normalize_council_mode(
    raw_mode if (raw_mode is not None and str(raw_mode).strip()) else stage_council_prefs.get("mode"),
    strict=False,
)
is_casual = mode == CASUAL_MODE

raw_profile = raw_args.get("profile")
council_profile = normalize_council_profile(
    raw_profile if (raw_profile is not None and str(raw_profile).strip()) else stage_council_prefs.get("profile"),
    strict=False,
)
is_beta = council_profile == COUNCIL_PROFILE_BETA
raw_snap_guard = raw_args.get("workspace_snapshot_guard")
snapshot_guard_opt = None if raw_snap_guard is None else bool(raw_snap_guard)

raw_rounds = raw_args.get("rounds")
if raw_rounds is None or str(raw_rounds).strip() == "":
    default_r = 1 if is_casual else 3
    rounds = max(1, min(3, int(stage_council_prefs.get("rounds") or default_r)))
else:
    rounds = max(1, min(3, int(raw_rounds)))

raw_max_speakers = raw_args.get("max_speakers")
if raw_max_speakers is None or str(raw_max_speakers).strip() == "":
    max_speakers = max(1, int(stage_council_prefs.get("casual_max_speakers") or CASUAL_DEFAULT_MAX_SPEAKERS))
else:
    max_speakers = max(1, int(raw_max_speakers))

raw_casual_effort = raw_args.get("casual_effort")
if raw_casual_effort is not None and str(raw_casual_effort).strip():
    casual_effort_pref = normalize_casual_effort_pref(str(raw_casual_effort), strict=False)
elif raw_args.get("default_effort") is not None and str(raw_args.get("default_effort")).strip():
    casual_effort_pref = str(raw_args.get("default_effort")).strip().lower()
else:
    casual_effort_pref = normalize_casual_effort_pref(stage_council_prefs.get("casual_effort"), strict=False)

raw_inject_mem = raw_args.get("inject_memory")
if raw_inject_mem is None:
    inject_memory_casual = bool(stage_council_prefs.get("inject_memory", False))
else:
    inject_memory_casual = bool(raw_inject_mem)

mood_store = PersonaMoodStore(data_dir / "persona_mood.json", personas_dir=personas_dir)
council_store = CouncilStateStore(data_dir / "council_state.json")

participants = resolve_council_participants(
    store,
    requested=requested_personas,
    models_override=raw_args.get("models"),
    efforts_override=raw_args.get("efforts"),
    specialties_override=raw_args.get("specialties"),
    default_model=raw_args.get("default_model"),
    default_effort=raw_args.get("default_effort"),
    max_participants=max_participants_for_mode(mode),
)
chair_id = resolve_chair_id(participants, store, requested_chair=raw_args.get("chair"))
chair_member = next(p for p in participants if p["id"] == chair_id)

use_runner = (
    backend_pref not in ("auto", "workflow")
    or preferred_runner is not None
    or (backend_pref == "auto" and requires_agy_backend(participants))
)
active_backend = (preferred_runner or ("agy" if backend_pref == "agy" else "runner")) if use_runner else "workflow"

if is_casual and use_runner:
    cached_catalog = load_cached_model_catalog(runner_id=preferred_runner, data_dir=data_dir)
    participants = apply_casual_efforts(
        participants,
        explicit_efforts=raw_args.get("efforts"),
        catalog=cached_catalog,
        default_effort=casual_effort_pref,
    )
    chair_member = next(p for p in participants if p["id"] == chair_id)

roster_line = ", ".join(
    f"{p['display_name']}({format_model_spec_label(p['model'], p.get('effort', 'auto'))})"
    for p in participants
)
if is_casual:
    log(f"[{CASUAL_MODE_LABEL} | {active_backend}] 대화: {topic}")
    log(f"[{CASUAL_MODE_LABEL}] 참여({len(participants)}명 · {rounds}R · 사고={casual_effort_pref} · 최대발화={min(len(participants), max_speakers)}명): {roster_line}")
else:
    prof_tag = f" · profile={council_profile}" if is_beta else ""
    log(f"[Persona Council | {active_backend}{prof_tag}] 안건: {topic}")
    log(f"[Persona Council] 참여({len(participants)}명 · {rounds}R · 의장={chair_member['display_name']}): {roster_line}")

session_id = f"{globals().get('CONVERSATION_ID', 'local')}:{globals().get('STEP_INDEX', 0)}"
casual_conv_key = str(raw_args.get("session_key") or globals().get("CONVERSATION_ID") or "local").strip() or "local"
reuse_session = bool(raw_args.get("reuse_session", True))

if is_casual and use_runner:
    raw_casual_timeout = raw_args.get("turn_timeout")
    casual_timeout = (
        int(raw_casual_timeout)
        if (raw_casual_timeout is not None and str(raw_casual_timeout).strip() != "")
        else None
    )
    casual_session_store = CasualSessionStore(data_dir / "casual_sessions.json")
    runner_res = await run_casual_async(
        topic=topic,
        participants=participants,
        chair_id=chair_id,
        mood_store=mood_store,
        council_store=council_store,
        session_store=casual_session_store,
        conversation_key=casual_conv_key,
        reuse_session=reuse_session,
        session_id=session_id,
        rounds=rounds,
        max_speakers=max_speakers,
        context=context_text,
        readonly=readonly,
        save_state=save_state,
        mood_ttl=mood_ttl,
        turn_timeout=casual_timeout,
        inject_memory=inject_memory_casual,
        memory_db_path=data_dir / "palace.db",
        memory_personas_dir=personas_dir,
        cwd=Path.cwd(),
        agy_bin=raw_args.get("agy_bin"),
        preferred_runner=preferred_runner,
        log_fn=log,
        phase_fn=phase,
    )
    print(runner_res["report"])
elif is_casual:
    import time as _t

    replay_logger = CouncilReplayLogger(data_dir / "council_replays" / "casual", session_id=session_id) if save_state else None
    casual_session_store = CasualSessionStore(data_dir / "casual_sessions.json")
    prior_sess = casual_session_store.get_session(casual_conv_key) if reuse_session else {}
    turn_index = int(prior_sess.get("turn_index") or 0)
    last_spoken_at = dict(prior_sess.get("last_spoken_at") or {})
    recent_prior = list(prior_sess.get("recent_transcript") or [])
    speaker_cap = max(1, min(len(participants), max_speakers))
    participant_ids = [p["id"] for p in participants]
    if save_state:
        st0 = council_store.start_session(
            session_id=session_id,
            topic=topic,
            participants=participants,
            chair_id=chair_id,
            total_rounds=rounds,
            backend="workflow",
            replay_file=str(replay_logger.log_path) if replay_logger else "",
            mode=CASUAL_MODE,
        )
        if replay_logger is not None:
            replay_logger.record(
                "session_start",
                round_id=1,
                seq=st0.get("seq"),
                extra={"mode": CASUAL_MODE, "topic": topic, "rounds": rounds, "max_speakers": speaker_cap, "turn_index": turn_index + 1},
            )

    member_agents = {}
    rounds_data = []
    transcript_so_far = []
    try:
        for rnum in range(1, rounds + 1):
            phase_label = CASUAL_MODE_LABEL if rounds == 1 else f"{CASUAL_MODE_LABEL} · {rnum}/{rounds}"
            phase(phase_label)
            ordered = order_casual_speakers(
                participants,
                topic=topic,
                default_persona_id=chair_id,
                round_num=rnum,
                rotation_offset=turn_index,
                last_spoken_at=last_spoken_at,
            )
            round_entries = []
            spoken_in_round = 0

            for idx, p in enumerate(ordered):
                pid = p["id"]
                if spoken_in_round >= speaker_cap:
                    listening_item = {
                        "speak": False,
                        "speech": "",
                        "mood": "default",
                        "reply_to": "user",
                        "escalate": False,
                        "_synced_mood": "default",
                        "_state": "listening",
                        "_duration_ms": 0,
                        "_char_count": 0,
                        "_sentence_count": 0,
                        "_over_limit": False,
                    }
                    if save_state:
                        council_store.update_participant(
                            pid,
                            round_id=rnum,
                            state="listening",
                            error_reason="",
                            speaking=False,
                            spoke=False,
                            reply_to="user",
                            clear_speech=True,
                            duration_ms=0,
                        )
                    round_entries.append({"member": p, "result": listening_item})
                    continue

                if pid not in member_agents:
                    tier_model = p["model"] if is_council_tier(p["model"]) else "inherit"
                    member_agents[pid] = agent(
                        build_casual_standing_prompt(
                            p,
                            participants,
                            topic=topic,
                            context=context_text,
                            backend="workflow",
                        ),
                        role=f"{p['display_name']} · 티타임",
                        type_name="self",
                        workspace="inherit",
                        model=tier_model,
                    )

                must_speak = spoken_in_round == 0 and (idx == 0 or idx == len(ordered) - 1)
                if save_state:
                    council_store.update_participant(pid, round_id=rnum, state="thinking", error_reason="", speaking=True)

                turn_prompt = build_casual_turn_prompt(
                    p,
                    topic=topic,
                    round_num=rnum,
                    total_rounds=rounds,
                    transcript_so_far=transcript_so_far,
                    recent_prior=recent_prior,
                    must_speak=must_speak,
                    backend="workflow",
                )
                t0 = _t.monotonic()
                try:
                    res = await member_agents[pid](turn_prompt, CASUAL_TURN_SCHEMA)
                    dur_ms = int(round((_t.monotonic() - t0) * 1000))
                    raw_dict = dict(res) if isinstance(res, dict) else {"speak": True, "speech": str(res), "mood": "default", "reply_to": "user"}
                    item = sanitize_casual_turn_output(raw_dict, self_id=pid, participant_ids=participant_ids)
                    synced = safe_sync_persona_mood(mood_store, pid, item.get("mood"), ttl_seconds=mood_ttl, source="casual", fallback="default")
                    item["_synced_mood"] = synced
                    spoke_now = bool(item.get("speak") and item.get("speech"))
                    item["_state"] = "done" if spoke_now else "passed"
                    item["_duration_ms"] = dur_ms

                    if spoke_now:
                        spoken_in_round += 1
                        last_spoken_at[pid] = turn_index + rnum
                        transcript_so_far.append((p, item))
                        log(f"[티타임 R{rnum}] {p['display_name']} -> {item['reply_to']} ({synced} · {item['_char_count']}자): {item['speech'][:80]}")
                    else:
                        log(f"[티타임 R{rnum}] {p['display_name']} 표정 반응 ({synced})")

                    if save_state:
                        st_u = council_store.update_participant(
                            pid,
                            round_id=rnum,
                            mood=synced,
                            state=item["_state"],
                            error_reason="",
                            latest_speech=item["speech"] if spoke_now else None,
                            clear_speech=(not spoke_now),
                            speaking=False,
                            spoke=spoke_now,
                            reply_to=item["reply_to"],
                            escalate=bool(item.get("escalate")),
                            char_count=int(item.get("_char_count") or 0),
                            over_limit=bool(item.get("_over_limit")),
                            duration_ms=dur_ms,
                        )
                        if replay_logger is not None:
                            replay_logger.record(
                                "casual_turn" if spoke_now else "casual_pass",
                                round_id=rnum,
                                seq=st_u.get("seq"),
                                persona_id=pid,
                                model=p["model"],
                                effort=p.get("effort", "auto"),
                                prompt_text=turn_prompt,
                                duration_ms=dur_ms,
                                schema_ok=True,
                                state=item["_state"],
                                structured_output=item,
                            )
                    round_entries.append({"member": p, "result": item})
                except Exception as exc:
                    dur_ms = int(round((_t.monotonic() - t0) * 1000))
                    err_msg = str(exc)
                    cat = "timeout" if "timeout" in err_msg.lower() else "error"
                    safe_sync_persona_mood(mood_store, pid, "default", ttl_seconds=mood_ttl, source="casual", fallback="default")
                    absent = _build_absent_member_result(p, category=cat, error_text=err_msg, round_num=rnum)
                    absent["speak"] = False
                    absent["reply_to"] = "user"
                    absent["escalate"] = False
                    absent["_duration_ms"] = dur_ms
                    if save_state:
                        council_store.update_participant(
                            pid,
                            round_id=rnum,
                            mood="default",
                            state=absent["_state"],
                            error_reason=absent["_error"],
                            speaking=False,
                            spoke=False,
                            duration_ms=dur_ms,
                        )
                    log(f"[티타임 R{rnum}] {p['display_name']} 불참 ({absent['_state']})")
                    round_entries.append({"member": p, "result": absent})

            rounds_data.append({"round": rnum, "title": CASUAL_MODE_LABEL, "entries": round_entries})
            if not any(not e["result"].get("_absent") for e in round_entries):
                raise RuntimeError(f"All casual participants failed in Round {rnum}.")

        metrics = summarize_casual_metrics(rounds_data)
        metrics["turn_index"] = turn_index + 1
        if save_state:
            if reuse_session:
                casual_session_store.record_turn(
                    casual_conv_key,
                    participants=participants,
                    rounds_data=rounds_data,
                )
            st_fin = council_store.finish_session(
                status="completed",
                metrics=metrics,
                escalate_suggested=bool(metrics.get("escalate_suggested")),
            )
            if replay_logger is not None:
                replay_logger.record("session_finish", round_id=rounds, seq=st_fin.get("seq"), state="completed", extra={"mode": CASUAL_MODE, "metrics": metrics})

        print(
            format_casual_transcript(
                topic=topic,
                participants=participants,
                rounds_data=rounds_data,
                backend="workflow",
                metrics=metrics,
            )
        )
    except Exception as exc:
        if save_state:
            st_err = council_store.finish_session(status="error", error=str(exc))
            if replay_logger is not None:
                replay_logger.record("session_finish", round_id=rounds, seq=st_err.get("seq"), state="error", error=str(exc))
        raise
    finally:
        for pid in list(member_agents.keys()):
            del member_agents[pid]
elif use_runner:
    runner_res = await run_council_async(
        topic=topic,
        participants=participants,
        chair_id=chair_id,
        mood_store=mood_store,
        council_store=council_store,
        session_id=session_id,
        rounds=rounds,
        context=context_text,
        readonly=readonly,
        include_memory=include_memory,
        include_consensus=include_consensus,
        save_state=save_state,
        mood_ttl=mood_ttl,
        turn_timeout=turn_timeout,
        cwd=Path.cwd(),
        agy_bin=raw_args.get("agy_bin"),
        preferred_runner=preferred_runner,
        log_fn=log,
        phase_fn=phase,
        profile=council_profile,
        workspace_snapshot_guard=snapshot_guard_opt,
        artifacts_dir=data_dir / "council_artifacts",
    )
    print(runner_res["report"])
else:
    eff_context_wf = context_text
    if is_beta and context_text:
        eff_context_wf, wf_offload = truncate_context_with_offload(
            context_text,
            artifact_dir=data_dir / "council_artifacts",
            label=f"wf_ctx_{session_id.replace(':', '_')[:24]}",
        )
        if wf_offload:
            log(f"[beta] 대용량 배경 절단 및 오프로드: {len(context_text)}c -> {len(eff_context_wf)}c ({wf_offload})")
    wf_run_snap = (is_beta if snapshot_guard_opt is None else snapshot_guard_opt)
    wf_snap_before = capture_workspace_snapshot(Path.cwd()) if wf_run_snap else None
    replay_logger = CouncilReplayLogger(data_dir / "council_replays", session_id=session_id, profile=council_profile) if save_state else None
    if save_state:
        st0 = council_store.start_session(
            session_id=session_id,
            topic=topic,
            participants=participants,
            chair_id=chair_id,
            total_rounds=rounds,
            backend="workflow",
            replay_file=str(replay_logger.log_path) if replay_logger else "",
            profile=council_profile,
        )
        if replay_logger is not None:
            replay_logger.record("session_start", round_id=1, seq=st0.get("seq"), profile=council_profile, extra={"profile": council_profile, "topic": topic, "rounds": rounds})

    # Persistent multi-turn native workflow agents keep prompt & codebase context warm across rounds
    member_agents = {}
    for p in participants:
        short_spec = p["specialty"][:24]
        tier_model = p["model"] if is_council_tier(p["model"]) else "inherit"
        member_agents[p["id"]] = agent(
            build_standing_prompt(
                p,
                participants,
                topic=topic,
                context=eff_context_wf,
                readonly=readonly,
                include_memory_hint=include_memory,
                profile=council_profile,
            ),
            role=f"{p['display_name']} · {short_spec}",
            type_name="self",
            workspace="inherit",
            model=tier_model,
        )

    async def _run_wf_member(p, round_num, turn_prompt, schema):
        import time as _t

        pid = p["id"]
        t0 = _t.monotonic()
        try:
            res = await member_agents[pid](turn_prompt, schema)
            dur_ms = int(round((_t.monotonic() - t0) * 1000))
            raw_dict = dict(res) if isinstance(res, dict) else {"stance": "", "speech": str(res), "mood": "default"}
            item = sanitize_council_turn_output(raw_dict, round_num=round_num)
            synced = safe_sync_persona_mood(mood_store, pid, item.get("mood"), ttl_seconds=mood_ttl, fallback="default")
            item["_synced_mood"] = synced
            item["_state"] = "done"
            item["_duration_ms"] = dur_ms
            if save_state:
                stance_val = str(item.get("final_verdict") or item.get("stance") or item.get("shift") or "")
                st_u = council_store.update_participant(
                    pid,
                    round_id=round_num,
                    mood=synced,
                    state="done",
                    error_reason="",
                    latest_stance=stance_val,
                    latest_speech=str(item.get("speech") or ""),
                    speaking=False,
                    duration_ms=dur_ms,
                )
                if replay_logger is not None:
                    replay_logger.record(
                        "member_done",
                        round_id=round_num,
                        seq=st_u.get("seq"),
                        persona_id=pid,
                        model=p["model"],
                        effort=p.get("effort", "auto"),
                        prompt_text=turn_prompt,
                        duration_ms=dur_ms,
                        schema_ok=True,
                        state="done",
                        structured_output=item,
                    )
            return p, item
        except Exception as exc:
            dur_ms = int(round((_t.monotonic() - t0) * 1000))
            err_msg = str(exc)
            cat = "timeout" if "timeout" in err_msg.lower() else "error"
            safe_sync_persona_mood(mood_store, pid, "default", ttl_seconds=mood_ttl, fallback="default")
            absent = _build_absent_member_result(p, category=cat, error_text=err_msg, round_num=round_num)
            absent["_duration_ms"] = dur_ms
            if save_state:
                st_f = council_store.update_participant(
                    pid,
                    round_id=round_num,
                    mood="default",
                    state=absent["_state"],
                    error_reason=absent["_error"],
                    latest_stance=absent["stance"],
                    latest_speech=absent["speech"],
                    speaking=False,
                    duration_ms=dur_ms,
                )
                if replay_logger is not None:
                    replay_logger.record(
                        "member_failed",
                        round_id=round_num,
                        seq=st_f.get("seq"),
                        persona_id=pid,
                        model=p["model"],
                        effort=p.get("effort", "auto"),
                        prompt_text=turn_prompt,
                        duration_ms=dur_ms,
                        schema_ok=False,
                        state=absent["_state"],
                        error=err_msg,
                    )
            log(f"[R{round_num}] {p['display_name']} 불참 ({absent['_state']}): {absent['_error'][:120]}")
            return p, absent

    rounds_data = []
    consensus_result = None

    try:
        # ── Round 1: Independent specialty opening statements ─────────
        phase("Round 1 · 독립 발제")
        r1_pairs = list(
            await parallel(
                participants,
                lambda p: _run_wf_member(p, 1, build_round1_turn_prompt(p, total_rounds=rounds), ROUND1_SCHEMA),
            )
        )
        if not any(not item.get("_absent") for _p, item in r1_pairs):
            raise RuntimeError("All council participants failed in Round 1 (quorum not met).")
        for p, item in r1_pairs:
            if not item.get("_absent"):
                log(f"[R1] {p['display_name']} ({item['_synced_mood']}): {item.get('stance') or ''}")

        rounds_data.append(
            {
                "round": 1,
                "title": "독립 발제",
                "entries": [{"member": p, "result": item} for p, item in r1_pairs],
            }
        )
        if save_state:
            council_store.update_round(
                current_round=2 if rounds >= 2 else 1,
                phase="Round 2 · 교차 토론" if rounds >= 2 else "Round 1 완료",
                round_results=r1_pairs,
                speaking_next=(rounds >= 2),
            )

        final_pairs = r1_pairs

        # ── Round 2: Cross-examination & peer debate ──────────────────
        if rounds >= 2:
            phase("Round 2 · 교차 토론")
            r2_pairs = list(
                await parallel(
                    participants,
                    lambda p: _run_wf_member(
                        p,
                        2,
                        build_round2_turn_prompt(p, r1_pairs, total_rounds=rounds),
                        ROUND2_BETA_SCHEMA if is_beta else ROUND2_SCHEMA,
                    ),
                )
            )
            if not any(not item.get("_absent") for _p, item in r2_pairs):
                raise RuntimeError("All council participants failed in Round 2 (quorum not met).")
            for p, item in r2_pairs:
                if not item.get("_absent"):
                    log(f"[R2] {p['display_name']} ({item.get('shift', 'maintain')} · {item['_synced_mood']})")

            rounds_data.append(
                {
                    "round": 2,
                    "title": "교차 토론",
                    "entries": [{"member": p, "result": item} for p, item in r2_pairs],
                }
            )
            if save_state:
                council_store.update_round(
                    current_round=3 if rounds >= 3 else 2,
                    phase="Round 3 · 최종 정리" if rounds >= 3 else "의장 종합 정리",
                    round_results=r2_pairs,
                    speaking_next=(rounds >= 3 or include_consensus),
                )
            final_pairs = r2_pairs

        # ── Round 3: Final verdicts & action items ────────────────────
        if rounds >= 3:
            phase("Round 3 · 최종 정리")
            r3_pairs = list(
                await parallel(
                    participants,
                    lambda p: _run_wf_member(
                        p,
                        3,
                        build_round3_turn_prompt(p, final_pairs, total_rounds=rounds),
                        ROUND3_BETA_SCHEMA if is_beta else ROUND3_SCHEMA,
                    ),
                )
            )
            if not any(not item.get("_absent") for _p, item in r3_pairs):
                raise RuntimeError("All council participants failed in Round 3 (quorum not met).")
            for p, item in r3_pairs:
                if not item.get("_absent"):
                    log(f"[R3] {p['display_name']} ({item['_synced_mood']}): {item.get('final_verdict') or ''}")

            rounds_data.append(
                {
                    "round": 3,
                    "title": "최종 정리",
                    "entries": [{"member": p, "result": item} for p, item in r3_pairs],
                }
            )
            if save_state:
                council_store.update_round(
                    current_round=3,
                    phase="의장 종합 정리" if include_consensus else "완료",
                    round_results=r3_pairs,
                    speaking_next=include_consensus,
                )
            final_pairs = r3_pairs

        # ── Chair Consensus Synthesis ─────────────────────────────────
        if include_consensus and len(participants) >= 2 and rounds >= 2:
            present_members = [m for m, r in final_pairs if not r.get("_absent")]
            effective_chair = chair_member
            if present_members and all(m["id"] != chair_id for m in present_members):
                effective_chair = present_members[0]
            phase(f"최종 종합 · 의장 {effective_chair['display_name']}")
            try:
                cons_raw = await member_agents[effective_chair["id"]](
                    build_consensus_prompt(effective_chair, final_pairs, topic=topic),
                    CONSENSUS_SCHEMA,
                )
                consensus_result = dict(cons_raw) if isinstance(cons_raw, dict) else {"summary": str(cons_raw)}
                log(f"[Consensus] {consensus_result.get('summary', '')[:120]}")
            except Exception as exc:
                log(f"[Consensus] 의장 합의 생략 ({exc})")
                consensus_result = {
                    "summary": f"의장 종합 정리 중 오류가 발생해 토론 원문만 저장했습니다 ({mask_sensitive_text(str(exc))[:140]}).",
                    "consensus_points": [],
                    "open_tradeoffs": [],
                    "recommended_next_steps": [],
                }

        if wf_run_snap and wf_snap_before is not None:
            wf_snap_after = capture_workspace_snapshot(Path.cwd())
            wf_snap_report = diff_workspace_snapshots(wf_snap_before, wf_snap_after)
            if not wf_snap_report.get("clean"):
                viol_paths = ", ".join(v["path"] for v in (wf_snap_report.get("violations") or [])[:5])
                log(f"[beta][SNAPSHOT WARNING] readonly 변경 탐지({len(wf_snap_report['violations'])}건): {viol_paths}")
            if replay_logger is not None:
                replay_logger.record("workspace_snapshot", round_id=rounds, profile=council_profile, extra=wf_snap_report)
        else:
            wf_snap_report = None

        if save_state:
            st_fin = council_store.finish_session(status="completed", consensus=consensus_result)
            if replay_logger is not None:
                replay_logger.record("session_finish", round_id=rounds, seq=st_fin.get("seq"), state="completed", profile=council_profile)
            try:
                wf_bm = {
                    "snapshot_violations": len((wf_snap_report or {}).get("violations") or []),
                    "context_offloaded": bool(is_beta and context_text and len(eff_context_wf) < len(context_text)),
                }
                append_council_metrics_record(
                    data_dir / "council_metrics.jsonl",
                    build_council_metrics_record(
                        session_id=session_id,
                        profile=council_profile,
                        backend="workflow",
                        status="completed",
                        topic=topic,
                        rounds_planned=rounds,
                        rounds_data=rounds_data,
                        participants=participants,
                        chair_id=chair_id,
                        beta_metrics=wf_bm,
                        replay_file=str(replay_logger.log_path) if replay_logger else "",
                    ),
                )
            except OSError:
                pass

        report = format_council_report(
            topic=topic,
            participants=participants,
            chair_id=chair_id,
            rounds_data=rounds_data,
            consensus=consensus_result,
            backend="workflow",
        )
        print(report)
    except Exception as exc:
        if save_state:
            st_err = council_store.finish_session(status="error", error=str(exc))
            if replay_logger is not None:
                replay_logger.record("session_finish", round_id=rounds, seq=st_err.get("seq"), state="error", error=str(exc))
            try:
                append_council_metrics_record(
                    data_dir / "council_metrics.jsonl",
                    build_council_metrics_record(
                        session_id=session_id,
                        profile=council_profile,
                        backend="workflow",
                        status="error",
                        topic=topic,
                        rounds_planned=rounds,
                        rounds_data=rounds_data,
                        participants=participants,
                        chair_id=chair_id,
                        replay_file=str(replay_logger.log_path) if replay_logger else "",
                        error=str(exc),
                    ),
                )
            except OSError:
                pass
        raise
    finally:
        for pid in list(member_agents.keys()):
            del member_agents[pid]
