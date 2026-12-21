# Method of Loci

외부 의존성 0, 단일 SQLite3 WAL 데이터베이스 기반의 초경량 로컬 장기 기억, 통합 페르소나 허브, 멀티 앱 Local HTTP Hub, 그리고 멀티-페르소나 원탁 회의 및 티타임 엔진입니다.
`MemPalace`의 공간 계층(Wing / Room / Hall / Drawer), 4단계 토큰 절약 로딩(L0~L3), 시간축 사실 갱신(Supersession) 아이디어를 채택하되, 무거운 벡터 DB와 로컬 임베딩 모델을 제거하고 한국어 하이브리드 검색, 페르소나별 엄격한 스코프 격리, 3계층 프로토콜 기반 다중 AI 앱 애드온(`addons/antigravity`, `addons/risuai`), 단일 로컬 HTTP Hub(`127.0.0.1:8765`), 호스트 중립 Live2D · 2.5D 퍼펫 스테이지 `Persona Stage`, 그리고 최대 4인 병렬 원탁 · 저지연 티타임 엔진 `Persona Council`을 통합했습니다.

![Method of Loci Architecture](docs/assets/architecture.jpg)

## 미리보기

### Persona Council v3.0 — 1+3 스포트라이트 멀티 라운지 · 원탁 리모컨 · 5h/주간 이중 할당량 HUD

| Persona Stage 1+3 스포트라이트 원탁 라운지 (데모) | 장애 격리 상태 배지 · 이중 할당량 · 원탁 회의록 시트 (예시 화면) |
| :---: | :---: |
| ![Persona Stage 1+3 Spotlight Council Lounge](docs/assets/council-stage-lounge.png) | ![Council Fault Isolation, Dual Quota, and Minutes Sheet](docs/assets/council-hud-minutes.png) |

![Method of Loci v3.0 Persona Council Hybrid Pipeline](docs/assets/council-architecture.jpg)

### Persona Stage & 기본 2.5D 퍼펫 · Persona Studio

| Persona Stage 1:1 라이브 사이드카 패널 | 기본 동봉 안젤라 2.5D 퍼펫 4포즈 · 11표정 팩 |
| :---: | :---: |
| ![Persona Stage Live Sidecar](docs/assets/persona-stage.png) | ![Angela 2.5D Puppet 4 Poses 11 Expressions](docs/assets/angela-puppet-sheet.png) |

![Persona Studio Main](docs/assets/studio-main.png)

| 앱별 애드온 레이어 (`addons/antigravity.md`) | 합성 프롬프트 미리보기 (`AGENTS.md`) |
| :---: | :---: |
| ![Persona Studio Addons](docs/assets/studio-addons.png) | ![Composed Preview](docs/assets/studio-preview.png) |

## Persona Council & 티타임 · 일상 수다

등록된 페르소나를 대상으로 원탁 토론(`mode="council"`, 최대 4명)은 1~3라운드 병렬로 진행하고, 저지연 순차 릴레이 일상 대화(`mode="casual"`, 티타임 · 일상 수다, 최대 5명)를 나누는 멀티-페르소나 오케스트레이션 엔진입니다.

- 기본 4인 2.5D 퍼펫 풀팩 동봉: 처음 실행 시 `personas.example/`에서 안젤라(29파츠 · 11표정 × 4포즈 + 아바타 GIF), 카틀레아(37파츠 · 15표정 × 6포즈), 헬레나(34파츠 · 13표정 × 6포즈), 소피아(37파츠 · 15표정 × 8포즈) 4인 풀팩과 중립 `assistant` 템플릿이 자동 초기화됩니다. Stage에서 리모컨 스위치를 켜면 추가 설정 없이 4인 원탁이나 최대 5인 티타임을 바로 실행할 수 있습니다.
- 티타임 · 일상 수다 모드(`mode="casual"`): 원탁 정원(`MAX_COUNCIL_PARTICIPANTS=4`)과 분리해 최대 5명(`MAX_CASUAL_PARTICIPANTS=5`)까지 참여하며, 턴당 발화 상한(`casual_max_speakers`, 기본 3 · 최대 4명)과 사고 수준(`auto`, `low`, `medium`, `high`)으로 지연과 소모량을 제어합니다. 굳이 끼어들 말이 없는 멤버는 `speak: false`로 표정만 반응하고 넘어가며, 연속 2턴 침묵 우선 발화 기아 방지 가드와 교차 턴 세션 재사용(`data/casual_sessions.json`, `session_ids` 및 레거시 `agy_conv_ids` 이중 지원)으로 지연과 토큰 소모를 최소화합니다. 옵트인 `inject_memory`(`v4.7.0` 기본 `false`) 활성 시 병렬 워커 기동 전 단일 read-only SQLite로 멤버별 800자 캡 `wakeup`을 경계 태그 래핑해 1회 주입합니다.
- 페르소나별 정밀 모델 · 사고 수준 개별 지정: 각 페르소나의 `meta.json` 또는 Persona Studio에서 담당 분야(`specialty`), 원탁 모델(`council_model`), 사고 수준(`council_effort`: `auto`, `none`, `low`, `medium`, `high`, `xhigh`, `max`)을 개별 매핑합니다. 모델 ID에 사고 수준 접미사가 포함된 경우 자동 분리·정규화해 충돌을 방지합니다.
- 프로토콜 기반 하이브리드 실행 라우팅(`TurnRunner`): 모든 참여자가 티어(`inherit`, `pro`, `flash`, `flash_lite`)와 `effort="auto"`만 사용하면 네이티브 `run_workflow`로 동작합니다. 정밀 모델 ID나 명시적 사고 수준 또는 `--runner` 지정이 있으면 `loci/contracts.py`의 `TurnRunner` 프로토콜 구현체(기본 제공 `addons/antigravity/runner.py`의 `AgyTurnRunner`, 추후 타 앱 러너 확장 가능)로 자동 라우팅합니다. 모델 카탈로그 캐시는 백엔드별 네임스페이스(`data/model_catalog_cache/<runner_id>.json`)로 격리되며 기존 `.agy_models_cache.json` 폴백을 지원합니다.
- 4단계 장애 격리 및 정족수 완주: 최대 4명 참여 상한을 강제하며, 벤더별 타임아웃(고속 모델 60초, 추론 모델 120초), 4종 깨진 JSON 출력 자동 복구, 1회 지수 백오프 재시도를 적용합니다. 재시도 후에도 실패한 참여자는 해당 라운드만 명시적 불참 처리해 전체 회의가 중단되지 않고 남은 정족수로 완주하며, 의장이 불참한 경우 생존 멤버가 의장을 자동 승계합니다.
- 민감 정보 마스킹 JSONL 리플레이 로그: 모든 라운드 스트림 이벤트는 직렬화 전 필드 단위로 API 키·토큰·Bearer 자격 증명을 자동 마스킹해 `data/council_replays/`에 기록하며, 최근 20세션 / 7일 기준으로 순환 정리합니다.
- 할당량 및 비용 통제: Stage 리모컨의 `원탁 회의 / 티타임 · 일상 수다` 모드 전환, `1R / 2R / 3R` 라운드 선택, 페르소나별 `council_effort` 조절로 가벼운 잡담부터 심층 크로스벤더 리뷰까지 소모량을 직접 통제할 수 있습니다.

## v4 범용 멀티 앱 아키텍처 · Local HTTP Hub · PocketRisu 연동

v4.0~v4.2에서 코어 커널과 외부 앱 결합 경계를 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) 헌법 기준으로 분리하고, 모든 외부 AI 앱이 단일 로컬 HTTP Hub를 통해 양방향 기억과 실시간 페르소나를 공유할 수 있게 개편했습니다.

- 3계층 단방향 경계와 프로토콜 조합: Layer 1 코어(`loci/*`)와 Layer 2 기능 모듈(`sidecars/loci_stage/`, `adapters/`, `workflows/`)은 `addons/*`를 정적 import하지 않으며, `TurnRunner`와 `StageHostProvider` 프로토콜로만 결합합니다. 이 경계는 AST 기반 자동 계약 테스트(`tests/test_architecture_contracts.py`)로 상시 검증됩니다.
- 영구 자동 호스팅 Local HTTP Hub v1(`127.0.0.1:8765`): Persona Studio 트레이 앱과 Persona Stage 사이드카 양쪽이 Windows 배타 소켓(`SO_EXCLUSIVEADDRUSE`) 기반 `LocalHubServerManager`로 `127.0.0.1:8765`를 무충돌 점유하며, 소유 프로세스 종료 시 4초 주기로 자동 인수인계합니다. `Host` 루프백 고정 검증, 영구 Bearer 토큰 인증, `Origin` 빈 값·`"null"` 분리 방어, 와일드카드 불가 opt-in `allowed_origins` 프리셋(Studio `Local Hub` 모달), Chromium·Edge PNA 프리플라이트 CORS 조건부 허용, `threading.RLock` 기반 동시성 보호 및 라우트 예외 격리를 제공합니다.
- Sync Ledger 멱등 커밋 및 OOC 격리함(`loci/sync_ledger.py`): 채팅 수정·리롤·스와이프·복제·분기·그룹챗 환경에서도 `pre_display_raw_hash`와 `lineage_hash`, `PalaceStorage._write_lock` 원자 락으로 중복 저장과 오염을 차단합니다. 구획 태그가 깨지거나 불일치하는 턴은 `ooc_quarantine` 격리함에 안전 보관하며, Persona Studio 본체의 `Hub · 격리함` 모달(큐 폴링 프레젠터, Hub 오프라인 DB 직접 관리, `allowed_origins` 프리셋 토글, 토큰 복사 후 45초 클립보드 자동 정리)과 Persona Stage `Hub` 다이얼로그에서 검토·승인·폐기할 수 있습니다.
- 두 번째 공식 애드온 PocketRisu / RisuAI v2.6.1(`addons/risuai/`): 페르소나별 정적 `.charx` 카드 분리를 폐지하고 `method_of_loci_hub.js` 플러그인과 `method_of_loci.module.charx` · `method_of_loci.risum` 범용 모듈만으로 연동합니다. 마스터 스위치 `loci_enabled`(OFF/미설정 시 완전 차단), `static_prefix`/`dynamic_tail` 2분할 캐시 최적화 주입, stdlib `loci-charclass-v1` 토큰 예산(`max_prompt_tokens` 우선 + 32000자 DoS 천장), `max_recall_tokens=700` 점수순 통항목 예산·역방향 중복 제거·`include_map=False`, 외부 `cache_control` 블록 보존 및 선두 직전 슬롯 자동 편입, 원문 비노출 동기 와이어 해시 진단(`stage='after_loci_inject'`, 4상태·`firstDiffIndex`·5분 내 모드 전환 카운터·구버전 `before_char` 경고·opt-in `debug_wire_diag`), `nativeFetch`→루프백 `fetch` 2단 폴백 및 실패 사유 코드 1줄 진단, 응답 완료 시 `output` 리스너·`afterRequest` 기반 최신 턴 자동 저장, 채팅별 직렬 실행 큐, 오프라인 재접속 최대 3턴 룩백 복구를 지원합니다. 포크 지원 등급표와 설치·보안 고지는 [addons/risuai/README.md](addons/risuai/README.md)를 참고하십시오.
- MCP 출처 동적 판별 및 호스트 중립 Stage: 표준 stdio MCP 서버(`adapters/mcp_server.py`)는 `--source-app` > `LOCI_SOURCE_APP` > 정규화 및 제네릭 SDK 필터링된 `initialize` `clientInfo.name` > `unknown` 4단 우선순위로 기억 출처를 세션 단위에 바인딩합니다. Persona Stage는 `runtime.host_capabilities`에 따라 텔레메트리·할당량·새 채팅 UI를 동적 렌더링하며, 환경변수는 명시적 CLI 인자 > 호스트 런타임 주입 변수 > 중립 `LOCI_STAGE_*` > 기본값 순서로 충돌 없이 해석합니다.
- v4.x 이중 호환 및 v5.0.0 일괄 정리 정책: `host_slot`·`antigravity_slot`, `session_ids`·`agy_conv_ids` 등 신·구 키는 `v4.x` 전 기간 이중 지원하고, 폐지 파사드(`addons/risuai/card_exporter.py`, `sidecars/loci_stage/telemetry.py`)는 `DeprecationWarning` 스텁으로 유지한 뒤 `v5.0.0`에서 일괄 제거합니다.

## 훅 정책 및 프라이버시 경계 (v4.3 변경 안내)

v2.0까지는 플러그인에 `hooks.json`을 생성하지 않는 완전 0-훅 구조였으며, v3.0에서 무재기동 핫스왑과 원탁 리모컨을 위한 `PreInvocation` 훅을 도입했고, v4.3에서 타 페르소나 프롬프트 원문 열람을 차단하는 `PreToolUse` 프라이버시 격리 훅과 `slot_mode="pointer"` 기본 모드를 추가했습니다. 사이드카(`sidecars/loci_stage/`) 자체는 여전히 0-훅 · 읽기 전용 구조를 유지합니다.

| 항목 | v4.3 동작 원칙 |
| :--- | :--- |
| 훅 범위 | Antigravity 플러그인 `PreInvocation` (`loci-persona-switch-guard`) 및 `PreToolUse` (`loci-privacy-guard`) 2종 등록 |
| `PreInvocation` 작업 | 기본 `slot_mode="pointer"` 환경에서 일반 1:1 대화 첫 턴 · 핫스왑 · 해시 변경 시 활성 페르소나 본문을 동적 주입하며, `[LOCI_PERSONA_OVERRIDE]` 위임 · 원탁 세션에서는 침묵해 타인 본문 0바이트 노출 유지. Stage `COUNCIL REMOTE` ON 시 `[LOCI_COUNCIL_MODE: ON]` 지시 주입 |
| `PreToolUse` 작업 | 타 페르소나의 `prompt.md`, `addons/*.md`, `versions/` 아카이브, 타 대화 `transcript.jsonl`, `.locienc` 암호화 백업에 대한 1등급 파일 · 검색 · MCP 도구 접근을 결정론적으로 차단하고, 2등급 쉘 우회 시도는 원문 비노출 메타데이터 감사 로그(`data/privacy_audit.jsonl`)에 기록. `meta.json`, `config.json`, 아바타 · `puppet/` 에셋, 자기 자신의 경로 및 오너 세션(`LOCI_OWNER_SESSION=1`)은 오탐 없이 허용 |
| 프라이버시 원칙 | AI 내부 사고 독백(`thinking`), 대화 원문, 프롬프트 본문 문장은 감사 로그나 경고 로그에 일절 기록하지 않음 |
| Fail-Open · Fail-Closed | `PreInvocation`은 I/O 오류 시 즉시 `{}`로 fail-open 동작해 에이전트 루프를 차단하지 않으며, `PreToolUse`는 위변조된 HMAC 서명 신원만 fail-closed 차단 |
| 비활성화 및 호환 방법 | 원탁 자동 발동만 끄기: Stage `COUNCIL REMOTE` 스위치 `OFF` / 훅을 수동 비활성화해 사용하는 환경은 Antigravity 애드온 설정의 `slot_mode`를 `inline`으로 유지해야 `AGENTS.md` 정적 본문 주입이 계속 적용됨 |

## Persona Stage 주요 기능

`StageHostProvider` 프로토콜 기반으로 동작하는 호스트 중립 Live2D · 2.5D 퍼펫 · 원탁 라운지 · 로컬 HTTP Hub · 원격 모바일 PWA 웹 스테이지입니다. Antigravity 애드온(`addons/antigravity`) 동기화 시 `Persona-Studio/sidecars/loci-stage/`로 자동 동봉되며, 독립 실행(`LOCI_STAGE_HOST=neutral` 또는 `--host-provider neutral`)과 원격 게이트웨이(`loci/remote.py`)로도 구동할 수 있습니다.

- 능력 기반 호스트 UI 적응: 서버가 전달하는 `runtime.host_capabilities`에 따라 텔레메트리·할당량·새 채팅 UI를 동적 표시하거나 숨깁니다. 호스트 환경변수 충돌 방지를 위해 명시적 CLI 인자(`--port`, `--ui-token`) > 호스트 런타임 주입 변수 > 중립 `LOCI_STAGE_*` > 기본값 순으로 해석하며, `/api/health`에서 적용 출처를 진단할 수 있습니다.
- 1+3·1+4 스포트라이트 멀티 라운지 및 원탁·티타임 리모컨: Stage 패널 상단에서 `원탁 회의`(최대 4명)와 `티타임 · 일상 수다`(최대 5명) 모드 전환, 참여 칩 선택, `1R / 2R / 3R` 라운드 전환을 즉시 제어합니다. 회의가 진행되면 도착 순서 큐(4.5초 홀드)로 현재 발언자를 메인 2.5D 퍼펫 스포트라이트에 띄우고, 하단 미니 도크(600px 이상 4열 1줄, 600px 미만 컨테이너 2x2 컴팩트 56px)에 실시간 상태 배지(`생각 중`, `재시도 중`, `시간 초과`, `형식 오류`, `불참`)를 표시합니다. `<dialog>` 바텀 시트로 전체 발언록과 의장 합의안을 열람할 수 있으며, 패널 폭과 무관하게 상시 노출되는 `2x2` / `5인` 격자 버튼으로 2x2 또는 2+3 대칭 5인 뷰를 즉시 전환할 수 있습니다. 상단 새로고침 버튼은 일반 클릭 시 상태·할당량 강제 재조회와 토스트 피드백, `Shift` 클릭 시 화면 전체 리로드를 수행합니다.
- 공식 `agy usage` 5시간 · 주간 이중 할당량 HUD: `addons/antigravity/telemetry.py`의 호스트 프로바이더가 IDE `GetUserStatus`와 공식 `agy usage` CLI의 비동기 백그라운드 SWR을 병합해 `Gemini`와 `Claude / GPT`의 `5h` + `WEEKLY` 이중 게이지와 리셋 카운트다운을 표시합니다. 모든 비대화형 `agy` 서브프로세스와 사이드카에 `AGY_CLI_DISABLE_AUTO_UPDATE=true`를 주입해 Windows에서 15분마다 백그라운드 업데이터 콘솔 창이 순간 깜빡이는 문제를 차단하며, 공식 신호 미연결 시 추측 수치를 숨기는 Fail-Closed 원칙을 유지합니다.
- 4단계 시각 자산 자동 선택: `Live2D (.model3.json)` -> `2.5D 퍼펫 (puppet/puppet.json)` -> `감정 스테이지 (stage/<state>.*)` -> `포트레이트 아바타 (avatar.*)` 순으로 자동 렌더링합니다. 원탁·티타임 진행 중에는 5슬롯·128MB 상한 LRU 이미지 비트맵 풀(`ImageBitmap.close()` 명시 해제)과 Live2D 수동 핀 격리 및 `webglcontextlost` 보호로 메모리와 WebGL 컨텍스트를 안정적으로 유지합니다.
- 2.5D 스프링 물리 퍼펫 엔진 및 터치 인터랙션: 커서 시선 추적, 자연 깜빡임, 호흡·2.5D 깊이 시차, 트윈테일·머리카락 스프링 진자 물리, `Ctrl/Meta` 휠 확대 및 드래그 카메라 이동을 지원합니다. 머리 쓰다듬기, 머리카락 당기기, 볼 찌르기, 몸통 터치에 따라 표정·포즈·캔버스 이펙트(`gloom`, `sweat`, `anger`, `sparkle`)가 즉각 반응합니다.
- 코어 주도 실시간 대화 감정 · 포즈 연동: `loci/mood.py`, 7번째 MCP 도구 `loci_mood`, HTTP Hub `/api/v1/mood`, CLI `mood`로 11종 정규 감정과 캐릭터별 커스텀 표정·포즈를 실시간 스트리밍하며 TTL 만료 시 기본 상태로 복귀합니다. `ETag` `304 Not Modified` 폴링으로 유휴 CPU 소모를 억제합니다.
- 오프라인 WebGL2 Live2D Cubism 3·4·5 지원: 공식 Live2D Cubism Core(`live2dcubismcore.min.js`)를 `sidecars/loci_stage/vendor/`에 배치하면 외부 CDN 없이 로컬에서 바로 구동됩니다.

## 아키텍처

상세 계층 토폴로지, 프로토콜 계약, 하위 호환 정책은 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)에서 확인할 수 있습니다.

```text
MethodOfLoci\
├── loci\               # Layer 1 무의존성 코어 커널 (WAL DB, 검색, 프로토콜 계약, 원탁·티타임, Sync Ledger)
├── adapters\           # Layer 2 인터페이스 어댑터 (CLI, stdio MCP 서버, Persona Studio, Win32 트레이)
├── sidecars\           # Layer 2 호스트 중립 Persona Stage 웹 스테이지 & Local HTTP Hub 서버
├── workflows\          # Layer 2 run_workflow / TurnRunner 하이브리드 원탁·티타임 워크플로
├── addons\             # Layer 3 외부 앱 애드온 (공식 antigravity·risuai, 개인 커스텀 애드온은 git 제외)
├── personas\           # 개인 페르소나 SSOT 및 비주얼 자산 (git 제외)
├── personas.example\   # 공개 배포용 기본 4인 2.5D 퍼펫 풀팩 및 중립 assistant 템플릿
├── data\               # 로컬 SQLite DB, 허브·원격 설정, 실시간 감정·원탁 상태, 리플레이 로그 (git 제외)
├── docs\               # v4 아키텍처 헌법(ARCHITECTURE.md), 2.5D 퍼펫 가이드, 미리보기 에셋
├── assets\             # 앱 아이콘 및 기본 비주얼 원본
└── tests\              # 아키텍처 AST 경계, Hub·Sync Ledger, RisuAI, 원탁, 사이드카, Studio 회귀 테스트
```

## 핵심 특징

- 외부 패키지 0 코어 런타임: Python 3.11~3.15+ 표준 라이브러리(`sqlite3`, `zlib`, `json`, `argparse`, `tkinter`)만으로 코어, MCP 서버, Persona Studio, Persona Stage 사이드카, Persona Council 엔진이 동작합니다. 2.5D 퍼펫 이미지 파츠 추출·다크 QA 시트 생성 시에만 선택적으로 `Pillow`와 `numpy`를 사용합니다.
- 초저용량 저장 구조: `content='', contentless_delete=1` FTS5 역색인 + `zlib` 본문 압축으로 만 건 이상의 기억도 수 MB 이내를 유지합니다.
- 저토큰 4계층 로딩과 경량 MCP: `loci_wakeup` 한 번에 L0 정체성 + L1 핵심 제목 + 최근 라운지 + 방 지도와 과밀 시 1줄 건강 계기판을 약 200~450 토큰으로 로드하며, MCP 도구도 8개(`loci_wakeup`, `loci_recall`, `loci_get`, `loci_remember`, `loci_supersede`, `loci_reprioritize`, `loci_identity`, `loci_mood`)로 극소화했습니다.
- 페르소나 완전 격리 + 공용 라운지: `shared`와 `persona:<id>`를 DB 쿼리 및 단건 조회 레벨에서 엄격히 격리하며, `wing="lounge"`로 크로스 페르소나 공용 채팅방을 지원합니다.
- 앱 중립 코어 + `addons/` 플러그인 구조: 코어(`loci/`)와 UI(`adapters/persona_studio.py`)에는 특정 외부 앱 로직이 하드코딩되어 있지 않습니다. `addons/<id>/addon.py`를 추가하거나 제거하는 것만으로 Persona Studio의 설정 모달, 동기화 토글, 앱별 프롬프트 탭, 가져오기/핫스왑 UI와 CLI 명령어가 자동 반영됩니다.
- 무재기동 단일 슬롯 핫스왑과 양방향 동기화: 공식 `addons/antigravity` 애드온은 하나의 활성 플러그인 슬롯에 `rules/AGENTS.md`, `assets/logo.png`, `hooks.json`, `skills/persona-council/SKILL.md`, `sidecars/loci-stage/`를 원자적으로 유지하며, MCP 서버는 `mtime` 감지로 기본 페르소나를 즉시 전환합니다. Persona Stage나 CLI에서 페르소나를 바꿔도 Persona Studio가 외부 변경을 감지해 미저장 편집을 보호하며 자동 동기화합니다.
- Persona Studio 원탁 모델 카탈로그 · 버전/암호화 백업 · 독립 Hub/격리함 · GitHub 업데이트 알림 · 기억 진단 · 저메모리 트레이: 페르소나 편집 화면에서 `TurnRunner` 동적 모델 카탈로그 비동기 조회와 사고 수준 매핑을 지원하고, `02 코어 프롬프트` 상단의 실시간 1a 린트 배지(구 양식 · 자유 양식 중립 안내 포함)와 저장 시 자동 중복 제거 스냅샷을 제공합니다. `04 비주얼 · 스테이지` 탭에서 Live2D · 2.5D 퍼펫 · 실시간 감정 상태를 관리하고, 제로-팔레스 구조의 `05 버전 · 백업` 탭(`adapters/studio_prompt_versions.py`)에서 불변 번들 스냅샷 열람, 라이브 · 부모 Diff 비교, SHA-256 무결성 검증, 결재 · PIN 관리, 무손실 롤백(`pre_rollback` 자동 보존), 미결재 초안 정리, AES-256-GCM `.locienc` 암호화 오프사이트 백업을 수행합니다. 상단 버전 칩(`adapters/studio_updater.py`)에서 GitHub 릴리스 · 태그 기준 최신 버전을 6시간 캐시 · `ETag 304`로 비동기 확인해 업데이트 배지, 트레이 1회 풍선 알림, 릴리스 노트 모달, 버전 건너뛰기 및 `--no-update-check` 옵션을 제공합니다. 하단 `Hub · 격리함` 모달에서 8765 로컬 허브 상태 · 원클릭 토큰 복사 · OOC 격리함 승인/폐기를 독립 제어하며, `기억 진단` 모달(Memory Doctor)과 Windows 자동실행(`winreg`) · 순수 Win32 저메모리 트레이(`--tray`, 8765 허브 자동 호스팅)를 제공합니다.

## 사전 요구사항

외부 `pip` 패키지 설치 없이 표준 라이브러리만으로 코어·Studio·MCP·사이드카·원탁 엔진이 동작합니다.

| 항목 | 요구 버전 / 조건 | 비고 |
| :--- | :--- | :--- |
| Python | `3.11` 이상 (권장 `3.12+`) | `3.12+` 환경에서는 SQLite 3.43+의 `contentless_delete=1` 최적화 자동 활성화 |
| SQLite3 FTS5 | Python 내장 `sqlite3` FTS5 확장 | Windows · macOS 공식 Python 설치본에 기본 포함 |
| Tkinter | `Persona Studio` GUI 실행 시 필요 | Windows 기본 포함 / Ubuntu·Debian은 `sudo apt install python3-tk` |
| Pillow · NumPy (선택) | 2.5D 퍼펫 신규 빌드 · QA 시트 생성 시 필요 | 기본 동봉된 4인 2.5D 퍼펫 실행과 `validate_puppet_bundle` 검증에는 불필요 |
| `cryptography` (선택) | AES-256-GCM `.locienc` 암호화 오프사이트 백업 · 복원 시 필요 | 지연 import 구조라 미설치 시에도 코어 · Studio · 버전 스냅샷 · 롤백 등 나머지 기능 전체 정상 동작 (`pip install cryptography`) |
| `agy` CLI (선택) | 페르소나별 정밀 모델/사고 수준 지정 및 5h/주간 이중 할당량 HUD 연동 시 필요 | 미설치 시에도 네이티브 `run_workflow` 티어 원탁과 기본 할당량 HUD로 정상 동작 |
| OS | Windows 10/11, macOS, Linux | Windows는 `persona_studio.pyw` 더블클릭, 자동실행, 순수 Win32 트레이 지원 |
| 호스트 AI 앱 (선택) | Google Antigravity 또는 표준 stdio MCP 클라이언트 | Antigravity 사용 시 `addons/antigravity`로 플러그인·MCP·원탁 스킬·Persona Stage 원클릭 자동 연동 |

환경 확인 한 줄 테스트:

```powershell
py -3 -c "import sqlite3, tkinter; print(sqlite3.sqlite_version)"
```

## 빠른 시작

저장소를 복제한 뒤 탐색기에서 `persona_studio.pyw`를 더블클릭하거나 터미널에서 실행합니다.

```powershell
# Windows 기본 실행 / 무창 트레이 실행
py -3 adapters/persona_studio.py
py -3 adapters/persona_studio.py --tray

# macOS / Linux
python3 adapters/persona_studio.py
```

- 자동 초기 부트스트랩: 처음 실행 시 `personas/`가 없으면 `personas.example/`의 기본 4인 2.5D 퍼펫 풀팩(`angela`, `cattleya`, `helena`, `sophia`)과 중립 `assistant` 템플릿, 그리고 기본 원탁 로스터(꺼짐 상태 기본)를 자동으로 복사해 준비합니다.
- 페르소나별 원탁 모델 및 비주얼 설정: 좌측 목록에서 페르소나별 담당 분야, 원탁 모델, 사고 수준을 조정하고 `04 비주얼 · 스테이지` 탭에서 Live2D `.model3.json` 연결, 2.5D 퍼펫 빌드/검증, 실시간 감정 상태 확인과 초기화를 한곳에서 관리할 수 있습니다.
- Antigravity 원클릭 연동: 상단 `전체 앱 동기화` 또는 좌측 `이 페르소나로 즉시 핫스왑`을 누르면 `~/.gemini/config/plugins/Persona-Studio/` 경로가 자동 감지되어 `plugin.json`, `assets/logo.png`, `rules/AGENTS.md`, `hooks.json`, `skills/persona-council/SKILL.md`, `mcp_config.json`, 그리고 `sidecars/loci-stage/sidecar.json`이 한 번에 생성됩니다.
- 원탁 회의 시작: Antigravity 우측 Persona Stage 패널에서 `COUNCIL REMOTE` 스위치를 `ON`으로 켜고 참여 멤버(최대 4명)와 라운드 수(`1R~3R`)를 고른 뒤 채팅창에 안건을 입력하면 4인 병렬 원탁 토론이 자동으로 시작됩니다. 1:1 대화로 돌아갈 때는 스위치를 `OFF`로 끄면 됩니다.
- 글로벌 MCP 충돌 방지: 사용자의 글로벌 `~/.gemini/config/mcp_config.json`에 이미 `method-of-loci` 서버가 수동 등록되어 있으면 중복 생성을 자동으로 건너뜁니다.

## CLI 사용 예시

```powershell
# 설치된 애드온 및 페르소나 목록 확인
py -3 adapters/cli.py persona addons
py -3 adapters/cli.py persona list

# 페르소나 즉시 핫스왑 / 전체 동기화 / 원탁 모델·사고 수준 저장
py -3 adapters/cli.py persona switch angela
py -3 adapters/cli.py persona sync
py -3 adapters/cli.py persona save cattleya --specialty "QA·테스트·UX" --council-model pro --council-effort auto

# Persona Council 모델 카탈로그 조회 및 터미널 원탁 · 티타임 실행
py -3 adapters/cli.py council --models-list
py -3 adapters/cli.py council "아키텍처 리팩토링 우선순위" --personas angela,cattleya,helena,sophia --rounds 2
py -3 adapters/cli.py council "오늘 점심 뭐 먹을까?" --mode casual --max-speakers 3

# 원격 게이트웨이 설정 (LAN/VPN 또는 Cloudflare Tunnel)
py -3 adapters/cli.py remote --enable --host 127.0.0.1 --port 8766
py -3 adapters/cli.py remote --show-token

# 비주얼 자산 관리 · 2.5D 퍼펫 빌드 · 번들 검증 · 다크 QA 시트 생성
py -3 adapters/cli.py persona visual angela
py -3 adapters/cli.py persona visual angela --validate-puppet
py -3 adapters/cli.py persona visual angela --qa-sheet qa_dark.png
py -3 adapters/cli.py persona visual angela --live2d "C:\Models\Angela\angela.model3.json"

# 실시간 대화 감정 · 포즈 제어 (Persona Stage 즉시 반영)
py -3 adapters/cli.py mood teasing --pose hands_on_hips --ttl 120
py -3 adapters/cli.py mood serious --pose thinking --ttl 120
py -3 adapters/cli.py mood --clear

# L0+L1 초경량 부팅 기억 조회 · 저장 · 하이브리드 검색
py -3 adapters/cli.py wakeup
py -3 adapters/cli.py remember -t "기억 궁전 첫 가동" -b "외장 해마 구축 완료." --wing private --room episodes --hall episode -i 4
py -3 adapters/cli.py recall "아키텍처"

# DB 용량 확인, 기억 건강 진단 및 정리
py -3 adapters/cli.py stats
py -3 adapters/cli.py doctor
py -3 adapters/cli.py compact
```

![Method of Loci CLI Demo](docs/assets/cli-demo.svg)

## 수동 MCP 등록

기본적으로는 Antigravity 동기화 시 `Persona-Studio/mcp_config.json`이 `LOCI_SOURCE_APP=antigravity` 환경변수와 함께 자동 동봉됩니다. Claude Desktop, Cursor, Codex 등 다른 MCP 클라이언트에 직접 등록하거나 글로벌 설정에 수동 등록하려면 아래 형식을 사용하십시오. `--source-app`이나 `LOCI_SOURCE_APP`을 생략해도 MCP `initialize`의 `clientInfo.name`으로 출처를 자동 정규화합니다.

```json
{
  "mcpServers": {
    "method-of-loci": {
      "command": "py",
      "args": ["-3", "<설치경로>\\adapters\\mcp_server.py"],
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

## 공식 문서 및 확장 가이드

- v4 범용 아키텍처 헌법, 프로토콜 계약 및 v5.0.0 호환 정책은 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)를 참고하십시오.
- 페르소나 프롬프트 1a 공통 템플릿, 불변 번들 버전 관리, 이원화 롤백, 상시 2단 프라이버시 격리 규격은 [docs/PERSONA_PROMPT_SPEC.md](docs/PERSONA_PROMPT_SPEC.md)를 참고하십시오. 사람 소유자 전용 무-기억 CLI 검수 · 롤백 · 백업 도구는 `adapters/owner_prompt_cli.py`로 실행할 수 있습니다.
- 외부 앱 연동과 커스텀 `TurnRunner` · `StageHostProvider` 구현 방법은 [addons/README.md](addons/README.md)를 참고하십시오. `addons/<my_app>/addon.py`를 추가하면 즉시 인식되며, `.gitignore`에 의해 개인 애드온은 공개 저장소에 섞이지 않습니다.
- PocketRisu / RisuAI Windows 네이티브 설정, 보안 고지 및 Docker 가이드는 [addons/risuai/README.md](addons/risuai/README.md)를 참고하십시오.
- 유저와 AI 에이전트 공용 2.5D 퍼펫 제작 설명서는 [docs/PUPPET_25D_GUIDE.md](docs/PUPPET_25D_GUIDE.md)를 참고하십시오. 스탠딩 원화 한 장에서 좌표 캘리브레이션, 레이어 분리, 다중 표정·포즈 생성 및 정합, 다크 배경 매팅 검수, `puppet.json` 자동 검증, 타 AI 모델 원샷 제작 프롬프트까지 전 과정을 다룹니다.

## 테스트 실행

```powershell
py -3 -m unittest discover -s tests -v
```

`PreInvocation` 훅 fail-open 동작 단독 확인:

```powershell
echo {} | py -3 addons/antigravity/persona_switch_hook.py --personas-dir personas.example --hook
```

## 최근 업데이트 내역

- v4.7.6 전역 검색(`loci/search.py`) BM25 순위 역전 수정: SQLite FTS5의 음수 `bm25()` 점수를 `1 / (1 + |r|)`로 계산해 관련도가 높을수록 낮은 텍스트 점수를 받던 역전 버그를 수정했습니다. 모듈 상수 `_BM25_SAT_K=3.0`과 유한·음수 입력 가드를 갖춘 `_bm25_strength()`(`mag / (3.0 + mag)`, `[0.0, 1.0)`)로 점수 변환 식만 교체해 `fts5_and`·`fts5_or` 대역 분리와 관련도 단조성을 복원했으며, 기존 `like_meta`·중요도·활성도·고정 가중치, Pass 1 SQL 정렬·조기 중단, DB 스키마·재색인은 동결했습니다(RisuAI 플러그인 번들 `v2.6.1` 변경 없음). 알려진 잔존 제약으로 FTS5 저IDF 클램핑 구간(`abs(bm25) < 0.529`)에서는 동결된 `like_meta` 최대값(`4.3`)이 `fts5_and` 점수를 덮어쓸 수 있습니다.
- v4.7.5 RisuAI 플러그인 v2.6.1 오프라인 캐시 페르소나별 격리 및 타임아웃 경량 모드 폴백: 실전 `pure_ooc` 타임아웃 테스트에서 포착된 단일 전역 오프라인 캐시 키의 타 페르소나 L0 혼선 및 `l0_summary` 공백 시 미저장 버그와, `1500ms` 타임아웃 시 모드 지시 공백으로 RP 카드로 이탈하던 버그를 수정했습니다. `addons/risuai/plugin_builder.py`에서 전역 `loci_last_persona_cache_v2`를 폐기해 `loci_persona_cache_v3:<id>`로 격리하고 `persona_id`·`display_name`을 상시 저장하며, `buildOfflineFallback()`으로 `pure_ooc`·`rp_guest`·`hybrid_ooc`별 경량 모드 강제 문구를 `dynamicTailText`에 주입하고 `diag.lastContext`에 `fallback` 상태를 표기했습니다(`1500ms` fail-open 제한 유지, 신규 권한·외부 전송 없음). `tests/test_todo29_wire_diag_and_diet.py`에 구 `v2`·타 페르소나 `v3` 비노출, 콜드 타임아웃 `pure_ooc` 유지, 빈 `l0_summary` 재사용, `hybrid_ooc` 폴백, 원본 `messages[]` 비변조 회귀 테스트를 보강했습니다.
- v4.7.4 RisuAI 플러그인 v2.6.0 와이어 캐시 진단(`1a`) · `dynamic_tail` 본문 보존 다이어트 · 중복 `wakeup()` 제거: ToDo `[29]` 통합 원탁 2단계 합의에 따라 `1a` 무위험 관측과 동적 테일 예산을 먼저 반영했습니다(`static_order` 재배치와 `before_char` 철거는 실측 후 `1b`, `loci/search.py` BM25는 2차 원탁 분리). `sidecars/loci_stage/hub_router.py` 기본값을 `DEFAULT_RECALL_LIMIT=4`, `DEFAULT_MAX_RECALL_SNIPPET_TOKENS=140`, `DEFAULT_MAX_RECALL_TOKENS=700`(점수 내림차순 통항목 제외·이중 절단 금지)으로 조정하고, `split`+`tokens` 경로의 중복 `palace.wakeup()` 호출 제거(`HEALTH[crowded]` 비노출 유지, 레거시 `legacy_tail`·문자 예산 하위 호환 보존), RisuAI 전용 `include_map=False`, 그리고 `recall` 본문을 유지한 채 `wakeup_dynamic`의 중복 `#ID` 제목 행과 빈 `L1[...]:` 헤더만 생략하는 `_strip_duplicate_wakeup_titles()` 역방향 중복 제거를 적용했습니다. `addons/risuai/plugin_builder.py` v2.6.0에는 동기 스트리밍 이중 FNV-1a 기반 원문 비노출 `wire_prefix_hash` 진단(`stage='after_loci_inject'`, 4상태 판정·`firstDiffIndex`·5분 내 모드 전환 카운터·구버전 `before_char` 감지 경고·로컬 인메모리 상시 기록 및 opt-in `debug_wire_diag` 콘솔 출력, 신규 권한·네트워크 전송 없음)을 추가했습니다. 읽기 전용 스냅샷 기준 `dynamic_tokens`가 `social` `2142→1298 tok`(-39.4%), `tech` `1888→1280 tok`(-32.2%)로 절감되며 `static_hash`는 불변이고, 익명 중립 회귀·Node.js 7대 시나리오 테스트(`tests/test_todo29_wire_diag_and_diet.py`)를 포함한 전체 151개 테스트가 통과했습니다.
- v4.7.3 RisuAI 1+조건부1 하이브리드 회상 버킷 · `wakeup_split()` `lounge_rooms` 이식 · 범용 동적 페르소나 로스터 · 에코 가드: 전역 `loci/search.py` BM25 가중치를 동결해 개발 검색 정확도를 보존한 채 `sidecars/loci_stage/hub_router.py`에 RisuAI 전용 1+조건부1 하이브리드 쿼터 버킷(`max(20, limit * 4)` 오버페치 + 일상 버킷 미달 시 `lounge/main` 보조 조회 1회, `ooc_log` 방당 1건 하드 캡, `dev_project` 일반 질의 1건 소프트 캡 · 기술/버전 질의 해제 · 빈 버킷 폴백)을 도입했습니다. `loci/palace.py`의 `wakeup()` `lounge_rooms` 정규화 로직을 `_normalize_lounge_rooms()` 공통 헬퍼로 추출해 `wakeup_split()`에도 이식하고(`None` 기본 하위 호환, RisuAI 호출부 `("main",)` 지정), `loci/registry.py`에 특정 이름·인원·관계어 하드코딩 없는 범용 동적 로스터 `format_registered_roster()`(`meta.json` `roster_visible` 기본 `true` opt-out, 노출 2명 이상 공용 바이트 결정성 · 1인 0바이트 생략, `id` 오름차순, NFC·`Cc`/`Cf`/양방향 제어 문자·구분자 살균, 24자 캡, 공백/`Assistant`/중복 `id` 병기, `12명`·`240자` 이중 캡)를 추가했습니다. `static_prefix`에 로스터와 모드 불변 연속성 2문장을 고정하고 `dynamic_tail` 최말단 `mode_reminder`에 4개 모드(`pure_ooc`·`rp_guest`·`hybrid_ooc`·`companion_card`)별 1줄 환기를 배치했으며, `loci/sync_ledger.py` `strip_injected_memory_echo()`로 회상/메타 블록의 OOC 재저장 에코 루프를 차단했습니다. 익명 범용 픽스처 6종 및 헌법 #53 AST 중립성 검사를 담은 `tests/test_todo28_generic_roster_and_recall.py`를 추가했습니다(신규 6종 `OK`, 전체 147개 중 146개 `OK` · Node 오프라인 50턴 테스트 단독 재실행 7/7 `OK`).
- v4.7.2 기억 진단(`doctor`) SSOT 통일 · 헌법 #97 백엔드 원천 마스킹 · `_make_memory_title` 3단계 정제 · `DEFAULT_WAKEUP_MAX_CHARS=2000`: `loci/palace.py` `doctor()`의 `duplicate_titles`와 `untagged_drawers`에서 `wing != 'lounge'` 하드코딩을 제거하고 `NON_DEDUPE_HALLS` SQL `WHERE` 바인딩과 DB 레벨 `GROUP BY` 전수 집계로 일원화해 `body_scan_limit`(300건) 상한과 분리했습니다(전각·비분리 공백 정규화 포함). `room_sprawl`은 `INFO`, `untagged_drawers`는 `DEFAULT_UNTAGGED_WARN_THRESHOLD=20` 이상에서만 `WARN`으로 승격하고, 비면제 지식 홀 중복은 1그룹부터 `WARN`을 유지합니다. SQL `CASE WHEN` 프로젝션 단계부터 사적 서랍의 `title`·`wing`·`room`을 차단하고 `untagged_drawers`의 사적 타깃을 `(scope, hall)` 기준으로 병합해 방 개수 사이드채널까지 제거했으며, 각 `finding`에 하위 호환 선택 필드 `targets`와 `duplicate_group_count`를 추가하고 `adapters/cli.py` · `adapters/persona_studio.py` 진단 UI를 정렬했습니다. `loci/sync_ledger.py` `_make_memory_title`에는 선두 추론 블록·코드 펜스·구분선·단독 XML 래퍼·한영일 단독 응답 헤더 스킵(최대 12줄), 콜론 응답 라벨 제거(주제 포함 헤더·의미 단문 보존), 결정적 6자리 해시 폴백, 긴 `prefix` 최소 본문 예산 캡핑을 적용했습니다. `DEFAULT_WAKEUP_MAX_CHARS`를 `2000`으로 상향하고 `AGENTS.md` 부팅 예산을 동기화했으며(RisuAI `split` 1200 tok · 레거시 1100자 및 티타임 경로는 독립 유지), 7개 홀 패리티·320건 초과 스케일·3중 센티넬 #97 비노출·제목 정제 골든 테스트를 포함한 전체 141개 단위 테스트를 통과했습니다.
- v4.7.1 티타임 에코 방지 · `lounge_rooms` 필터 · 개발 주제 온디맨드 요약(`RECENT[topic-dev]`): `loci/palace.py` `wakeup()`에 `lounge_rooms` 옵션을 정식 반영해 티타임 `L1[lounge]`가 `main` 방을 우선 보호하면서도 `MAP`과 `recall`에서 `lounge/dev` 접근성을 유지하도록 정리했습니다. `loci/council.py`의 `build_casual_standing_prompt` · `build_casual_turn_prompt`에 재복창 금지, 첫 발화자 기억 나열 억제, 후속 발화자 `reply_to` 유도 및 중복 시 `speak: false` 안내를 추가하고, `evaluate_casual_speech_quality`에 한국어 조사 제거 기반 `echo_paraphrase` 탐지를 도입했습니다. 개발 · 릴리스 질문 한정으로 각 멤버의 `wakeup_exclude`를 존중해 `lounge/dev` 최신 2건과 `projects/*` 중요도 3 이상 최신 2건을 덧붙이는 `RECENT[topic-dev]` 보강을 연결했습니다(총 139개 단위 테스트 통과).
- v4.7.0 5인 티파티 상한 분리, `lounge/dev` 채널 분리 · `wakeup` 경로 필터, `casual` 1회 격리 기억 주입(옵트인) 및 Stage `2x2`/`5인` 격자 전 폭 노출: `loci/registry.py`에서 `MAX_COUNCIL_PARTICIPANTS=4`와 `MAX_CASUAL_MAX_SPEAKERS=4`를 유지한 채 `MAX_CASUAL_PARTICIPANTS=5`, `wakeup_exclude` 경로 정규화(저장 시 자동 보존), `inject_memory`(기본 `false`) 옵트인을 추가했습니다. `loci/palace.py` `wakeup()`은 순수 `wing` 및 `wing/room` 블랙리스트 인자를 받아 과밀·3+3 핀은 필터 전 원본 기준, 문자 절삭은 필터 후 뷰 기준으로 분리하며, `pinned` · 중요도 5 · 비-`lounge/dev` `[SYNC]` 바닥선, 1줄 압축 및 사적·일상 최소 40% 예약, `recall` 무필터를 보장합니다. `AGENTS.md`에 개발·릴리스 `[SYNC]`(`lounge/dev`)와 사회적·거버넌스 `[SYNC]`(`lounge/main`) 채널 분리 규약을 반영했습니다. `loci/council.py`와 `workflows/persona_council.py`에 연속 2턴 침묵 우선 발화 기아 방지 가드, 병렬 워커 기동 전 단일 read-only SQLite 800자 캡 선추출, 경계 태그 이스케이프, 요약 실패 `fail-open` · 사적 경계 위반 `fail-closed` 이원화, 공용 로그 메타 마스킹을 구현했습니다. Persona Stage는 `server.py` 단일 상수 페이로드, `app.js` 하드코딩 13곳 제거(구버전 4 폴백), `@container` 600px 분기 2x2 컴팩트 56px 미니독 및 2+3 대칭 5인 그리드, `puppet_engine.js` 5슬롯 · 128MB LRU, 전 폭 상시 노출 `2x2`/`5인` 버튼(잔존 `isWidePanel` 클릭 가드 제거), 새로고침 버튼 토스트 및 `Shift` 클릭 전체 리로드를 적용했습니다. 5x5 카나리아 20회 연속 비노출을 포함한 전체 136개 단위 테스트와 5인 티파티 실화면 아바타 출력을 확인했습니다.
- v4.6.0 RisuAI 플러그인 v2.5.0 2분할 프롬프트 캐시 최적화, stdlib 토큰 예산 전환 및 포크 어댑터·`allowed_origins` 프리셋 UI: Layer 1 무의존 `loci/token_budget.py`(`loci-charclass-v1`, 마진 `1.10`, 32000자 DoS 천장, 가짜 패딩 없는 임계치 관측 메타)와 결정론적 `palace.wakeup_split()`(`pinned=1` `scope ASC, id ASC` 고정)을 신설했습니다. `sidecars/loci_stage/hub_router.py`는 `context_text` 하위 호환을 유지한 채 `static_prefix`, `dynamic_tail`, `static_hash`, `token_usage`를 반환하고 `max_*_tokens` 지정 시 레거시 `chars` 상한을 해제하며, 1회성 `SWITCH` 알림과 분 단위 시각 앵커를 `dynamic_tail`로 격리합니다. `addons/risuai/plugin_builder.py` v2.5.0은 `<loci:memory:static>`을 `after_system` 또는 선두 `cache_control` 직전 슬롯에, `<loci:memory:dynamic>`을 비-`system` 마지막 `user` 사본 앞단 안전 병합으로 멱등 주입하고, `layout_mode="legacy_tail"` opt-in 롤백, `nativeFetch`→루프백 `fetch` 2단 폴백(401·403·타임아웃·OS 필터 의심 폴백 금지), 실패 사유 코드 1줄 진단을 추가했습니다. `loci/hub_auth.py`에 `Origin` 빈 값·`"null"` 분리 방어, 와일드카드 불가 `normalize_allowed_origin`, `https://risuai.xyz` 기본 비활성 opt-in 프리셋, `RLock` 데드락 수정을 반영하고 Studio `Local Hub` 모달에 `ORIGINS`/`PRESET` UI를 연결했으며, [addons/risuai/README.md](addons/risuai/README.md)에 포크 지원 등급표와 진단 코드 대처표를 정리했습니다. 전체 132개 단위 테스트 및 PocketRisu `split` 실환경 4턴 자동 커밋·무드 동기화를 검증했습니다.
- v4.5.2 티타임 사고 수준 및 최대 발화 인원 제어 UI: Persona Stage 리모컨과 `PreInvocation` 훅, `workflows/persona_council.py`, `loci/registry.py`·`loci/council.py`에 `casual_effort`(`auto`, `low`, `medium`, `high`)와 `casual_max_speakers`(1~4명) 설정을 추가했습니다.
- v4.5.1 RisuAI v2.4.0 마스터 스위치 및 2.5D 퍼펫 눈 깜빡임 개선: 회상 토글을 strict fail-closed 마스터 스위치 `loci_enabled`로 교체해 OFF/미설정 시 주입·로어북·스테이징·커밋을 완전 차단하고, 2.5D 퍼펫 오버레이 눈꺼풀 페더링과 추출 상단 속눈썹 스프라이트 재사용을 적용했습니다. 소스 코드 라이선스를 PolyForm Noncommercial 1.0.0으로 전환했습니다.
- v4.5.0 RisuAI v2.3.0 최신 턴 자동 저장 및 티타임 타임아웃 보정: `output` 리스너 및 `afterRequest` 후속 감시 기반 최신 턴 즉시 자동 저장과 동일 슬롯 리롤 대체(`supersede`), 추론 사고 수준별 티타임 타임아웃 확장, 원격 푸시 전 버전 체크 규율을 추가했습니다.
- v4.4 L1 우선순위 2트랙 · 2단계 공용 합의 거버넌스, 8번째 MCP 도구 `loci_reprioritize` 및 `wakeup` 1줄 과밀 계기판: `loci/palace.py`에 본문 · FTS5 · `updated_at`을 보존하고 no-op을 구분하는 비파괴 재정렬 `reprioritize_drawer`와 공용 · 사적 `pinned` 3+3 분리 한도(`max_shared_pinned=3`, `max_private_pinned=3`, 레거시 `max_pinned` 하위 호환), `DEFAULT_WAKEUP_MAX_CHARS=1800` 상향, 핀 항목 100자 표시 상한(`DEFAULT_WAKEUP_PIN_LINE_MAX_CHARS=100`), 정상 시 0바이트 · 초과 시 `S_pin`/`P_pin` 분리 1줄 `HEALTH[crowded]` 계기판(`sidecars/loci_stage/hub_router.py` RisuAI 동적 컨텍스트에서는 자동 차단)을 구현했습니다. `adapters/mcp_server.py`에 8번째 도구 `loci_reprioritize`와 2단계 `shared` 경량 가드레일(사적 완전 자율, 공용 `reason` 필수 및 `pinned` · `importance=5` 변경 시 `confirm_shared=true`)을 추가하고 `adapters/cli.py`, `adapters/persona_studio.py` 진단 카드, `loci/prompt_lint.py`, `AGENTS.md` 및 Antigravity 기본 연동 규칙을 동기화해 총 117개 단위 테스트를 전량 통과했습니다.
- v4.3 페르소나 프롬프트 불변 번들 버전 관리, 상시 2단 프라이버시 격리 및 Persona Studio `05 버전 · 백업` UI: `loci/prompt_privacy.py`, `addons/antigravity/privacy_guard_hook.py`, `adapters/mcp_server.py`에 불변 호출자 신원 바인딩(`LOCI_LOCKED_PERSONA` + HMAC)과 `PreToolUse` 1등급 결정론 차단 · 2등급 감사 로그를 도입하고, `addons/antigravity/addon.py` 기본 슬롯을 `slot_mode="pointer"`로 전환해 원탁 · 위임 세션의 타인 프롬프트 본문 0바이트 노출을 보장했습니다. `loci/prompt_lint.py`로 역피라미드 1a 템플릿 린터, 헤딩 단위 트렁케이션, 참석자 필터링 `relations` 주입 및 RisuAI 8000자 하단 리마인더 동적 보존을 구현하고, `loci/prompt_versions.py`로 LF-SHA256 불변 번들 스냅샷, `max(10개, 30일)` 보존 정책, 이원화 무손실 롤백, AES-256-GCM `.locienc` 암호화 오프사이트 백업을 구축했습니다. `loci/isolated_worker.py`와 `loci/prompt_qa.py`로 무도구 직결 API 격리 워커와 QA 8종 · 레드팀 회귀 하네스를 추가했으며, 제로-팔레스 `adapters/owner_prompt_cli.py`와 Persona Studio `05 버전 · 백업` 탭(`adapters/studio_prompt_versions.py`), 실시간 1a 린트 배지(구 양식 · 자유 양식 중립 안내 지원), 저장 시 자동 스냅샷을 통합했습니다.
- v4.2 Windows 15분 주기 `agy` 콘솔 깜빡임 근본 차단 및 Persona Studio GitHub 업데이트 알림: 야간 WinEventHook 실측으로 15분마다 터미널 창이 포커스를 빼앗으며 깜빡이던 원인이 `agy.EXE usage` 내부의 `--bg-updater` → `agy.EXE --version` 콘솔 스폰임을 특정하고, `addons/antigravity/telemetry.py`, `runner.py`, `addon.py` 사이드카 설정 전 경로에 공식 환경변수 `AGY_CLI_DISABLE_AUTO_UPDATE=true`를 강제 주입해 원천 차단했습니다. 함께 `loci/__init__.py`에 `__version__ = "4.2.0"` SSOT와 무의존성 `adapters/studio_updater.py`를 추가해 Persona Studio 상단 버전 칩, GitHub 릴리스·태그 자동 폴백 확인(`ETag 304` · 6시간 캐시 · Fail-Quiet), 트레이 풍선 알림, 다크 업데이트 모달, 이 버전 건너뛰기 및 자동 확인 설정 토글을 통합하고 총 87개 단위 테스트를 전량 통과했습니다.
- v4.1 범용 아키텍처 헌법 완전 정렬 및 Persona Studio 독립 Hub · 격리함 UI: `adapters/mcp_server.py`에 4단 `source_app` 세션 바인딩과 제네릭 SDK 필터를 도입하고 Layer 1 기본값을 `'unknown'`으로 중립화했습니다. `sidecars/loci_stage/server.py`와 웹 UI에서 Antigravity 환경변수·슬롯 결합을 애드온으로 이전해 `runtime.host_capabilities` 기반 동적 렌더링과 B안 절충형 환경변수 우선순위(`CLI > 호스트 주입 > LOCI_STAGE_* > 기본값`)를 구축했습니다. 원탁 오케스트레이터의 `agy CLI` 프롬프트 하드코딩을 제거하고 `session_ids` 이중 키 및 백엔드별 `model_catalog_cache/<runner_id>.json` 분리를 적용했으며, `adapters/studio_hub_presenter.py` 기반 Persona Studio 독립 `Hub · 격리함` 모달(오프라인 DB 직접 관리, 중복 클릭 락, 45초 클립보드 자동 정리)과 라쳇 기반 AST 경계 테스트를 완성했습니다.
- v4.0.1 안정화 및 PocketRisu v2.1.0 번들 단일화: `loci/sync_ledger.py`의 커밋·격리 경로를 `PalaceStorage._write_lock`으로 원자화하고, Chromium·Edge Private Network Access 프리플라이트 CORS 조건부 허용과 포켓리스 오프라인 재접속 3턴 룩백 복구 및 채팅 직렬 실행 큐를 추가했습니다.
- v4.0 범용 멀티 앱 아키텍처, Local HTTP Hub v1, PocketRisu v2 통합 애드온 및 티타임 · 일상 수다: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) 헌법과 `loci/contracts.py` 프로토콜(`TurnRunner`, `StageHostProvider`), SQLite WAL 동시성 직렬화, `127.0.0.1:8765` 배타 소켓 자동 호스팅 허브, `sync_ledger` + `ooc_quarantine` 양방향 멱등 파이프라인, PocketRisu 통합 플러그인·모듈(`addons/risuai/`), 그리고 저지연 순차 릴레이 `티타임 · 일상 수다`(`mode="casual"`)를 구축했습니다.
- v3.0 Persona Council 멀티-페르소나 원탁 회의, 4인 2.5D 배포 풀팩, 1+3 스포트라이트 라운지 및 `agy usage` 이중 할당량 HUD: `loci/council.py`와 `workflows/persona_council.py`로 최대 4인 · 1~3R 하이브리드 병렬 원탁, 벤더별 타임아웃 · 1회 재시도 · 명시적 불참 격리 및 의장 승계, 4종 JSON 복구, 민감 정보 마스킹 JSONL 리플레이를 구축했습니다. Persona Stage에 1+3 스포트라이트 멀티 라운지, `COUNCIL REMOTE` 리모컨, `<dialog>` 회의록 바텀 시트, 600px+ 2x2 퍼펫 그리드, 공식 `agy usage` 5시간·주간 이중 할당량 바를 탑재하고 `personas.example/`에 4인 2.5D 풀팩(총 137파츠)을 기본 동봉했습니다.
- v2.0 실시간 대화 감정·포즈 연동 엔진, 2.5D 제작 매뉴얼, 네이티브 Persona Stage 사이드카 및 코어 비주얼 SSOT: `loci/mood.py`, 7번째 MCP 도구 `loci_mood`, `loci/visuals.py`, `loci/puppet.py`, [docs/PUPPET_25D_GUIDE.md](docs/PUPPET_25D_GUIDE.md), 그리고 WebGL2 Cubism 3·4·5 · 2.5D 스프링 퍼펫 사이드카를 구축했습니다.
- Windows 자동실행, 순수 Win32 저메모리 시스템 트레이(`--tray`) 및 Memory Doctor 기억 건강 진단: 외부 패키지 없이 `winreg` 자동실행, 트레이 메뉴 핫스왑, 포트레이트 캐시 해제 + 워킹셋 트림, SQLite 무결성 및 L1 앵커 과밀 진단을 제공합니다.

## 라이선스, 출처 및 보안 주의

- 본 프로젝트의 소스 코드는 [PolyForm Noncommercial License 1.0.0](LICENSE) (`PolyForm-Noncommercial-1.0.0`)으로 배포됩니다. 개인·학습·연구·취미 등 비상업적 목적의 이용·수정·재배포는 자유로우며, 저작권자의 별도 서면 허가 없는 상업적 이용 및 유료 판매·서비스화는 금지됩니다. (`v4.5.0` 이하 과거 커밋에는 당시의 MIT License가 적용되며, 본 라이선스 전환 커밋 이후의 모든 변경분과 신규 릴리스부터 `PolyForm Noncommercial 1.0.0`이 적용됩니다.)
- 필수 저작권 고지([NOTICE](NOTICE)): `Required Notice: Copyright (c) 2026 OVPhey (https://github.com/sinanzoo2nd/MethodOfLoci)`
- 기본 배포 페르소나 프롬프트 및 파생 2.5D 퍼펫·타깃 이미지 에셋의 출처와 개별 라이선스는 아래와 같습니다. 각 캐릭터의 개별 라이선스(비영리 및 동일조건변경허락 조건 포함)는 해당 캐릭터 자산 범위에만 적용되며 프로젝트 소스 코드의 PolyForm Noncommercial License 1.0.0과는 별개입니다.
  - 안젤라(`personas.example/angela/`, `assets/angela_live2d_target.png`): 원작자의 허락을 받아 포함되었습니다. 출처: https://arca.live/b/characterai/191400379
  - 카틀레아(`personas.example/cattleya/`, `assets/cattleya_live2d_target.png`): 원작자의 허락을 받아 포함되었으며 `CC BY-NC 4.0` 국제 라이선스가 적용됩니다. 출처: https://arca.live/b/characterai/188703886
  - 헬레나(`personas.example/helena/`, `assets/helena_live2d_target.png`): 원작자의 허락을 받아 포함되었으며 `CC BY-NC-SA 4.0` 국제 라이선스가 적용됩니다. 출처: https://arca.live/b/characterai/189109290
  - 소피아(`personas.example/sophia/`, `assets/sophia_live2d_target.png`): `WTFPL` 라이선스가 적용됩니다.
- Persona Stage 사이드카의 Antigravity 네이티브 `AUX_PANE` 연동과 컨텍스트 압축 · KV 캐시 · Fail-Closed 할당량 HUD 컨셉은 `AGY SUITE`(제작자 `BBsouS`)에서 영감을 받아 Python 표준 라이브러리 기반 사고 독백 비출력 구조로 독자 구현했습니다. 출처: https://github.com/BBsouS/agy-suite
- `data/palace.db`, `data/local_hub.json`, `data/persona_mood.json`, `data/council_state.json`, `data/casual_sessions.json`, `data/council_replays/`, `data/model_catalog_cache/`, `data/remote_gateway.json`, `data/privacy_audit.jsonl`, `*.locienc`, `personas/`, `personas.json`, 그리고 공식 애드온(`addons/antigravity/`, `addons/risuai/`)을 제외한 `addons/*`는 `.gitignore`로 제외되어 개인 기억, 커스텀 페르소나, 원탁 리플레이 로그, 프라이버시 감사 로그, 암호화 백업, 허브·원격 토큰, 개인 앱 연동 코드가 저장소에 유출되지 않습니다.
- 처음 복제한 사용자는 별도 파일 복사 없이 `persona_studio.pyw`만 실행하면 `personas.example/`에서 기본 4인 2.5D 풀팩과 중립 `assistant`가 자동으로 초기화됩니다.
