# Method of Loci Antigravity Addon

Antigravity 환경에서 Method of Loci를 단일 핫스왑 슬롯으로 연동하는 공식 내장 애드온입니다. 재기동 없이 활성 페르소나를 교체하고 MCP 서버, Persona Stage `AUX_PANE` 사이드카, `persona-council` 스킬, 프라이버시 및 슬롯 주입 훅을 자동으로 번들링합니다.

## 핵심 기능

- 단일 핫스왑 슬롯: 지정한 플러그인 폴더의 `rules/AGENTS.md`만 원자적으로 교체해 재기동 없이 활성 페르소나를 전환합니다.
- 기본 `pointer` 모드: 전역 `rules/AGENTS.md`에 페르소나 프롬프트 본문을 직접 기록하지 않고 슬롯 포인터와 보안·위임 규칙만 남깁니다. 일반 1대1 대화에서는 `PreInvocation` 훅이 현재 활성 페르소나 본문을 동적 주입하고, `[LOCI_PERSONA_OVERRIDE]` 위임·원탁 세션에서는 주입을 생략합니다.
- 자동 번들링: 전역 `mcp_config.json`에 `method-of-loci`가 없을 때만 플러그인 내부 `mcp_config.json`을 생성하고, `sidecars/loci-stage/sidecar.json`, `hooks.json`, `skills/persona-council/SKILL.md`를 내용 변경 시에만 기록합니다.
- 멀티-페르소나 백엔드 연동: `create_turn_runner()`가 `agy` CLI 기반 `AgyTurnRunner`를, `create_stage_host_provider()`가 `AntigravityStageHostProvider`를 동적 제공합니다.

## 설정 항목

Persona Studio의 `경로 설정` 모달 또는 `personas/config.json`의 `addons.antigravity`에서 설정합니다.

- `plugins_dir`: Antigravity 플러그인 폴더 경로입니다. 비어 있지 않은 기본 경로 `~/.gemini/config/plugins`가 존재하면 최초 동기화 시 자동 감지됩니다.
- `slot_plugin`: 단일 핫스왑 대상 플러그인명입니다. 기본값은 `Persona-Studio`입니다.
- `slot_mode`: 기본값 `pointer`는 전역 `AGENTS.md` 본문 비노출 및 `PreInvocation` 훅 주입 방식이며, `inline`은 레거시 본문 직접 기록 방식입니다.

## 동기화 및 핫스왑

- Persona Studio에서 `전체 앱 동기화` 또는 좌측 사이드바의 핫스왑 버튼을 누르면 슬롯 파일이 갱신됩니다.
- CLI에서도 바로 실행할 수 있습니다.

```powershell
py -3 adapters/cli.py persona sync --targets antigravity
py -3 adapters/cli.py persona switch <persona_id>
```

## 구성 파일

- `addon.py`: `AntigravityAddon` 플러그인 본체, 슬롯 상태 점검, 자동 번들링, `TurnRunner` 및 `StageHostProvider` 팩토리
- `persona_switch_hook.py`: `SessionStart` / `PreInvocation` 훅 스크립트. `pointer` 모드 본문 주입 및 Stage 리모컨 원탁·티타임 모드 지시 주입
- `privacy_guard_hook.py`: `PreToolUse` 프라이버시 차단 훅. 타 페르소나의 `prompt.md`, `addons/*.md`, `versions/`, 타 대화 `transcript.jsonl`, `.locienc` 열람을 차단하고 2등급 쉘 우회 시도를 `data/privacy_audit.jsonl`에 메타데이터만 기록
- `runner.py`: `agy` CLI 모델 카탈로그 조회 및 정밀 모델 `TurnRunner`
- `stage_host.py`: Persona Stage용 `StageHostProvider` 구현
- `telemetry.py`: `agy usage` 기반 Fail-Closed 이중 할당량 텔레메트리 클라이언트

## 프라이버시 및 운영 주의사항

- `addons/antigravity.md`가 비어 있으면 `DEFAULT_ANTIGRAVITY_MEMORY_ADDON` 기본 기억 궁전 운영 규칙이 자동 합본됩니다.
- AI 내부 사고 독백, 대화 원문, 프롬프트 본문 문장은 로그와 텔레메트리에 기록하지 않습니다.
- `agy` 서브프로세스 환경에는 `AGY_CLI_DISABLE_AUTO_UPDATE=true`를 주입해 백그라운드 자동 업데이트 창 깜빡임을 억제합니다.
- `pythonw.exe`로 Persona Studio를 실행하더라도 stdio MCP와 사이드카용 실행 경로는 콘솔 가능한 `python.exe`로 자동 해석합니다.
