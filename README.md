# Method of Loci

외부 의존성 0, 단일 SQLite3 WAL 데이터베이스와 헤드리스 `loci-daemon` 기반의 로컬 장기 기억 궁전, 통합 페르소나 허브, 멀티 앱 HTTP Hub, 호스트 중립 Live2D · 2.5D 퍼펫 스테이지, 그리고 멀티-페르소나 원탁 회의 · 티타임 엔진입니다.

| 항목 | 구성 |
| :--- | :--- |
| 현재 버전 | `v5.0.1` (`PolyForm Noncommercial 1.0.0`) |
| 코어 런타임 | Python 3.11~3.15+ 표준 라이브러리 전용 (`pip` 필수 의존성 0) |
| 저장소 · 검색 | SQLite3 WAL · `zlib` 압축 · FTS5 `trigram` 하이브리드 검색 · `Idempotency-Key` 24h |
| 서버 아키텍처 | 헤드리스 `loci-daemon` 단일 소유 · `8765` 로컬 관리 전용 + `8766` 원격 전용 + stdlib SSE |
| 공식 연동 | [Antigravity](addons/antigravity/README.md) · [PocketRisu / RisuAI](addons/risuai/README.md) · [Spotify MCP](addons/spotify/README.md) · stdio MCP |

![Method of Loci Architecture](docs/assets/architecture.svg)

## 공식 애드온 가이드

Method of Loci의 공식 애드온은 각각 전용 `README.md`를 제공합니다. 설치·설정·보안 고지는 아래 링크에서 바로 확인하십시오.

| 애드온 | 유형 | 핵심 기능 | 상세 가이드 |
| :--- | :--- | :--- | :--- |
| `antigravity` | 공식 내장 | 단일 핫스왑 슬롯, `pointer` 프라이버시 훅, Stage `AUX_PANE`, `persona-council` 스킬, `agy` 텔레메트리 | [addons/antigravity/README.md](addons/antigravity/README.md) |
| `risuai` | 공식 내장 | PocketRisu / RisuAI 양방향 동기화, 2분할 캐시 최적화 주입, OOC 격리함, Plugin v3 번들 | [addons/risuai/README.md](addons/risuai/README.md) |
| `spotify` | 공식 선택형 MCP | Spotify Web API Personal Tier BYO MCP, PKCE `S256`, 검색·재생·플레이리스트 13도구 | [addons/spotify/README.md](addons/spotify/README.md) |

커스텀·비공개 애드온 작성 규약과 `utility_status()` 계약은 [addons/README.md](addons/README.md)를 참고하십시오.

## 핵심 구성

- **헤드리스 `loci-daemon`과 이중 물리 리스너**: `python -m daemon`이 `palace.db` WAL과 `personas/`의 유일 쓰기 소유자이며 `msvcrt.locking` / `fcntl.flock` 배타 락과 `boot_token` 프로브로 단일 인스턴스를 보장합니다. `127.0.0.1:8765`(`hub`)는 관리 및 `/api/v1/*` 전용으로 루프백 `Host` 검증, 프록시 전달 헤더 무조건 `403`, 별도 `admin_token` 3중 잠금을 강제하고, `8766`(`remote`)은 Stage 원격 제어 전용으로 `hub:admin`과 `/api/v1/*`를 마운트하지 않습니다.
- **무상태 아웃바운드 Thin Host Bridge**: Antigravity 사이드카는 인바운드 콜백 포트를 열지 않고 `loci-daemon`의 `/api/v1/bridges/*`로 단방향 등록 · 하트비트 · 명령 롱폴링을 수행합니다. 단조 증가 `epoch` 펜싱, 지터 지수 백오프 재연결, 리스 만료 시 `NullStageHostProvider` fail-closed 강등을 지원합니다.
- **stdlib SSE 이벤트 버스와 UX 6상태**: `GET /api/events`는 `LOCI_SSE_KEEPALIVE_SEC=20` 기본값, 무압축 · `TCP_NODELAY` · 즉시 flush, `BoundedSemaphore` 상한 초과 시 `503` 폴링 강등, EOF/RST 즉시 감지 슬롯 반납, `<epoch>:<seq>` `Last-Event-ID` 및 `event: resync`를 제공합니다. 웹 UI는 `BroadcastChannel` 리더 탭 1개만 스트림을 열고 `daemon_down`, `bridge_disconnected`, `token_expired`, `doze_resume`, `scope_denied`, `sse_degraded_polling` 6상태를 구분합니다.
- **`Idempotency-Key` HTTP Write API**: `POST /api/v1/palace/remember`와 `/api/v1/palace/supersede`는 정규화 본문의 64자 SHA-256 해시와 결과 `drawer_id`를 단일 `BEGIN IMMEDIATE` 트랜잭션에 기록합니다. 동일 키 · 동일 해시는 캐시 응답과 `X-Idempotency-Replayed: true`, 다른 해시는 `409 idempotency_key_conflict`를 반환하며 캐시 TTL 24시간 만료 후에도 기억 서랍 본체는 영구 보존됩니다.
- **Persona Council & 티타임 · 일상 수다**: 최대 4인 병렬 원탁(`mode="council"`, 1~3R)과 최대 5인 저지연 순차 릴레이 티타임(`mode="casual"`)을 지원합니다. `TurnRunner` 프로토콜로 네이티브 `run_workflow`와 정밀 모델 CLI 러너를 하이브리드 라우팅하며, 4단계 장애 격리 · 의장 승계 · 마스킹 JSONL 리플레이 · 옵트인 `inject_memory`를 갖췄습니다.
- **Persona Stage & Persona Studio**: 능력 기반(`runtime.host_capabilities`) 웹 스테이지로 Live2D Cubism 3·4·5, 2.5D 스프링 퍼펫, 감정 스테이지, 포트레이트 4단 폴백과 1+3 · 1+4 스포트라이트 라운지, `agy usage` 5시간/주간 이중 할당량 HUD를 제공합니다. Persona Studio는 데몬 감독자(트레이 종료 시 데몬 유지 / 완전 종료 선택형), `05 버전 · 백업`(SHA-256 번들 · `.locienc` 암호화 백업), `Hub · 격리함` 모달, Memory Doctor, GitHub 업데이트 알림을 통합합니다.

## 미리보기

| Persona Stage 1+3 스포트라이트 원탁 라운지 | 장애 격리 배지 · 이중 할당량 · 회의록 시트 |
| :---: | :---: |
| ![Persona Stage 1+3 Spotlight Council Lounge](docs/assets/council-stage-lounge.png) | ![Council Fault Isolation, Dual Quota, and Minutes Sheet](docs/assets/council-hud-minutes.png) |

| Persona Stage 1:1 라이브 사이드카 | 기본 동봉 안젤라 2.5D 퍼펫 4포즈 · 11표정 팩 |
| :---: | :---: |
| ![Persona Stage Live Sidecar](docs/assets/persona-stage.png) | ![Angela 2.5D Puppet 4 Poses 11 Expressions](docs/assets/angela-puppet-sheet.png) |

<details>
<summary>아키텍처 다이어그램 및 Persona Studio 화면 더 보기</summary>

![Method of Loci v5.0 Persona Council and Casual Pipeline](docs/assets/council-architecture.svg)

![Persona Studio Main](docs/assets/studio-main.png)

| 앱별 애드온 레이어 (`addons/antigravity.md`) | 합성 프롬프트 미리보기 (`AGENTS.md`) |
| :---: | :---: |
| ![Persona Studio Addons](docs/assets/studio-addons.png) | ![Composed Preview](docs/assets/studio-preview.png) |

![Method of Loci CLI Demo](docs/assets/cli-demo.svg)

</details>

## 빠른 시작

### 사전 요구사항

- Python `3.11+` (권장 `3.12+`, SQLite 3.43+ `contentless_delete=1` 자동 활성화)
- `sqlite3` FTS5 · `tkinter` (Ubuntu/Debian은 `sudo apt install python3-tk`)
- 선택 사항: `Pillow` · `numpy`(2.5D 퍼펫 신규 빌드 시), `cryptography`(AES-256-GCM `.locienc` 백업 시), `agy` CLI(정밀 모델 · 이중 할당량 연동 시)

```powershell
# 환경 확인
py -3 -c "import sqlite3, tkinter; print(sqlite3.sqlite_version)"

# Windows 기본 실행 / 무창 트레이 실행 (persona_studio.pyw 더블클릭 가능)
py -3 adapters/persona_studio.py
py -3 adapters/persona_studio.py --tray

# 헤드리스 데몬 단독 실행 (Linux Docker 등 GUI 없는 환경)
python3 -m daemon

# macOS / Linux Studio
python3 adapters/persona_studio.py
```

첫 실행 시 `personas/`가 비어 있으면 `personas.example/`의 기본 4인 2.5D 퍼펫 풀팩(`angela`, `cattleya`, `helena`, `sophia`, 총 137파츠)과 중립 `assistant` 템플릿이 자동 초기화됩니다. Persona Studio에서 `전체 앱 동기화` 또는 핫스왑을 누르면 Antigravity 플러그인과 `sidecars/loci-stage/`가 원자적으로 연동됩니다.

## 원격 노출 보안 기준선

- `loci-daemon`과 `127.0.0.1:8765` 관리 리스너의 공용 인터넷 직접 노출과 공유기 단순 포트포워딩은 지원하지 않습니다.
- 원격 접속은 Zero Trust 터널(Cloudflare Tunnel + 브라우저/PWA용 Google Access + 네이티브 앱용 Access `Service Auth` Service Token) 또는 사설망 TLS를 기준선으로 삼습니다.
- `8766` 원격 리스너 기본 허용 스코프는 `stage:read`, `persona:switch`, `persona:model`, `chat:create`(`allow_new_chat` 교집합)로 제한하며 `palace:read`, `palace:write`, `hub:admin`, `bridge:register`는 개방하지 않습니다.
- Service Token 등 페어링 자격 증명은 앱 바이너리에 하드코딩하지 않고 기기 보안 저장소(Android Keystore + Tink/DataStore 등)에 1회 페어링 저장합니다.

## 주요 CLI 및 MCP 등록

```powershell
# 페르소나 · 원탁 · 티타임
py -3 adapters/cli.py persona list
py -3 adapters/cli.py persona switch angela
py -3 adapters/cli.py persona save cattleya --specialty "QA·테스트·UX" --council-model pro --council-effort auto
py -3 adapters/cli.py council "아키텍처 리팩토링 우선순위" --personas angela,cattleya,helena,sophia --rounds 2
py -3 adapters/cli.py council "오늘 점심 뭐 먹을까?" --mode casual --max-speakers 3

# 원격 게이트웨이 · 실시간 감정 · 기억 조회/진단
py -3 adapters/cli.py remote --enable --host 127.0.0.1 --port 8766
py -3 adapters/cli.py mood teasing --pose hands_on_hips --ttl 120
py -3 adapters/cli.py wakeup
py -3 adapters/cli.py recall "아키텍처"
py -3 adapters/cli.py doctor
```

<details>
<summary>수동 stdio MCP 등록 예시 (Claude Desktop, Cursor, Codex 등)</summary>

Antigravity 동기화 시 `Persona-Studio/mcp_config.json`이 자동 생성됩니다. 타 MCP 클라이언트에 직접 등록할 때는 아래 구성을 사용합니다. `source_app`은 `--source-app` > `LOCI_SOURCE_APP` > `initialize` `clientInfo.name` > `unknown` 순으로 자동 판별합니다.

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

</details>

## 아키텍처와 훅 · 프라이버시 경계

Layer 1(`loci/`)과 Layer 2(`daemon/`, `adapters/`, `sidecars/`, `workflows/`)는 `addons/*`를 정적 import하지 않으며(`legacy_addon_import_allowlist = set()`), AST 계약 테스트로 상시 검증합니다.

```text
MethodOfLoci\
├── loci\               # Layer 1 무의존성 코어 커널 (WAL DB, 검색, 계약, 원탁·티타임, Sync Ledger, hub_auth)
├── daemon\             # Layer 2 헤드리스 단일 소유 런타임 (배타 락, 이중 리스너, env 주입, Win32/GUI 0)
├── sidecars\           # Layer 2 호스트 중립 Persona Stage, HubRouter, Thin Host Bridge, stdlib SSE
├── adapters\           # Layer 2 CLI, stdio MCP(8도구), Persona Studio 감독자, Win32 트레이
├── workflows\          # Layer 2 run_workflow / TurnRunner 하이브리드 오케스트레이터
├── addons\             # Layer 3 외부 앱 애드온 (공식 antigravity, risuai, spotify MCP / 개인 애드온은 git 제외)
├── personas.example\   # 공개 배포용 기본 4인 2.5D 퍼펫 풀팩 및 중립 assistant 템플릿
├── docs\               # 아키텍처 헌법, 프롬프트 규격, 2.5D 퍼펫 가이드, 미리보기 에셋
└── tests\              # AST 경계, P0 보안 매트릭스, 데몬·브리지·멱등·SSE·RisuAI 회귀 테스트
```

| 훅 / 경계 | 동작 원칙 |
| :--- | :--- |
| `PreInvocation` (`loci-persona-switch-guard`) | 기본 `slot_mode="pointer"` 환경에서 1:1 대화에만 활성 페르소나 본문을 주입하고, `[LOCI_PERSONA_OVERRIDE]` 위임 · 원탁 세션에서는 침묵합니다. 오류 시 fail-open `{}` 반환 |
| `PreToolUse` (`loci-privacy-guard`) | 타 페르소나의 `prompt.md`, `addons/*.md`, `versions/`, 타 대화 `transcript.jsonl`, `.locienc` 열람을 차단하고 2등급 쉘 우회 시도는 메타데이터 감사 로그(`data/privacy_audit.jsonl`)에 기록 |
| 비노출 원칙 | AI 내부 사고 독백(`thinking`), 대화 원문, 프롬프트 본문 문장은 로그와 텔레메트리에 기록하지 않습니다. 사이드카 자체는 0-훅 · 읽기 전용 구조입니다 |

## 문서 및 테스트

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — v5 계층 헌법, `loci-daemon` 이중 리스너, Thin Host Bridge, `Idempotency-Key`, SSE 및 원격 노출 보안 기준선
- [docs/PERSONA_PROMPT_SPEC.md](docs/PERSONA_PROMPT_SPEC.md) — 프롬프트 1a 규격, 불변 번들 버전 관리, 롤백, 2단 프라이버시 격리
- [docs/PUPPET_25D_GUIDE.md](docs/PUPPET_25D_GUIDE.md) — 스탠딩 원화 기반 2.5D 스프링 퍼펫 제작 · 검증 가이드
- [addons/README.md](addons/README.md) — 커스텀 애드온 · `TurnRunner` · `StageHostProvider` · 공식 애드온 README 필수 규약
- [addons/antigravity/README.md](addons/antigravity/README.md) — Antigravity 단일 핫스왑 슬롯 · 훅 · 자동 번들링 가이드
- [addons/risuai/README.md](addons/risuai/README.md) — PocketRisu / RisuAI Windows 네이티브 설정 · 보안 고지 · Docker 가이드
- [addons/spotify/README.md](addons/spotify/README.md) — Spotify Web API Personal Tier 공식 선택형 BYO MCP 애드온 등록 · PKCE 로그인 · 오류 대응 가이드

```powershell
py -3 -m unittest discover -s tests -p "test_*.py"
```

## 릴리스 요약

<details>
<summary>v2.0 ~ v5.0.1 주요 마일스톤 펼쳐 보기</summary>

| 버전 | 핵심 변경 |
| :--- | :--- |
| `v5.0.1` | SSE TCP 반닫힘 EOF/RST 즉시 감지(`select` + `MSG_PEEK`)로 유휴 세마포어 슬롯 누수 수정 |
| `v5.0.0` | `antigravity_slot`, `agy_conv_ids`, `card_exporter.py`, `sidecars/loci_stage/telemetry.py`, `--no-daemon`, 인프로세스 허브 폴백, `dune_ai` WAL 직접 접근 일괄 제거 |
| `v4.10.0` | stdlib SSE 이벤트 버스(`GET /api/events`), `BroadcastChannel` 탭 공유, AdGuard WFP 버퍼링 오픈 타임아웃 폴백, UX 6상태, `dune_ai` Read-Only 유예 |
| `v4.9.0` | 무상태 아웃바운드 Thin Host Bridge(`epoch` 펜싱, 지터 지수 백오프, `NullStageHostProvider` 강등), `Idempotency-Key` HTTP API(64자 SHA-256, `409`, TTL 24h) |
| `v4.8.0`~`4.8.1` | 헤드리스 `loci-daemon` 단일 소유 전환, 이중 물리 리스너(`8765`/`8766`), `persona:model` API, Studio 이중 종료 UX, 사이드카 선기동 자동 양보 |
| `v4.7.7` | Default-Deny `SCOPE_ROUTE_RULES`, `hub` Stage 라우트 403 차단, 공백 `auth_token` fail-closed, `hub:admin` 3중 잠금, `trusted_proxies` 격리 |
| `v4.7.0`~`4.7.6` | BM25 단조 포화 수정, RisuAI v2.6.1 오프라인 캐시 격리·2분할 토큰 예산·와이어 해시 진단, 5인 티파티 분리, `lounge/dev` 채널 분리, Memory Doctor SSOT 통일 |
| `v4.0`~`4.6` | 3계층 아키텍처 헌법, Local HTTP Hub v1, Sync Ledger + OOC 격리함, `PreToolUse` 프라이버시 격리, 번들 버전 관리·`.locienc` 암호화 백업, 업데이트 알림 |
| `v2.0`~`3.0` | Persona Council 원탁·티타임 엔진, 4인 2.5D 퍼펫 풀팩, `agy usage` 이중 할당량 HUD, `loci_mood` 실시간 감정 연동, Win32 저메모리 트레이 |

전체 커밋 이력과 상세 노트는 [GitHub Releases / Tags](https://github.com/sinanzoo2nd/MethodOfLoci/tags)에서 확인할 수 있습니다.

</details>

## 라이선스, 출처 및 보안

- 본 프로젝트 소스 코드는 [PolyForm Noncommercial License 1.0.0](LICENSE) (`PolyForm-Noncommercial-1.0.0`)으로 배포됩니다. 비상업적 이용 · 수정 · 재배포는 자유로우며 상업적 이용은 금지됩니다. `v4.5.0` 이하 커밋에는 당시의 MIT License가 적용됩니다.
- 필수 저작권 고지([NOTICE](NOTICE)): `Required Notice: Copyright (c) 2026 OVPhey (https://github.com/sinanzoo2nd/MethodOfLoci)`
- 기본 배포 페르소나 및 파생 에셋의 개별 라이선스는 소스 코드 라이선스와 별개입니다.
  - 안젤라(`personas.example/angela/`, `assets/angela_live2d_target.png`): 원작자 허락 포함 — https://arca.live/b/characterai/191400379
  - 카틀레아(`personas.example/cattleya/`, `assets/cattleya_live2d_target.png`): 원작자 허락 포함, `CC BY-NC 4.0` — https://arca.live/b/characterai/188703886
  - 헬레나(`personas.example/helena/`, `assets/helena_live2d_target.png`): 원작자 허락 포함, `CC BY-NC-SA 4.0` — https://arca.live/b/characterai/189109290
  - 소피아(`personas.example/sophia/`, `assets/sophia_live2d_target.png`): `WTFPL`
- Persona Stage `AUX_PANE` 연동 및 Fail-Closed 할당량 HUD 컨셉은 `AGY SUITE`(제작자 `BBsouS`)에서 영감을 받아 독자 구현했습니다: https://github.com/BBsouS/agy-suite
- `data/palace.db`, `data/local_hub.json`, `data/remote_gateway.json`, `data/loci_daemon.lock`, `data/loci_daemon.pid.json`, `data/persona_mood.json`, `data/council_state.json`, `data/casual_sessions.json`, `data/council_replays/`, `data/model_catalog_cache/`, `data/privacy_audit.jsonl`, `*.locienc`, `personas/`, `personas.json`, 그리고 공식 애드온(`addons/antigravity/`, `addons/risuai/`, `addons/spotify/` — 단 `addons/spotify/*.local.json` 제외)을 제외한 `addons/*`는 `.gitignore`로 격리되어 저장소에 포함되지 않습니다.
