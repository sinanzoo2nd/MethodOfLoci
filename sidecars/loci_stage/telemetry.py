"""Deprecated compatibility shim — Antigravity telemetry now lives in `addons/antigravity/telemetry.py`.

Kept only so legacy imports (`from sidecars.loci_stage.telemetry import ...`) remain non-breaking.
`sidecars/loci_stage/server.py` does not import this module directly; it depends only on `StageHostProvider`.
"""

from __future__ import annotations

from addons.antigravity.telemetry import (  # noqa: F401
    ConversationServiceClient,
    FailClosedQuotaClient,
    IncrementalTranscriptScanner,
    MODEL_LIMITS,
    V1_SEGMENT_RE,
    VALID_CONV_ID_RE,
    _merge_quota_with_agy_usage,
    format_model_label,
    is_valid_conversation_id,
    parse_agy_usage_output,
    parse_user_status_quota,
    resolve_app_data_dir,
    resolve_model_limits,
)
