# Method of Loci — Addons

`addons/` 폴더는 Method of Loci 코어(`loci/`) 및 Persona Studio(`adapters/persona_studio.py`)에 외부 앱 연동을 플러그인 방식으로 결합하는 확장 영역입니다.

- 공식 내장 애드온: `addons/antigravity/` (Git 추적 대상)
- 개인/커스텀 애드온: `addons/<my_app>/` (`.gitignore`에 의해 기본 제외되므로 개인 앱 연동 코드를 안전하게 추가·제거 가능)

## 자동 탐지 규칙

`loci.discover_addons()`는 `addons/*/addon.py` 파일을 자동 탐색하여 다음 중 하나를 로드합니다.

1. `create_addon() -> AddonPlugin` 팩토리 함수 (권장)
2. `loci.AddonPlugin`을 상속하고 `id` 속성이 비어 있지 않은 클래스

애드온이 로드되면 별도 코어 수정 없이 다음 UI·CLI가 자동 생성됩니다.

- **Persona Studio**:
  - 상단 `경로 설정` 모달: `config_fields()` 입력란 + 파일/폴더 탐색기
  - `01 기본 정보 · 스코프` 탭: `persona_fields()` 메타 입력란 및 `opt_in_per_persona=True` 동기화 토글
  - `03 앱별 애드온` 탭: `personas/<id>/addons/<addon_id>.md` 전용 편집기 및 기본 템플릿 삽입 버튼
  - 좌측 사이드바: `supports_hotswap=True` 시 즉시 핫스왑 버튼, `supports_import=True` 시 역수입 버튼, 페르소나별 뱃지
- **CLI**:
  - `py -3 adapters/cli.py persona addons`
  - `py -3 adapters/cli.py persona sync --targets <addon_id>`
  - `py -3 adapters/cli.py persona import <addon_id>`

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
