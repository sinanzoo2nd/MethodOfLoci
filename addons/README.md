# Method of Loci — Addons

`addons/` 폴더는 Method of Loci 코어(`loci/`) 및 Persona Studio(`adapters/persona_studio.py`)에 외부 앱 연동을 플러그인 방식으로 결합하는 확장 영역입니다.

- 공식 내장 애드온: `addons/antigravity/`, `addons/risuai/`, `addons/spotify/` (Git 추적 대상; `addons/spotify/*.local.json`은 개인 설정·토큰 격리 제외)
- 개인/커스텀 애드온: `addons/<my_app>/` (`.gitignore`에 의해 기본 제외되므로 개인 앱 연동 코드를 안전하게 추가·제거 가능)

## 공식 애드온 필수 규약

- `.gitignore`의 `!addons/<id>/` 허용 목록에 등록되어 Git으로 공개 추적되는 모든 공식 애드온은 반드시 `addons/<id>/README.md`를 동봉해야 합니다.
- 각 공식 애드온 `README.md`에는 사전 요구사항, 설치·설정·인증 절차, 주요 기능 또는 도구 목록, 보안·약관 주의사항을 빠짐없이 작성합니다.
- 새 공식 애드온을 추가할 때는 루트 `README.md`의 `공식 애드온 가이드` 표와 `문서 및 테스트` 목록에도 해당 `addons/<id>/README.md` 링크를 반드시 연결합니다.
- 위 규약은 `tests/test_architecture_contracts.py`의 `test_official_addons_have_readme_and_root_links` 계약 테스트로 자동 검증됩니다.

## 자동 탐지 규칙

`loci.discover_addons()`는 `addons/*/addon.py` 파일을 자동 탐색하여 다음 중 하나를 로드합니다.

- `create_addon() -> AddonPlugin` 팩토리 함수 (권장)
- `loci.AddonPlugin`을 상속하고 `id` 속성이 비어 있지 않은 클래스

애드온이 로드되면 별도 코어 수정 없이 다음 UI·CLI와 프로토콜 능력이 자동 연결됩니다.

- Persona Studio:
  - 상단 `경로 설정` 모달: `config_fields()` 입력란 + 파일/폴더 탐색기
  - `01 기본 정보 · 스코프` 탭: `persona_fields()` 메타 입력란 및 `opt_in_per_persona=True` 동기화 토글
  - `03 앱별 애드온` 탭: `personas/<id>/addons/<addon_id>.md` 전용 편집기 및 기본 템플릿 삽입 버튼
  - 좌측 사이드바: `supports_hotswap=True` 시 즉시 핫스왑 버튼, `supports_import=True` 시 역수입 버튼, 페르소나별 뱃지
- CLI:
  - `py -3 adapters/cli.py persona addons`
  - `py -3 adapters/cli.py persona addon-enable <addon_id>`
  - `py -3 adapters/cli.py persona addon-disable <addon_id>`
  - `py -3 adapters/cli.py persona sync --targets <addon_id>`
  - `py -3 adapters/cli.py persona import <addon_id>`
- 전역 ON/OFF: `personas/config.json`의 `addons.<addon_id>.enabled`가 단일 SSOT입니다. 기본값은 `true`이며, 꺼 두면 동기화·역수입·사이드바 뱃지·호환 MCP 호출이 파일 삭제 없이 건너뛰어집니다. Persona Studio `03 애드온` 탭의 `ON · 끄기` / `OFF · 켜기` 버튼 또는 위 CLI 명령으로 즉시 전환합니다.
- 선택적 v4 프로토콜 확장(`loci/contracts.py`):
  - `create_turn_runner(**kwargs) -> Optional[TurnRunner]`: 원탁 회의와 티타임 오케스트레이터에 커스텀 LLM 실행기를 제공합니다. `cli.py council --runner <addon_id>` 또는 `LOCI_TURN_RUNNER=<addon_id>`로 선택됩니다.
  - `create_stage_host_provider(**kwargs) -> Optional[StageHostProvider]`: Persona Stage 서버에 호스트 텔레메트리, 할당량, 대화 목록, 슬롯 점검, 프리로드 스크립트, 호스트 런타임 환경변수 해석(`resolve_runtime_env`)을 제공합니다. `LOCI_STAGE_HOST=<addon_id>` 또는 `--host-provider <addon_id>`로 선택됩니다.
- `opt_in_per_persona = False` / `supports_prompt_addon = False`: 페르소나별 프롬프트 동기화 체크박스 및 편집기, 합성 미리보기에서 제외되는 독립 유틸리티 · MCP 애드온(예: `addons/spotify/`)을 선언할 수 있습니다. `utility_status()`(로컬 전용, 비밀값·네트워크 호출 금지)와 선택적 `init_utility_config()`(덮어쓰기 금지형 예제 복제)를 구현하면 Persona Studio `03 애드온` 탭 상단 요약 점프 칩과 하단 전역 카드에 자동 노출되며, `safe_utility_status()`가 허용 키 화이트리스트·상태 열거형·자유 텍스트 민감 패턴 마스킹·예외 격리를 수행합니다.
- 의존성 경계 규칙: 코어(`loci/`)와 Layer 2(`adapters/`, `workflows/`, `sidecars/loci_stage/`)는 애드온 패키지를 정적 import하지 않습니다. 상세 규약은 [docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md)를 참고하십시오.

## 최소 애드온 작성 예시

`addons/my_app/addon.py` 파일을 만들고 아래 인터페이스를 구현하십시오.

```python
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from loci.addons import AddonPlugin, FieldSpec, _atomic_write_json, backup_if_changed
from loci.registry import PersonaStore


class MyAppAddon(AddonPlugin):
    id = "my_app"
    display_name = "My App"
    description = "My App personas.json 단방향 동기화"
    badge_label = "MYAPP"
    order = 50

    opt_in_per_persona = True
    supports_import = False
    supports_hotswap = False
    addon_md_hint = "My App 동기화 시 프롬프트 하단에 자동 합본"

    def config_fields(self) -> List[FieldSpec]:
        return [
            FieldSpec(key="export_path", label="My App JSON 출력 경로", kind="file"),
        ]

    def persona_fields(self) -> List[FieldSpec]:
        return [
            FieldSpec(key="export_key", label="My App 키 이름", kind="text", placeholder="비워두면 표시 이름 사용"),
        ]

    def sync(
        self,
        *,
        store: PersonaStore,
        addon_cfg: Dict[str, Any],
        db_path: Path,
        legacy_json_path: Path,
    ) -> Dict[str, Any]:
        raw_path = str(addon_cfg.get("export_path") or "").strip()
        if not raw_path:
            return {"target": self.id, "ok": True, "skipped": True, "reason": "export_path not configured"}

        target = Path(raw_path)
        payload: Dict[str, str] = {}
        for p in store.list_all():
            if self.id not in (p.get("targets") or []):
                continue
            key = (p.get("addon_meta") or {}).get(self.id, {}).get("export_key") or p["display_name"]
            payload[key] = self.compose_prompt(store, p["id"])

        import json

        serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        backed_up = backup_if_changed(target, serialized)
        _atomic_write_json(target, payload)
        return {
            "target": self.id,
            "ok": True,
            "path": str(target),
            "backed_up": backed_up,
            "exported_keys": list(payload.keys()),
        }


def create_addon() -> AddonPlugin:
    return MyAppAddon()
```
