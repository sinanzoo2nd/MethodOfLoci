# Method of Loci

외부 의존성 0, 단일 SQLite3 WAL 데이터베이스 기반의 초경량 로컬 장기 기억 및 통합 페르소나 허브입니다.
`MemPalace`의 공간 계층(Wing / Room / Hall / Drawer), 4단계 토큰 절약 로딩(L0~L3), 시간축 사실 갱신(Supersession) 아이디어를 채택하되, 무거운 벡터 DB와 로컬 임베딩 모델을 제거하고 한국어 하이브리드 검색, 페르소나별 엄격한 스코프 격리, 플러그인(`addons/`) 기반 다중 AI 앱 동기화 허브, 그리고 Antigravity용 네이티브 Live2D · 2.5D 퍼펫 사이드카 `Persona Stage`를 통합했습니다.

![Method of Loci Architecture](docs/assets/architecture.jpg)

## 미리보기

### Persona Stage — 네이티브 Antigravity 2.5D 퍼펫 · Live2D · 실시간 감정 및 텔레메트리 사이드카

| Persona Stage 라이브 사이드카 패널 | 기본 동봉 안젤라 2.5D 퍼펫 4포즈 · 11표정 팩 |
| :---: | :---: |
| ![Persona Stage Live Sidecar](docs/assets/persona-stage.png) | ![Angela 2.5D Puppet 4 Poses 11 Expressions](docs/assets/angela-puppet-sheet.png) |

### Persona Studio — 기본 정보 · 포트레이트 아바타 · 즉시 핫스왑 · 비주얼 관리

![Persona Studio Main](docs/assets/studio-main.png)

| 앱별 애드온 레이어 (`addons/antigravity.md`) | 합성 프롬프트 미리보기 (`AGENTS.md`) |
| :---: | :---: |
| ![Persona Studio Addons](docs/assets/studio-addons.png) | ![Composed Preview](docs/assets/studio-preview.png) |

## Persona Stage 주요 기능

Antigravity 애드온(`addons/antigravity`) 동기화 시 `Persona-Studio/sidecars/loci-stage/`로 자동 동봉되는 0-훅 네이티브 AUX_PANE 사이드카입니다. 모든 시각 자산과 실시간 감정 상태의 단일 진실 소스는 코어(`loci/`)와 Persona Studio에 두며, 사이드카는 읽기·표시 전용으로 동작합니다.

- 0-훅 · 사고 독백 비출력 프라이버시: `hooks.json`을 생성하지 않으며, 세션 로그에서 모델명·턴/스텝 수·컨텍스트 토큰·캐시 읽기량 등 메타데이터만 증분 스캔합니다. 내부 사고 텍스트(`thinking`), 대화 원문, 도구 인자 본문은 일절 읽거나 저장·출력하지 않습니다.
- 4단계 시각 자산 자동 선택: `Live2D (.model3.json)` -> `2.5D 퍼펫 (puppet/puppet.json)` -> `감정 스테이지 (stage/<state>.*)` -> `포트레이트 아바타 (avatar.*)` 순으로 자동 렌더링합니다.
- 2.5D 스프링 물리 퍼펫 엔진: 커서 시선 추적, 자연 깜빡임, 호흡·2.5D 깊이 시차, 트윈테일 스프링 진자 물리, 상단 고정 0.68 포트레이트 프레이밍, 휠 확대 및 우클릭/Shift+드래그 카메라 이동을 지원합니다.
- 부위별 터치·드래그 인터랙션: 머리 쓰다듬기, 트윈테일 당기기, 볼 찌르기, 몸통 터치에 따라 표정·포즈·캔버스 이펙트(`gloom`, `sweat`, `anger`, `sparkle`)가 즉각 반응합니다.
- 코어 주도 실시간 대화 감정·포즈 연동: `loci/mood.py`, 7번째 MCP 도구 `loci_mood`, CLI `mood`로 대화 중 11종 정규 감정과 4종 포즈를 실시간 스트리밍하며 TTL 만료 시 기본 상태로 복귀합니다. `ETag` `304 Not Modified` 캐시 친화 폴링으로 유휴 CPU 소모를 억제합니다.
- 오프라인 WebGL2 Live2D Cubism 3·4·5 지원: 공식 Live2D Cubism Core(`live2dcubismcore.min.js`)를 `sidecars/loci_stage/vendor/`에 배치하면 외부 CDN 없이 로컬에서 바로 구동됩니다.
- 원클릭 핫스왑 및 Fail-Closed 텔레메트리 HUD: 사이드카 패널에서 페르소나를 즉시 전환할 수 있고, Persona Studio가 외부 전환을 자동 감지해 양방향 동기화합니다. 컨텍스트 압축 임계치 게이지, 최근 턴·누적 KV 캐시 적중률, 공식 API 미연결 시 추측 수치를 숨기는 Fail-Closed 할당량 바를 제공합니다.

## 아키텍처

```text
MethodOfLoci\
├── data\
│   ├── palace.db               # 단일 SQLite3 WAL DB (FTS5 trigram + zlib 압축 본문, git 제외)
│   └── persona_mood.json       # 페르소나별 휘발성 실시간 감정·포즈 상태 (git 제외)
├── personas\                   # 개인 페르소나 SSOT (git 제외)
│   ├── config.json             # default_persona 및 설치된 애드온별 엔드포인트 설정
│   └── <id>\
│       ├── meta.json           # 표시명, 별칭, L0 요약, targets, addon_meta, visuals(live2d_path)
│       ├── prompt.md           # 모든 앱 공통 코어 프롬프트
│       ├── avatar.gif | .png   # 선택적 페르소나별 포트레이트 아바타 (움짤/정적 이미지)
│       ├── puppet\             # 선택적 2.5D 퍼펫 번들 (puppet.json + 레이어 PNG 파츠)
│       ├── stage\              # 선택적 상태별 감정 이미지 (idle, thinking, done 등)
│       └── addons\             # 앱별 추가 지침 (<addon_id>.md)
├── personas.example\           # 공개 배포용 기본 페르소나 템플릿 (angela 2.5D 퍼펫 29파츠 + 아바타 + assistant)
├── assets\                     # 앱 아이콘(icon.png, icon.ico) 및 플러그인 기본 로고
├── docs\
│   ├── PUPPET_25D_GUIDE.md     # 유저 · AI 에이전트 공용 2.5D 퍼펫 제작 매뉴얼
│   └── assets\                 # README 아키텍처 · Studio · Persona Stage 미리보기 이미지
├── addons\                     # 외부 앱 연동 애드온 디렉토리 (자동 탐색)
│   ├── README.md               # 커스텀 애드온 제작 가이드 (Git 추적)
│   ├── antigravity\            # 공식 내장 Antigravity 단일 슬롯 핫스왑 & 사이드카 번들 애드온 (Git 추적)
│   │   └── addon.py
│   └── <custom_app>\           # 개인 커스텀 애드온 (.gitignore로 자동 제외)
│       └── addon.py
├── loci\
│   ├── __init__.py             # 퍼사드 export
│   ├── addons.py               # AddonPlugin 베이스 계약, FieldSpec, 동적 애드온 로더
│   ├── registry.py             # 앱 중립 SSOT PersonaStore, mtime 핫 리로드 레지스트리
│   ├── visuals.py              # Live2D·2.5D 퍼펫·스테이지·아바타 SSOT 비주얼 스토어 및 무의존성 검증기
│   ├── mood.py                 # 페르소나별 실시간 대화 감정·포즈 휘발성 상태 스토어
│   ├── puppet.py               # 2.5D 다중 표정·포즈 퍼펫 빌더, 재사용 정합·매팅 헬퍼, 다크 QA 시트 생성기
│   ├── storage.py              # SQLite3 WAL, 스키마, zlib 압축, contentless FTS5
│   ├── search.py               # FTS5 trigram + 단문 LIKE + 본문 폴백 하이브리드 검색
│   ├── palace.py               # L0~L3 계층 조립, remember, supersede, lounge, doctor 건강 진단
│   └── sync.py                 # loci_db + 설치된 addons/ 통합 동기화 및 단일 핫스왑 오케스트레이터
├── adapters\
│   ├── cli.py                  # 터미널 CLI 진입점 (기억 + 건강 진단 + 페르소나 + 비주얼 + 실시간 감정)
│   ├── mcp_server.py           # 무의존성 JSON-RPC 2.0 stdio MCP 서버 (툴 7개 · loci_mood 포함)
│   ├── persona_studio.py       # 무의존성 Tkinter 페르소나 스튜디오 (비주얼·Live2D·퍼펫·기억 진단·트레이 통합)
│   └── studio_system.py        # Windows 자동실행(winreg), 순수 Win32 트레이, 단일 인스턴스 및 저메모리 트림
├── sidecars\
│   └── loci_stage\             # 0-훅 Antigravity 읽기·표시 전용 Live2D·2.5D 퍼펫 & 텔레메트리 사이드카
│       ├── server.py           # 순수 Python HTTP 사이드카 서버 (추론 텍스트 비출력, 읽기 전용 비주얼·감정 서빙)
│       ├── telemetry.py        # transcript 증분 메타데이터 스캐너 & Fail-Closed 할당량 클라이언트
│       ├── assets_resolver.py  # 코어 loci.visuals 읽기 전용 HTTP 어댑터
│       └── web\                # 순수 WebGL2 Cubism 3·4·5, 2.5D 스프링 퍼펫 렌더러 및 다크 HUD
├── persona_studio.pyw          # Persona Studio 무콘솔 더블클릭 실행기 (--tray 지원)
├── seed.py                     # 신규 설치용 예시 L0/L1 시드 스크립트 (멱등)
├── AGENTS.md                   # AI 에이전트 기억 운영 프로토콜
└── tests\
    ├── test_loci.py            # 기억 엔진·검색·격리·건강 진단·MCP·동시성 테스트
    ├── test_personas_sync.py   # SSOT·동적 애드온 격리·핫스왑·부트스트랩·동기화 테스트
    ├── test_studio_system.py   # Windows 자동실행·저메모리 트레이·포트레이트 캐시 해제·외부 동기화 테스트
    └── test_sidecar.py         # 사이드카 프라이버시·Fail-Closed 할당량·실시간 감정·퍼펫 검증 테스트
```

## 핵심 특징

- 외부 패키지 0 코어 런타임: Python 3.11~3.15+ 표준 라이브러리(`sqlite3`, `zlib`, `json`, `argparse`, `tkinter`)만으로 코어, MCP 서버, Persona Studio, Persona Stage 사이드카가 동작합니다. 2.5D 퍼펫 이미지 파츠 추출·다크 QA 시트 생성 시에만 선택적으로 `Pillow`와 `numpy`를 사용합니다.
- 초저용량 저장 구조: `content='', contentless_delete=1` FTS5 역색인 + `zlib` 본문 압축으로 만 건 이상의 기억도 수 MB 이내를 유지합니다.
- 저토큰 4계층 로딩과 경량 MCP: `loci_wakeup` 한 번에 L0 정체성 + L1 핵심 제목 + 최근 라운지 + 방 지도를 약 200~450 토큰으로 로드하며, MCP 도구도 7개(`loci_wakeup`, `loci_recall`, `loci_get`, `loci_remember`, `loci_supersede`, `loci_identity`, `loci_mood`)로 극소화했습니다.
- 페르소나 완전 격리 + 공용 라운지: `shared`와 `persona:<id>`를 DB 쿼리 및 단건 조회 레벨에서 엄격히 격리하며, `wing="lounge"`로 크로스 페르소나 공용 채팅방을 지원합니다.
- 앱 중립 코어 + `addons/` 플러그인 구조: 코어(`loci/`)와 UI(`adapters/persona_studio.py`)에는 특정 외부 앱 로직이 하드코딩되어 있지 않습니다. `addons/<id>/addon.py`를 추가하거나 제거하는 것만으로 Persona Studio의 설정 모달, 동기화 토글, 앱별 프롬프트 탭, 가져오기/핫스왑 UI와 CLI 명령어가 자동 반영됩니다.
- 무재기동 단일 슬롯 핫스왑과 양방향 동기화: 공식 `addons/antigravity` 애드온은 하나의 활성 플러그인 슬롯의 `rules/AGENTS.md`, `assets/logo.png`, `sidecars/loci-stage/`를 원자적으로 유지하며, MCP 서버는 `mtime` 감지로 기본 페르소나를 즉시 전환합니다. Persona Stage나 CLI에서 페르소나를 바꿔도 Persona Studio가 외부 변경을 감지해 미저장 편집을 보호하며 자동 동기화합니다.
- 기본 배포 페르소나 안젤라 2.5D 풀팩 동봉: 처음 실행 시 `personas.example/`에서 안젤라 배포판 페르소나(29파츠 2.5D 다중 표정·포즈 퍼펫 및 4단 모션 아바타 GIF 포함)가 기본 지정되고 중립 `assistant` 템플릿이 함께 준비되어, 설치 직후 페르소나 핫스왑과 Persona Stage 2.5D 퍼펫을 바로 체험할 수 있습니다.
- Studio 비주얼 관리 · 기억 건강 진단 · 저메모리 트레이: `04 비주얼 · 스테이지` 탭에서 Live2D 연결, 2.5D 퍼펫 빌드/삭제, 실시간 감정 상태 확인과 초기화를 한곳에서 처리합니다. 하단 `기억 진단` 모달(Memory Doctor)로 SQLite 무결성, L1 앵커 과밀, wakeup 예산 초과, 방 난립, 중복 서랍을 점검하며, Windows 자동실행(`winreg`)과 순수 Win32 저메모리 트레이 모드(`--tray`, 포트레이트 캐시 해제 + 워킹셋 트림)를 지원합니다.
- 통일된 Voltagent 다크 UI: Windows 11 다크 타이틀바, 커스텀 다크 모달, 앱 전용 아이콘까지 외부 GUI 프레임워크 없이 순수 Tkinter로 일관되게 구성했습니다.

## 사전 요구사항

외부 `pip` 패키지 설치 없이 표준 라이브러리만으로 코어·Studio·MCP·사이드카가 동작합니다.

| 항목 | 요구 버전 / 조건 | 비고 |
| :--- | :--- | :--- |
| Python | `3.11` 이상 (권장 `3.12+`) | `3.12+` 환경에서는 SQLite 3.43+의 `contentless_delete=1` 최적화 자동 활성화 |
| SQLite3 FTS5 | Python 내장 `sqlite3` FTS5 확장 | Windows · macOS 공식 Python 설치본에 기본 포함 |
| Tkinter | `Persona Studio` GUI 실행 시 필요 | Windows 기본 포함 / Ubuntu·Debian은 `sudo apt install python3-tk` |
| Pillow · NumPy (선택) | 2.5D 퍼펫 신규 빌드 · QA 시트 생성 시 필요 | 이미 빌드된 2.5D 퍼펫 실행과 `validate_puppet_bundle` 검증에는 불필요 |
| OS | Windows 10/11, macOS, Linux | Windows는 `persona_studio.pyw` 더블클릭, 자동실행, 순수 Win32 트레이 지원 |
| 호스트 AI 앱 (선택) | Google Antigravity 또는 표준 stdio MCP 클라이언트 | Antigravity 사용 시 `addons/antigravity`로 플러그인·MCP·Persona Stage 원클릭 자동 연동 |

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

- 자동 초기 부트스트랩: 처음 실행 시 `personas/`가 없으면 `personas.example/`의 기본 페르소나(`angela` 기본 지정 + 29파츠 2.5D 퍼펫 + 아바타 GIF + 중립 `assistant` 템플릿)를 자동으로 복사해 준비합니다.
- 페르소나별 아바타 및 비주얼 등록: 좌측 포트레이트 카드에서 GIF·PNG·JPG 아바타를 등록하고, `04 비주얼 · 스테이지` 탭에서 Live2D `.model3.json` 연결, 2.5D 퍼펫 빌드/삭제, 실시간 감정 상태 확인과 초기화를 관리할 수 있습니다.
- Antigravity 원클릭 연동: 상단 `전체 앱 동기화` 또는 좌측 `이 페르소나로 즉시 핫스왑`을 누르면 `~/.gemini/config/plugins/Persona-Studio/` 경로가 자동 감지되어 `plugin.json`, `assets/logo.png`, `rules/AGENTS.md`, `mcp_config.json`, 그리고 `sidecars/loci-stage/sidecar.json`이 한 번에 생성됩니다.
- 글로벌 MCP 충돌 방지: 사용자의 글로벌 `~/.gemini/config/mcp_config.json`에 이미 `method-of-loci` 서버가 수동 등록되어 있으면 중복 생성을 자동으로 건너뜁니다.
- Windows 자동실행과 저메모리 트레이: Persona Studio 상단 자동실행 토글과 트레이 메뉴로 부팅 시 무창 상주, 빠른 페르소나 핫스왑, 기억 건강 진단, 창 복원을 바로 수행할 수 있으며 트레이 전환 시 포트레이트 프레임 캐시를 비워 메모리를 최소화합니다.

## CLI 사용 예시

```powershell
# 설치된 애드온 및 페르소나 목록 확인
py -3 adapters/cli.py persona addons
py -3 adapters/cli.py persona list

# 페르소나 즉시 핫스왑 / 전체 동기화 / 애드온 역수입
py -3 adapters/cli.py persona switch angela
py -3 adapters/cli.py persona switch assistant
py -3 adapters/cli.py persona sync
py -3 adapters/cli.py persona import <addon_id>

# 비주얼 자산 관리 · 2.5D 퍼펫 빌드 · 번들 검증 · 다크 QA 시트 생성
py -3 adapters/cli.py persona visual angela
py -3 adapters/cli.py persona visual angela --validate-puppet
py -3 adapters/cli.py persona visual angela --qa-sheet qa_dark.png
py -3 adapters/cli.py persona visual angela --live2d "C:\Models\Angela\angela.model3.json"

# 실시간 대화 감정 · 포즈 제어 (Persona Stage 즉시 반영)
py -3 adapters/cli.py mood teasing --pose hands_on_hips --ttl 120
py -3 adapters/cli.py mood serious --pose thinking --ttl 120
py -3 adapters/cli.py mood --clear

# L0+L1 초경량 부팅 기억 조회
py -3 adapters/cli.py wakeup

# 기억 저장 및 하이브리드 검색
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
- 유저와 AI 에이전트 공용 2.5D 퍼펫 제작 설명서는 [docs/PUPPET_25D_GUIDE.md](docs/PUPPET_25D_GUIDE.md)를 참고하십시오. 스탠딩 원화 한 장에서 좌표 캘리브레이션, 레이어 분리, 11종 표정·4종 포즈 생성 및 정합, 다크 배경 매팅 검수, `puppet.json` 자동 검증, 타 AI 모델 원샷 제작 프롬프트까지 전 과정을 다룹니다.

## 테스트 실행

```powershell
py -3 -m unittest discover -s tests -v
```

## 최근 업데이트 내역

- 실시간 대화 감정·포즈 연동 엔진, 2.5D 제작 매뉴얼, 배포판 안젤라 2.5D 풀팩 동봉: 코어 `loci/mood.py`, 7번째 MCP 도구 `loci_mood`, CLI `mood`로 추론 텍스트 노출 없이 실시간 표정·포즈를 Persona Stage와 Persona Studio에 스트리밍합니다. 렌더러 히트존·감정 FX 앵커를 임의 캐릭터에 자동 적응시켰으며, 무의존성 `validate_puppet_bundle`, 공용 정합·매팅 헬퍼 및 다크 QA 시트 생성기, [docs/PUPPET_25D_GUIDE.md](docs/PUPPET_25D_GUIDE.md), 그리고 `personas.example/angela/puppet/` 29파츠 번들을 기본 탑재했습니다.
- 초경량 네이티브 Antigravity Persona Stage 사이드카 및 코어 비주얼 SSOT 리팩터링: `loci/visuals.py`와 `loci/puppet.py`가 Live2D 모델 경로(`personas/<id>/meta.json`), 2.5D 다중 표정·포즈 퍼펫 빌드, 단일 핫스왑(`PersonaSyncEngine.switch_persona`)을 중앙 관리하며 Persona Studio의 `04 비주얼 · 스테이지` 탭과 CLI `persona visual`로 모든 자산을 편집합니다. `sidecars/loci_stage/`는 0-훅·사고 독백 비출력 읽기 전용 AUX_PANE 뷰어로서 WebGL2 Cubism 3·4·5, 2.5D 스프링 퍼펫, 원클릭 페르소나 전환, 증분 컨텍스트 압축 게이지, KV 캐시 적중률, Fail-Closed 할당량 바를 제공합니다.
- Windows 자동실행 및 저메모리 시스템 트레이 모드: 외부 패키지 없이 `winreg` HKCU Run 키 등록, 순수 Win32 `Shell_NotifyIconW` 시스템 트레이(빠른 페르소나 핫스왑, 기억 진단, 자동실행 토글, 단일 인스턴스 복원), 최소화·닫기 시 포트레이트 캐시 해제 + `gc.collect()` + 워킹셋 트림, `--tray` 무창 기동을 지원합니다.
- Memory Doctor 기억 건강 진단: 읽기 전용 CLI `doctor` 명령어와 Persona Studio 하단 `기억 진단` 모달을 추가해 SQLite 무결성, 고정/고중요도 L1 앵커 과밀, wakeup 예산 초과, 방 난립, 미태그·중복 서랍을 한눈에 진단하고 개선 힌트를 제공합니다.
- 기본 배포 페르소나 안젤라 및 SSOT 포트레이트 시스템: 원작자 허락을 받아 `personas.example/angela/`를 기본 페르소나로 탑재하고, 지연 로딩 `VoltPortraitCard`, Antigravity 플러그인 로고 자동 연동, Voltagent 다크 모달 및 전용 앱 아이콘(`assets/icon.ico`, `assets/icon.png`)을 통일했습니다.

## 라이선스, 출처 및 보안 주의

- 본 프로젝트는 [MIT License](LICENSE)로 배포됩니다.
- 기본 배포 페르소나 템플릿(`personas.example/angela/prompt.md`)은 원작자의 허락을 받아 포함되었습니다. 출처: https://arca.live/b/characterai/191400379
- Persona Stage 사이드카의 Antigravity 네이티브 `AUX_PANE` 연동과 컨텍스트 압축 · KV 캐시 · Fail-Closed 할당량 HUD 컨셉은 `AGY SUITE`(제작자 `BBsouS`)에서 영감을 받아 Python 표준 라이브러리 기반 0-훅 · 사고 독백 비출력 구조로 독자 구현했습니다. 출처: https://github.com/BBsouS/agy-suite
- `data/palace.db`, `data/persona_mood.json`, `personas/`, `personas.json`, 그리고 공식 애드온을 제외한 `addons/*`는 `.gitignore`로 제외되어 개인 기억, 커스텀 페르소나, 개인 앱 연동 코드가 저장소에 유출되지 않습니다.
- 처음 복제한 사용자는 별도 파일 복사 없이 `persona_studio.pyw`만 실행하면 `personas.example/`에서 자동으로 초기화됩니다.
