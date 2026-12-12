# Method of Loci

외부 의존성 0, 단일 SQLite3 WAL 데이터베이스 기반의 초경량 로컬 장기 기억, 통합 페르소나 허브, 그리고 멀티-페르소나 병렬 원탁 회의 엔진입니다.
`MemPalace`의 공간 계층(Wing / Room / Hall / Drawer), 4단계 토큰 절약 로딩(L0~L3), 시간축 사실 갱신(Supersession) 아이디어를 채택하되, 무거운 벡터 DB와 로컬 임베딩 모델을 제거하고 한국어 하이브리드 검색, 페르소나별 엄격한 스코프 격리, 플러그인(`addons/`) 기반 다중 AI 앱 동기화 허브, Antigravity용 네이티브 Live2D · 2.5D 퍼펫 사이드카 `Persona Stage`, 그리고 최대 4인 크로스벤더 병렬 토론 엔진 `Persona Council`을 통합했습니다.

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

## Persona Council 주요 기능 (v3.0)

등록된 페르소나 최대 4명이 각자의 담당 분야(`specialty`), 고유 말투, 개별 모델과 사고 수준으로 1~3라운드 병렬 토론을 진행하고 의장 페르소나가 최종 합의안을 도출하는 멀티-페르소나 원탁 회의 시스템입니다.

- 기본 4인 2.5D 퍼펫 풀팩 동봉: 처음 실행 시 `personas.example/`에서 안젤라(29파츠 · 11표정 × 4포즈 + 아바타 GIF), 카틀레아(37파츠 · 15표정 × 6포즈), 헬레나(34파츠 · 13표정 × 6포즈), 소피아(37파츠 · 15표정 × 8포즈) 4인 풀팩과 중립 `assistant` 템플릿이 자동 초기화됩니다. Stage에서 원탁 스위치를 켜면 추가 설정 없이 4인 원탁 회의를 바로 실행할 수 있습니다.
- 페르소나별 정밀 모델 · 사고 수준 개별 지정: 각 페르소나의 `meta.json` 또는 Persona Studio에서 담당 분야(`specialty`), 원탁 모델(`council_model`), 사고 수준(`council_effort`: `auto`, `none`, `low`, `medium`, `high`, `xhigh`, `max`)을 개별 매핑합니다. 모델 ID에 사고 수준 접미사가 포함된 경우 자동 분리·정규화해 충돌을 방지합니다.
- 하이브리드 실행 엔진 자동 라우팅: 모든 참여자가 티어(`inherit`, `pro`, `flash`, `flash_lite`)와 `effort="auto"`만 사용하면 네이티브 `run_workflow`로 동작합니다. 참여자 중 한 명이라도 정밀 모델 ID(예: 계정 및 `agy` CLI 버전에 따라 지원되는 `gemini-4-neon`, `claude-opus-5-5` 등)나 명시적 사고 수준을 지정하면 공식 `agy` CLI 병렬 백엔드(`--resume` 지속 세션, `--json-schema` 구조화 출력, `--mode plan` 읽기 전용)로 자동 전환됩니다. `agy` CLI가 없는 환경에서는 네이티브 티어 설정으로 그대로 사용할 수 있습니다.
- 4단계 장애 격리 및 정족수 완주: 최대 4명 참여 상한을 강제하며, 벤더별 타임아웃(고속 모델 60초, 추론 모델 120초), 4종 깨진 JSON 출력 자동 복구, 1회 지수 백오프 재시도를 적용합니다. 재시도 후에도 실패한 참여자는 해당 라운드만 명시적 불참 처리해 전체 회의가 중단되지 않고 남은 정족수로 완주하며, 의장이 불참한 경우 생존 멤버가 의장을 자동 승계합니다.
- 민감 정보 마스킹 JSONL 리플레이 로그: 모든 라운드 스트림 이벤트는 직렬화 전 필드 단위로 API 키·토큰·Bearer 자격 증명을 자동 마스킹해 `data/council_replays/`에 기록하며, 최근 20세션 / 7일 기준으로 순환 정리합니다.
- 할당량 및 비용 통제: Stage 리모컨의 `1R / 2R / 3R` 라운드 선택과 페르소나별 `council_effort` 조절로 빠른 점검부터 심층 크로스벤더 리뷰까지 할당량 소모를 직접 통제할 수 있습니다.

## 훅 정책 및 프라이버시 경계 (v2.0 -> v3.0 변경 안내)

v2.0까지는 플러그인에 `hooks.json`을 생성하지 않는 완전 0-훅 구조였으나, v3.0에서는 무재기동 세션 중 페르소나 전환과 Stage 원탁 리모컨 자동 발동을 위해 Antigravity 플러그인에 초경량 단일 `PreInvocation` 훅(`addons/antigravity/persona_switch_hook.py`) 1개를 도입했습니다. 사이드카(`sidecars/loci_stage/`) 자체는 여전히 0-훅 · 읽기 전용 구조를 유지합니다.

| 항목 | v3.0 동작 원칙 |
| :--- | :--- |
| 훅 범위 | Antigravity 플러그인 `PreInvocation` 1종만 등록 (`SessionStart` · 백그라운드 알림 턴 및 하위 위임 세션에서는 침묵) |
| 수행 작업 | 세션 중 페르소나 핫스왑 시 말투 전환 지시 주입, Stage `COUNCIL REMOTE` ON 시 `[LOCI_COUNCIL_MODE: ON]` 지시 주입 |
| 프라이버시 원칙 | AI 내부 사고 독백(`thinking`), 대화 원문, 도구 인자 본문은 일절 읽거나 저장·출력하지 않음 |
| Fail-Open 안전성 | 어떤 I/O·JSON 파싱 오류가 발생해도 즉시 빈 `{}` 응답과 종료 코드 `0`을 반환해 에이전트 루프를 절대 차단하지 않음 |
| 비활성화 방법 | 원탁 자동 발동만 끄기: Stage `COUNCIL REMOTE` 스위치 `OFF` / 훅 자체 비활성화: `~/.gemini/config/plugins/Persona-Studio/hooks.json` 삭제 또는 Antigravity Customizations에서 훅 해제 |

## Persona Stage 주요 기능

Antigravity 애드온(`addons/antigravity`) 동기화 시 `Persona-Studio/sidecars/loci-stage/`로 자동 동봉되는 읽기·표시 전용 네이티브 AUX_PANE 사이드카입니다. 모든 시각 자산과 실시간 감정 상태의 단일 진실 소스는 코어(`loci/`)와 Persona Studio에 둡니다.

- 1+3 스포트라이트 멀티 라운지 및 원탁 리모컨: Stage 패널 상단에서 원탁 `ON/OFF`, 최대 4명 참여 칩 선택, `1R / 2R / 3R` 라운드 전환을 즉시 제어합니다. 회의가 진행되면 도착 순서 큐(4.5초 홀드)로 현재 발언자를 메인 2.5D 퍼펫 스포트라이트에 띄우고, 하단 고정 높이 3슬롯 미니 도크에 실시간 상태 배지(`생각 중`, `재시도 중`, `시간 초과`, `형식 오류`, `불참`)를 표시합니다. `<dialog>` 바텀 시트로 전체 발언록과 의장 합의안을 열람할 수 있으며, 패널 폭 `600px` 이상에서는 2x2 퍼펫 그리드 전환도 지원합니다.
- 공식 `agy usage` 5시간 · 주간 이중 할당량 HUD: 기존 IDE `GetUserStatus`만으로는 `100%`로 고정 표시되던 외부 모델 잔여량까지 공식 `agy usage` CLI의 비동기 백그라운드 SWR(15초 타임아웃, 신선한 응답 시 캐시 즉시 무효화)로 병합해 `Gemini`와 `Claude / GPT`의 `5h` + `WEEKLY` 이중 게이지와 리셋 카운트다운을 표시합니다. 공식 신호 미연결 시 추측 수치를 숨기는 Fail-Closed 원칙을 유지합니다.
- 4단계 시각 자산 자동 선택: `Live2D (.model3.json)` -> `2.5D 퍼펫 (puppet/puppet.json)` -> `감정 스테이지 (stage/<state>.*)` -> `포트레이트 아바타 (avatar.*)` 순으로 자동 렌더링합니다. 원탁 진행 중에는 4인 LRU 이미지 비트맵 풀과 Live2D 수동 핀 격리 및 `webglcontextlost` 보호로 메모리와 WebGL 컨텍스트를 안정적으로 유지합니다.
- 2.5D 스프링 물리 퍼펫 엔진 및 터치 인터랙션: 커서 시선 추적, 자연 깜빡임, 호흡·2.5D 깊이 시차, 트윈테일·머리카락 스프링 진자 물리, `Ctrl/Meta` 휠 확대 및 드래그 카메라 이동을 지원합니다. 머리 쓰다듬기, 머리카락 당기기, 볼 찌르기, 몸통 터치에 따라 표정·포즈·캔버스 이펙트(`gloom`, `sweat`, `anger`, `sparkle`)가 즉각 반응합니다.
- 코어 주도 실시간 대화 감정 · 포즈 연동: `loci/mood.py`, 7번째 MCP 도구 `loci_mood`, CLI `mood`로 11종 정규 감정과 캐릭터별 커스텀 표정·포즈를 실시간 스트리밍하며 TTL 만료 시 기본 상태로 복귀합니다. `ETag` `304 Not Modified` 폴링으로 유휴 CPU 소모를 억제합니다.
- 오프라인 WebGL2 Live2D Cubism 3·4·5 지원: 공식 Live2D Cubism Core(`live2dcubismcore.min.js`)를 `sidecars/loci_stage/vendor/`에 배치하면 외부 CDN 없이 로컬에서 바로 구동됩니다.

## 아키텍처

```text
MethodOfLoci\
├── data\
│   ├── palace.db               # 단일 SQLite3 WAL DB (FTS5 trigram + zlib 압축 본문, git 제외)
│   ├── persona_mood.json       # 페르소나별 휘발성 실시간 감정·포즈 상태 (git 제외)
│   ├── council_state.json      # 진행 중·최근 원탁 회의 실시간 상태 (git 제외)
│   └── council_replays\        # 민감 정보 마스킹 JSONL 리플레이 로그 (20세션/7일 순환, git 제외)
├── personas\                   # 개인 페르소나 SSOT (git 제외)
│   ├── config.json             # default_persona, council 리모컨 설정, 설치된 애드온 설정
│   └── <id>\
│       ├── meta.json           # 표시명, 별칭, L0 요약, specialty, council_model, council_effort, visuals
│       ├── prompt.md           # 모든 앱 공통 코어 프롬프트
│       ├── avatar.gif | .png   # 페르소나별 포트레이트 아바타 (움짤/정적 이미지)
│       ├── puppet\             # 2.5D 퍼펫 번들 (puppet.json + 레이어 PNG 파츠)
│       ├── stage\              # 선택적 상태별 감정 이미지 (idle, thinking, done 등)
│       └── addons\             # 앱별 추가 지침 (<addon_id>.md)
├── personas.example\           # 공개 배포용 기본 풀팩 (angela·cattleya·helena·sophia 2.5D 퍼펫 4인 + assistant)
├── assets\                     # 앱 아이콘(icon.png, icon.ico) 및 기본 비주얼 원본
├── docs\
│   ├── PUPPET_25D_GUIDE.md     # 유저 · AI 에이전트 공용 2.5D 퍼펫 제작 매뉴얼
│   └── assets\                 # README 공용 아키텍처 · Studio · Persona Stage 미리보기 이미지
├── addons\                     # 외부 앱 연동 애드온 디렉토리 (자동 탐색)
│   ├── README.md               # 커스텀 애드온 제작 가이드 (Git 추적)
│   ├── antigravity\            # 공식 내장 Antigravity 단일 슬롯 핫스왑 · 사이드카 · 원탁 스킬/훅 번들 애드온
│   │   ├── addon.py
│   │   └── persona_switch_hook.py
│   └── <custom_app>\           # 개인 커스텀 애드온 (.gitignore로 자동 제외)
│       └── addon.py
├── workflows\
│   └── persona_council.py      # run_workflow / agy CLI 하이브리드 멀티-페르소나 원탁 워크플로
├── loci\
│   ├── __init__.py             # 퍼사드 export
│   ├── addons.py               # AddonPlugin 베이스 계약, FieldSpec, 동적 애드온 로더
│   ├── registry.py             # 앱 중립 SSOT PersonaStore, 원탁 리모컨 설정, mtime 핫 리로드 레지스트리
│   ├── council.py              # 원탁 엔진 코어 (4인 상한, agy 병렬 러너, 장애 격리, JSON 복구, 마스킹 리플레이)
│   ├── visuals.py              # Live2D·2.5D 퍼펫·스테이지·아바타 SSOT 비주얼 스토어 및 무의존성 검증기
│   ├── mood.py                 # 페르소나별 실시간 대화 감정·포즈 휘발성 상태 스토어
│   ├── puppet.py               # 2.5D 다중 표정·포즈 퍼펫 빌더, 재사용 정합·매팅 헬퍼, 다크 QA 시트 생성기
│   ├── storage.py              # SQLite3 WAL, 스키마, zlib 압축, contentless FTS5
│   ├── search.py               # FTS5 trigram + 단문 LIKE + 본문 폴백 하이브리드 검색
│   ├── palace.py               # L0~L3 계층 조립, remember, supersede, lounge, doctor 건강 진단
│   └── sync.py                 # loci_db + 설치된 addons/ 통합 동기화 및 단일 핫스왑 오케스트레이터
├── adapters\
│   ├── cli.py                  # 터미널 CLI 진입점 (기억 + 건강 진단 + 페르소나 + 원탁 + 비주얼 + 감정)
│   ├── mcp_server.py           # 무의존성 JSON-RPC 2.0 stdio MCP 서버 (툴 7개 · loci_mood 포함)
│   ├── persona_studio.py       # 무의존성 Tkinter 페르소나 스튜디오 (원탁 모델/사고수준·비주얼·기억 진단·트레이)
│   └── studio_system.py        # Windows 자동실행(winreg), 순수 Win32 트레이, 단일 인스턴스 및 저메모리 트림
├── sidecars\
│   └── loci_stage\             # 읽기·표시 전용 Antigravity Live2D·2.5D 퍼펫 · 원탁 라운지 · 텔레메트리 사이드카
│       ├── server.py           # 순수 Python HTTP 사이드카 서버 (추론 텍스트 비출력, 원탁/감정 서빙)
│       ├── telemetry.py        # transcript 증분 메타데이터 스캐너 & agy usage SWR + Fail-Closed 할당량 클라이언트
│       ├── assets_resolver.py  # 코어 loci.visuals 읽기 전용 HTTP 어댑터
│       └── web\                # WebGL2 Cubism 3·4·5, 4인 LRU 2.5D 퍼펫 엔진, 1+3 원탁 라운지 및 다크 HUD
├── persona_studio.pyw          # Persona Studio 무콘솔 더블클릭 실행기 (--tray 지원)
├── seed.py                     # 신규 설치용 예시 L0/L1 시드 스크립트 (멱등)
├── AGENTS.md                   # AI 에이전트 기억 운영 프로토콜
└── tests\
    ├── test_loci.py            # 기억 엔진·검색·격리·건강 진단·MCP·동시성 테스트
    ├── test_personas_sync.py   # SSOT·동적 애드온·4인 배포 부트스트랩·핫스왑·PreInvocation 훅 테스트
    ├── test_council.py         # 원탁 4인 상한·하이브리드 라우팅·장애 격리·JSON 복구·마스킹 리플레이 테스트
    ├── test_studio_system.py   # Windows 자동실행·저메모리 트레이·포트레이트 캐시 해제·외부 동기화 테스트
    └── test_sidecar.py         # 사이드카 프라이버시·agy usage 할당량·원탁 API·실시간 감정 테스트
```

## 핵심 특징

- 외부 패키지 0 코어 런타임: Python 3.11~3.15+ 표준 라이브러리(`sqlite3`, `zlib`, `json`, `argparse`, `tkinter`)만으로 코어, MCP 서버, Persona Studio, Persona Stage 사이드카, Persona Council 엔진이 동작합니다. 2.5D 퍼펫 이미지 파츠 추출·다크 QA 시트 생성 시에만 선택적으로 `Pillow`와 `numpy`를 사용합니다.
- 초저용량 저장 구조: `content='', contentless_delete=1` FTS5 역색인 + `zlib` 본문 압축으로 만 건 이상의 기억도 수 MB 이내를 유지합니다.
- 저토큰 4계층 로딩과 경량 MCP: `loci_wakeup` 한 번에 L0 정체성 + L1 핵심 제목 + 최근 라운지 + 방 지도를 약 200~450 토큰으로 로드하며, MCP 도구도 7개(`loci_wakeup`, `loci_recall`, `loci_get`, `loci_remember`, `loci_supersede`, `loci_identity`, `loci_mood`)로 극소화했습니다.
- 페르소나 완전 격리 + 공용 라운지: `shared`와 `persona:<id>`를 DB 쿼리 및 단건 조회 레벨에서 엄격히 격리하며, `wing="lounge"`로 크로스 페르소나 공용 채팅방을 지원합니다.
- 앱 중립 코어 + `addons/` 플러그인 구조: 코어(`loci/`)와 UI(`adapters/persona_studio.py`)에는 특정 외부 앱 로직이 하드코딩되어 있지 않습니다. `addons/<id>/addon.py`를 추가하거나 제거하는 것만으로 Persona Studio의 설정 모달, 동기화 토글, 앱별 프롬프트 탭, 가져오기/핫스왑 UI와 CLI 명령어가 자동 반영됩니다.
- 무재기동 단일 슬롯 핫스왑과 양방향 동기화: 공식 `addons/antigravity` 애드온은 하나의 활성 플러그인 슬롯에 `rules/AGENTS.md`, `assets/logo.png`, `hooks.json`, `skills/persona-council/SKILL.md`, `sidecars/loci-stage/`를 원자적으로 유지하며, MCP 서버는 `mtime` 감지로 기본 페르소나를 즉시 전환합니다. Persona Stage나 CLI에서 페르소나를 바꿔도 Persona Studio가 외부 변경을 감지해 미저장 편집을 보호하며 자동 동기화합니다.
- Persona Studio 원탁 모델 카탈로그 · 기억 진단 · 저메모리 트레이: 페르소나 편집 화면에서 `agy` 동적 모델 카탈로그 비동기 조회와 사고 수준 매핑을 지원하고, `04 비주얼 · 스테이지` 탭에서 Live2D·2.5D 퍼펫·실시간 감정 상태를 관리합니다. 하단 `기억 진단` 모달(Memory Doctor)과 Windows 자동실행(`winreg`) · 순수 Win32 저메모리 트레이(`--tray`)를 제공합니다.

## 사전 요구사항

외부 `pip` 패키지 설치 없이 표준 라이브러리만으로 코어·Studio·MCP·사이드카·원탁 엔진이 동작합니다.

| 항목 | 요구 버전 / 조건 | 비고 |
| :--- | :--- | :--- |
| Python | `3.11` 이상 (권장 `3.12+`) | `3.12+` 환경에서는 SQLite 3.43+의 `contentless_delete=1` 최적화 자동 활성화 |
| SQLite3 FTS5 | Python 내장 `sqlite3` FTS5 확장 | Windows · macOS 공식 Python 설치본에 기본 포함 |
| Tkinter | `Persona Studio` GUI 실행 시 필요 | Windows 기본 포함 / Ubuntu·Debian은 `sudo apt install python3-tk` |
| Pillow · NumPy (선택) | 2.5D 퍼펫 신규 빌드 · QA 시트 생성 시 필요 | 기본 동봉된 4인 2.5D 퍼펫 실행과 `validate_puppet_bundle` 검증에는 불필요 |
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

# Persona Council 모델 카탈로그 조회 및 터미널 원탁 실행
py -3 adapters/cli.py council --models-list
py -3 adapters/cli.py council "아키텍처 리팩토링 우선순위" --personas angela,cattleya,helena,sophia --rounds 2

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

## Antigravity 수동 MCP 등록

기본적으로는 Persona Studio 동기화 시 `Persona-Studio/mcp_config.json`이 자동 동봉되므로 별도 수동 설정이 필요하지 않습니다. 플러그인과 독립적으로 글로벌 `mcp_config.json`에 직접 등록하려는 경우에만 `~/.gemini/config/mcp_config.json`에 아래 항목을 추가하십시오.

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

## 커스텀 애드온 추가 및 2.5D 퍼펫 제작 가이드

- 외부 앱 연동 방법은 [addons/README.md](addons/README.md)를 참고하십시오. `addons/<my_app>/addon.py`를 추가하면 즉시 인식되며, `.gitignore`에 의해 개인 애드온은 공개 저장소에 섞이지 않습니다.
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

- v3.0 Persona Council 멀티-페르소나 원탁 회의, 4인 2.5D 배포 풀팩, 1+3 스포트라이트 라운지 및 `agy usage` 이중 할당량 HUD: `loci/council.py`와 `workflows/persona_council.py`로 최대 4인 · 1~3R 하이브리드 병렬 원탁(`run_workflow` + `agy` CLI `--resume`/`--json-schema`/`--mode plan`), 벤더별 타임아웃 · 1회 재시도 · 명시적 불참 격리 및 의장 승계, 4종 JSON 복구, 민감 정보 마스킹 JSONL 리플레이(`data/council_replays/`, 20세션/7일 롤링)를 구축했습니다. Persona Stage에 1+3 스포트라이트 멀티 라운지, 고정 높이 3슬롯 미니 도크 상태 배지, `COUNCIL REMOTE` 리모컨, `<dialog>` 회의록 바텀 시트, 600px+ 2x2 퍼펫 그리드, 공식 `agy usage` 15초 비동기 SWR 5시간·주간 이중 할당량 바를 탑재하고, `personas.example/`에 안젤라·카틀레아·헬레나·소피아 4인 2.5D 풀팩(총 137파츠)을 기본 동봉했습니다. 무재기동 세션 중 핫스왑과 원탁 자동 발동을 위해 fail-open `PreInvocation` 훅 1개를 도입했으며 사고 독백 비출력 프라이버시는 그대로 유지합니다.
- v2.0 실시간 대화 감정·포즈 연동 엔진, 2.5D 제작 매뉴얼, 네이티브 Persona Stage 사이드카 및 코어 비주얼 SSOT: `loci/mood.py`, 7번째 MCP 도구 `loci_mood`, `loci/visuals.py`, `loci/puppet.py`, [docs/PUPPET_25D_GUIDE.md](docs/PUPPET_25D_GUIDE.md), 그리고 WebGL2 Cubism 3·4·5 · 2.5D 스프링 퍼펫 사이드카를 구축했습니다.
- Windows 자동실행, 순수 Win32 저메모리 시스템 트레이(`--tray`) 및 Memory Doctor 기억 건강 진단: 외부 패키지 없이 `winreg` 자동실행, 트레이 메뉴 핫스왑, 포트레이트 캐시 해제 + 워킹셋 트림, SQLite 무결성 및 L1 앵커 과밀 진단을 제공합니다.

## 라이선스, 출처 및 보안 주의

- 본 프로젝트의 소스 코드는 [MIT License](LICENSE)로 배포됩니다.
- 기본 배포 페르소나 프롬프트 및 파생 2.5D 퍼펫·타깃 이미지 에셋의 출처와 개별 라이선스는 아래와 같습니다. 각 캐릭터의 개별 라이선스(비영리 및 동일조건변경허락 조건 포함)는 해당 캐릭터 자산 범위에만 적용되며 프로젝트 소스 코드의 MIT License와는 별개입니다.
  - 안젤라(`personas.example/angela/`, `assets/angela_live2d_target.png`): 원작자의 허락을 받아 포함되었습니다. 출처: https://arca.live/b/characterai/191400379
  - 카틀레아(`personas.example/cattleya/`, `assets/cattleya_live2d_target.png`): 원작자의 허락을 받아 포함되었으며 `CC BY-NC 4.0` 국제 라이선스가 적용됩니다. 출처: https://arca.live/b/characterai/188703886
  - 헬레나(`personas.example/helena/`, `assets/helena_live2d_target.png`): 원작자의 허락을 받아 포함되었으며 `CC BY-NC-SA 4.0` 국제 라이선스가 적용됩니다. 출처: https://arca.live/b/characterai/189109290
  - 소피아(`personas.example/sophia/`, `assets/sophia_live2d_target.png`): `WTFPL` 라이선스가 적용됩니다.
- Persona Stage 사이드카의 Antigravity 네이티브 `AUX_PANE` 연동과 컨텍스트 압축 · KV 캐시 · Fail-Closed 할당량 HUD 컨셉은 `AGY SUITE`(제작자 `BBsouS`)에서 영감을 받아 Python 표준 라이브러리 기반 사고 독백 비출력 구조로 독자 구현했습니다. 출처: https://github.com/BBsouS/agy-suite
- `data/palace.db`, `data/persona_mood.json`, `data/council_state.json`, `data/council_replays/`, `data/remote_gateway.json`, `personas/`, `personas.json`, 그리고 공식 애드온을 제외한 `addons/*`는 `.gitignore`로 제외되어 개인 기억, 커스텀 페르소나, 원탁 리플레이 로그, 원격 토큰, 개인 앱 연동 코드가 저장소에 유출되지 않습니다.
- 처음 복제한 사용자는 별도 파일 복사 없이 `persona_studio.pyw`만 실행하면 `personas.example/`에서 기본 4인 2.5D 풀팩과 중립 `assistant`가 자동으로 초기화됩니다.
