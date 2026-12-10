# Method of Loci

외부 의존성 0, 단일 SQLite3 WAL 데이터베이스 기반의 초경량 로컬 장기 기억 및 통합 페르소나 허브입니다.
`MemPalace`의 공간 계층(Wing / Room / Hall / Drawer), 4단계 토큰 절약 로딩(L0~L3), 시간축 사실 갱신(Supersession) 아이디어를 채택하되, 무거운 벡터 DB와 로컬 임베딩 모델을 제거하고 한국어 하이브리드 검색, 페르소나별 엄격한 스코프 격리, 그리고 **플러그인(`addons/`) 기반 다중 AI 앱 동기화 허브**를 구현했습니다.

![Method of Loci Architecture](docs/assets/architecture.jpg)

## 미리보기

### Persona Studio — 기본 정보 · 스코프 · 즉시 핫스왑
![Persona Studio Main](docs/assets/studio-main.png)

| 앱별 애드온 레이어 (`addons/antigravity.md`) | 합성 프롬프트 미리보기 (`AGENTS.md`) |
| :---: | :---: |
| ![Persona Studio Addons](docs/assets/studio-addons.png) | ![Composed Preview](docs/assets/studio-preview.png) |

## 아키텍처

```text
MethodOfLoci\
├── data\palace.db              # 단일 SQLite3 WAL DB (FTS5 trigram + zlib 압축 본문, git 제외)
├── personas\                   # 개인 페르소나 SSOT (git 제외)
│   ├── config.json             # default_persona 및 설치된 애드온별 엔드포인트 설정
│   └── <id>\
│       ├── meta.json           # 표시명, 별칭, L0 요약, targets, addon_meta
│       ├── prompt.md           # 모든 앱 공통 코어 프롬프트
│       └── addons\             # 앱별 추가 지침 (<addon_id>.md)
├── personas.example\           # 공개 배포용 범용 페르소나 템플릿
├── addons\                     # 외부 앱 연동 애드온 디렉토리 (자동 탐색)
│   ├── README.md               # 커스텀 애드온 제작 가이드 (Git 추적)
│   ├── antigravity\            # 공식 내장 Antigravity 단일 슬롯 핫스왑 애드온 (Git 추적)
│   │   └── addon.py
│   └── <custom_app>\           # 개인 커스텀 애드온 (.gitignore로 자동 제외)
│       └── addon.py
├── loci\
│   ├── __init__.py             # 퍼사드 export
│   ├── addons.py               # AddonPlugin 베이스 계약, FieldSpec, 동적 애드온 로더
│   ├── registry.py             # 앱 중립 SSOT PersonaStore, mtime 핫 리로드 레지스트리
│   ├── storage.py              # SQLite3 WAL, 스키마, zlib 압축, contentless FTS5
│   ├── search.py               # FTS5 trigram + 단문 LIKE + 본문 폴백 하이브리드 검색
│   ├── palace.py               # L0~L3 계층 조립, remember, supersede, lounge
│   └── sync.py                 # loci_db + 설치된 addons/ 통합 동기화 오케스트레이터
├── adapters\
│   ├── cli.py                  # 터미널 CLI 진입점 (기억 + 페르소나 + 애드온 관리)
│   ├── mcp_server.py           # 무의존성 JSON-RPC 2.0 stdio MCP 서버 (툴 6개)
│   └── persona_studio.py       # 무의존성 Tkinter 페르소나 스튜디오 (설치된 애드온 동적 렌더링)
├── persona_studio.pyw          # Persona Studio 무콘솔 더블클릭 실행기
├── seed.py                     # 신규 설치용 예시 L0/L1 시드 스크립트 (멱등)
├── AGENTS.md                   # AI 에이전트 기억 운영 프로토콜
└── tests\
    ├── test_loci.py            # 기억 엔진·검색·격리·MCP·동시성 테스트
    └── test_personas_sync.py   # SSOT·동적 애드온 격리·핫스왑·동기화 테스트
```

## 핵심 특징
- **외부 패키지 0**: Python 3.11~3.15+ 표준 라이브러리(`sqlite3`, `zlib`, `json`, `argparse`, `tkinter`)만 사용.
- **초저용량**: `content='', contentless_delete=1` FTS5 역색인 + `zlib` 본문 압축으로 만 건 이상의 기억도 수 MB 이내 유지.
- **PRO 티어 토큰 절약**: `loci_wakeup` 한 번에 L0 정체성 + L1 핵심 제목 + 최근 라운지 + 방 지도를 약 200~450 토큰으로 로드하며, MCP 툴도 6개로 극소화.
- **페르소나 완전 격리 + 공용 라운지**: `shared`와 `persona:<id>`를 DB 쿼리 및 단건 조회 레벨에서 엄격히 격리하며, `wing="lounge"`로 크로스 페르소나 공용 채팅방을 지원.
- **앱 중립 코어 + `addons/` 플러그인 구조**: 코어(`loci/`)와 UI(`adapters/persona_studio.py`)에는 특정 외부 앱 로직이 하드코딩되어 있지 않습니다. `addons/<id>/addon.py`를 추가하거나 제거하는 것만으로 Persona Studio의 설정 모달, 동기화 토글, 앱별 프롬프트 탭, 가져오기/핫스왑 UI와 CLI 명령어가 자동 반영됩니다.
- **무재기동 단일 슬롯 핫스왑**: 공식 `addons/antigravity` 애드온은 하나의 활성 플러그인 슬롯의 `rules/AGENTS.md`만 원자적으로 교체하고, MCP 서버는 `mtime` 감지로 기본 페르소나를 즉시 전환하므로 앱 재실행 없이 페르소나를 바꿀 수 있습니다.

## 사전 요구사항

외부 `pip` 패키지 설치 없이 표준 라이브러리만으로 동작합니다.

| 항목 | 요구 버전 / 조건 | 비고 |
| :--- | :--- | :--- |
| **Python** | `3.11` 이상 (권장 `3.12+`) | `3.12+` 환경에서는 SQLite 3.43+의 `contentless_delete=1` 최적화 자동 활성화 |
| **SQLite3 FTS5** | Python 내장 `sqlite3` FTS5 확장 | Windows · macOS 공식 Python 설치본에 기본 포함 |
| **Tkinter** | `Persona Studio` GUI 실행 시 필요 | Windows 기본 포함 / Ubuntu·Debian은 `sudo apt install python3-tk` |
| **OS** | Windows 10/11, macOS, Linux | Windows는 `persona_studio.pyw` 더블클릭 실행 및 `py -3` 지원 |
| **호스트 AI 앱 (선택)** | Google Antigravity 또는 표준 stdio MCP 클라이언트 | Antigravity 사용 시 `addons/antigravity`로 플러그인·MCP 원클릭 자동 연동 |

> **환경 확인 한 줄 테스트**
> ```powershell
> py -3 -c "import sqlite3, tkinter; print(sqlite3.sqlite_version)"
> ```

## 1. 빠른 시작 (원클릭 자동 연동)

저장소를 복제한 뒤 탐색기에서 `persona_studio.pyw`를 더블클릭하거나 터미널에서 실행합니다.

```powershell
# Windows
py -3 adapters/persona_studio.py

# macOS / Linux
python3 adapters/persona_studio.py
```

1. **자동 초기 부트스트랩**: 처음 실행 시 `personas/`가 없으면 `personas.example/`의 기본 페르소나(`angela` 기본 지정 + 중립 `assistant` 템플릿)를 자동으로 복사해 준비합니다.
2. **Antigravity 원클릭 연동**: 상단 `전체 앱 동기화` 또는 좌측 `⚡ 이 페르소나로 즉시 핫스왑`을 누르면 `~/.gemini/config/plugins/Persona-Studio/` 경로가 자동 감지되어 `plugin.json`, `rules/AGENTS.md`, 그리고 `mcp_config.json`이 한 번에 생성됩니다.
3. **글로벌 MCP 충돌 방지**: 사용자의 글로벌 `~/.gemini/config/mcp_config.json`에 이미 `method-of-loci` 서버가 수동 등록되어 있으면 중복 생성을 자동으로 건너뜁니다.
4. **무재기동 핫스왑**: 페르소나를 편집하거나 다른 페르소나로 전환하면 `Persona-Studio` 단일 슬롯과 MCP 기본 스코프가 즉시 갱신되어 앱 재실행 없이 다음 턴부터 적용됩니다.

## 2. CLI 사용 예시

```powershell
# 설치된 애드온 및 페르소나 목록 확인
py -3 adapters/cli.py persona addons
py -3 adapters/cli.py persona list

# 페르소나 즉시 핫스왑 / 전체 동기화 / 애드온 역수입
py -3 adapters/cli.py persona switch assistant
py -3 adapters/cli.py persona sync
py -3 adapters/cli.py persona import <addon_id>

# L0+L1 초경량 부팅 기억 조회
py -3 adapters/cli.py wakeup

# 기억 저장 및 하이브리드 검색
py -3 adapters/cli.py remember -t "기억 궁전 첫 가동" -b "외장 해마 구축 완료." --wing private --room episodes --hall episode -i 4
py -3 adapters/cli.py recall "아키텍처"

# DB 용량 확인 및 정리
py -3 adapters/cli.py stats
py -3 adapters/cli.py compact
```

![Method of Loci CLI Demo](docs/assets/cli-demo.svg)

## 3. Antigravity 수동 MCP 등록 (선택 사항)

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

## 4. 커스텀 애드온 추가

외부 앱 연동 방법은 [addons/README.md](addons/README.md)를 참고하십시오. `addons/<my_app>/addon.py`를 추가하면 즉시 인식되며, `.gitignore`에 의해 개인 애드온은 공개 저장소에 섞이지 않습니다.

## 5. 테스트 실행

```powershell
py -3 -m unittest discover -s tests -v
```

## 6. 라이선스, 출처 및 보안 주의

- 본 프로젝트는 [MIT License](LICENSE)로 배포됩니다.
- 기본 배포 페르소나 템플릿(`personas.example/angela/prompt.md`)은 원작자의 허락을 받아 포함되었습니다. 출처: https://arca.live/b/characterai/191400379
- `data/palace.db`, `personas/`, `personas.json`, 그리고 공식 애드온을 제외한 `addons/*`는 `.gitignore`로 제외되어 개인 기억, 커스텀 페르소나, 개인 앱 연동 코드가 저장소에 유출되지 않습니다.
- 처음 복제한 사용자는 별도 파일 복사 없이 `persona_studio.pyw`만 실행하면 `personas.example/`에서 자동으로 초기화됩니다.
