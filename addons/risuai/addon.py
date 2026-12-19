"""Official built-in PocketRisu / RisuAI Addon for Method of Loci (v2.4.0).

Unified Plugin + Module architecture (zero per-persona `.charx` card export):
- `method_of_loci.module.charx`: lightweight UI/toggle/display module (`namespace=method_of_loci`)
  with master ON/OFF switch (`loci_enabled`), 2-way companion mode (`RP Direct Guest` / `Pure OOC`),
  and live Studio active persona tracking (`스튜디오 활성 자동 추종` + pinned companion override).
- `method_of_loci_hub.js`: read-only Plugin API v3 bridge (`zero dbWrite`) that fetches the live
  SSOT persona prompt and Memory Palace context per turn from the Local HTTP Hub (`127.0.0.1:8765`).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

from loci.addons import AddonPlugin, FieldSpec, _atomic_write_text
from loci.registry import BASE_DIR, PersonaStore

DEFAULT_RISUAI_PROMPT_ADDON = """# Method of Loci — PocketRisu 연동 규칙

- 이 페르소나는 Method of Loci 기억의 궁전과 실시간으로 연결된 공식 Loci 동료입니다.
- 시스템 블록 `<loci:memory>...</loci:memory>`에 전달된 기억은 과거의 실제 대화 및 공유 프로필이므로 자연스럽게 이어갑니다.
- RP 직접 참가 모드에서는 기존 RP 장면과 캐릭터들 사이에 직접 등장해 함께 상호작용하되, 응답 맨 끝에 `<loci_ooc companion="...">...</loci_ooc>` 태그로 1~2줄 체험 소감만 남겨 기억의 궁전에 분리 저장합니다.
- 감정이 뚜렷한 분기점에는 선택적으로 `<loci_mood>표정ID</loci_mood>`를 남겨 Persona Stage와 표정을 동기화할 수 있습니다.
"""

PRESET_AUTHOR_CONTRACT_MD = """# Method of Loci Preset Author Opt-In Contract

이 규약은 RisuAI 프롬프트 프리셋 제작자가 내장 OOC 캐릭터 프롬프트를 Method of Loci 모듈과 충돌 없이 공존시키고 싶을 때 사용하는 초경량 표준 계약입니다.

## Public Module Signals

- 불변 모듈 네임스페이스: `method_of_loci`
- 설치 및 활성 여부 조회: `{{moduleenabled::method_of_loci}}`
- Method of Loci 연동 마스터 스위치: `{{getglobalvar::toggle_loci_enabled}}`
  - `1`: 연동 활성화, 기억 주입·로어북·스테이징·저장 모두 동작
  - `0` 또는 미설정: 완전 차단, 일반 RP 전용 격리 상태이며 프리셋 내장 OOC가 그대로 동작
- Loci 동료 모드 전역 토글: `{{getglobalvar::toggle_loci_ooc_mode}}`
  - `0`: RP 직접 참가 모드, 활성 Loci 동료가 RP 장면에 직접 등장하고 말미에 `<loci_ooc>` 체험 소감을 남김
  - `1`: 순수 OOC 모드, 현재 카드의 RP를 잠시 멈추고 활성 Loci 동료와 단둘이 대화
- Loci 동료 선택 전역 토글: `{{getglobalvar::toggle_loci_companion}}`
  - `0`: Persona Studio 현재 활성 페르소나 실시간 자동 추종
  - `1..N`: 등록된 특정 페르소나 직접 고정

## Three-Line Opt-In Snippet for Preset Authors

프리셋 내부의 기본 OOC 캐릭터 프롬프트 블록을 아래 CBS 조건문으로 감싸면, 사용자가 Method of Loci 연동 활성화 스위치를 켰을 때만 프리셋 OOC가 깔끔하게 자리를 양보하고 꺼져 있을 때는 원래대로 동작합니다.

```text
{{#when::{{not::{{and::{{moduleenabled::method_of_loci}}::{{getglobalvar::toggle_loci_enabled}}}}}}}}
... 기존 프리셋 내장 OOC 캐릭터 프롬프트 ...
{{/when}}
```

## Non-Invasive Guarantee

- Method of Loci 플러그인은 타사 프리셋 텍스트를 정규식으로 삭제하거나 변조하지 않습니다.
- 프리셋 제작자가 이 계약을 채택하지 않아도 Method of Loci는 기본 비침습 단일 `<loci:memory>` 블록 주입으로 안전하게 동작합니다.
"""


def _ensure_root_on_path() -> None:
    root_str = str(BASE_DIR)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)


class RisuAiAddon(AddonPlugin):
    """Official PocketRisu (Windows Native Node Portable) / RisuAI addon (Plugin + Module only)."""

    id = "risuai"
    display_name = "PocketRisu / RisuAI"
    description = (
        "포켓리스 Windows 네이티브 Node 포터블 전용 통합 번들 — "
        "캐릭터 카드 분리 없이 범용 모듈(.module.charx)과 동적 플러그인(.js) 2종만으로 "
        "Persona Studio 활성 페르소나와 기억의 궁전을 실시간 양방향 연동합니다."
    )
    badge_label = "RISU"
    order = 30

    opt_in_per_persona = False
    supports_import = False
    supports_hotswap = False

    addon_md_hint = "PocketRisu/RisuAI 전용 프롬프트 추가 지침 (선택)"
    default_prompt_addon = DEFAULT_RISUAI_PROMPT_ADDON

    def config_fields(self) -> List[FieldSpec]:
        return [
            FieldSpec(
                key="export_dir",
                label="내보내기 폴더 (모듈·플러그인 출력)",
                kind="dir",
                default=str(BASE_DIR / "data" / "risuai_exports"),
                placeholder=str(BASE_DIR / "data" / "risuai_exports"),
            ),
            FieldSpec(
                key="hub_url",
                label="로컬 HTTP Hub 주소 (127.0.0.1 고정 권장)",
                kind="text",
                default="http://127.0.0.1:8765",
                placeholder="http://127.0.0.1:8765",
            ),
        ]

    def persona_fields(self) -> List[FieldSpec]:
        return []

    def sync(
        self,
        *,
        store: PersonaStore,
        addon_cfg: Dict[str, Any],
        db_path: Path,
        legacy_json_path: Path,
    ) -> Dict[str, Any]:
        _ensure_root_on_path()
        from addons.risuai.module_builder import export_loci_module_charx
        from addons.risuai.plugin_builder import DEFAULT_HUB_URL, export_loci_plugin_js
        from addons.risuai.version import RISUAI_BUNDLE_VERSION

        raw_dir = str(addon_cfg.get("export_dir") or "").strip()
        if not raw_dir:
            return {
                "target": self.id,
                "ok": True,
                "skipped": True,
                "reason": "export_dir not configured",
                "synced": [],
            }

        export_root = Path(raw_dir)
        export_root.mkdir(parents=True, exist_ok=True)
        hub_url = str(addon_cfg.get("hub_url") or DEFAULT_HUB_URL).strip() or DEFAULT_HUB_URL

        all_personas = store.list_all()
        module_res = export_loci_module_charx(
            store,
            export_root / "method_of_loci.module.charx",
        )
        plugin_res = export_loci_plugin_js(
            store,
            export_root / "method_of_loci_hub.js",
            hub_url=hub_url,
        )
        contract_path = export_root / "PRESET_AUTHOR_CONTRACT.md"
        _atomic_write_text(contract_path, PRESET_AUTHOR_CONTRACT_MD)

        return {
            "target": self.id,
            "ok": True,
            "architecture": "plugin_module_only",
            "bundle_version": RISUAI_BUNDLE_VERSION,
            "export_dir": str(export_root),
            "hub_url": hub_url,
            "cards": [],
            "module": module_res,
            "plugin": plugin_res,
            "module_bundled": True,
            "plugin_bundled": True,
            "preset_contract": str(contract_path),
            "synced": [
                {
                    "id": str(rec["id"]),
                    "mode": "dynamic_hub",
                    "module_path": module_res["path"],
                    "plugin_path": plugin_res["path"],
                }
                for rec in all_personas
            ],
        }


def create_addon() -> AddonPlugin:
    return RisuAiAddon()


__all__ = [
    "DEFAULT_RISUAI_PROMPT_ADDON",
    "PRESET_AUTHOR_CONTRACT_MD",
    "RisuAiAddon",
    "create_addon",
]
