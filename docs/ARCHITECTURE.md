# Method of Loci v4 Architecture Constitution

이 문서는 Method of Loci의 보편적 멀티 앱 확장 아키텍처와 포켓리스 연동 규격을 정의하는 공식 헌법입니다.

## Core Philosophy

- 단일 진실 원천: 페르소나 정의와 장기 기억은 Method of Loci가 소유하며 외부 앱은 애드온을 통해 연동합니다.
- 기억 유실 제로와 오염 제로: 기억의 궁전에서 불러온 페르소나가 나눈 대화는 반드시 기록하되, 일반 역할극 세계관 서사가 동료 본체 기억에 섞이지 않도록 물리적으로 분리합니다.
- 상속 대신 프로토콜 조합: 외부 앱과 실행 엔진은 거대한 베이스 클래스 상속 대신 Python typing.Protocol 기반 능력 조합으로 연결합니다.
- 무의존성 순수 파이썬 코어: 핵심 커널과 기본 서버는 Python 표준 라이브러리만으로 동작하며 외부 패키지 의존을 강제하지 않습니다.
- 하위 호환과 비파괴적 점진 전환: 기존 Antigravity 통합, Persona Stage 사이드카, CLI, MCP, 단위 테스트를 깨뜨리지 않으면서 단계적으로 경계를 분리합니다.

## Three-Layer Dependency Topology

```text
+----------------------------------------------------------------------+
| Layer 3: App Addons (addons/*)                                       |
|   addons/antigravity/  addons/dune_ai/  addons/risuai/ (Phase 3)     |
|   - 앱 전용 동기화, 훅, 실행기 구현, 호스트 텔레메트리 구현          |
+----------------------------------+-----------------------------------+
                                   | implements Protocols
                                   v
+----------------------------------------------------------------------+
| Layer 2: Feature Modules & Interfaces                                |
|   loci/council.py  sidecars/loci_stage/  adapters/*  workflows/*     |
|   - 원탁 및 티타임 오케스트레이션, Stage/Hub HTTP, MCP, CLI, Studio  |
+----------------------------------+-----------------------------------+
                                   | depends on
                                   v
+----------------------------------------------------------------------+
| Layer 1: Core Kernel (loci/*)                                        |
|   storage.py  palace.py  search.py  registry.py  mood.py             |
|   visuals.py  puppet.py  remote.py  addons.py  contracts.py  sync.py |
+----------------------------------------------------------------------+
```

### Strict Dependency Boundary Rules

- Layer 1 코어 모듈은 addons 패키지나 sidecars 패키지를 직접 import할 수 없습니다.
- Layer 2 기능 모듈과 adapters 및 workflows 역시 특정 외부 앱의 CLI나 RPC 프로토콜에 직접 결합하지 않고 loci/contracts.py에 정의된 Protocol 인터페이스를 통해 주입받아 동작합니다.
- 외부 앱 전용 바이너리 탐색, 플래그 조립, 호스트 환경 변수 파싱, 전용 텔레메트리는 반드시 해당 앱의 addons 디렉터리 내부에만 위치합니다.
- 예외적으로 기존 호환성을 유지하기 위한 레거시 재노출 심볼은 얇은 어댑터 파사드로만 남기며 핵심 로직의 소유권은 애드온에 둡니다.
- 공식 WAL 인프로세스 예외(일몰 진행 중): 개인용 addons/dune_ai 브리지의 palace.db 및 personas 디렉터리 직접 접근 예외는 마일스톤 게이트에 따라 단계적으로 종료합니다. v4.9.0에서 Idempotency-Key HTTP API를 도입하고, v4.10.0에서 직접 WAL 쓰기를 Read-Only 유예 모드로 강등(쓰기는 HTTP API 전용)하며, v5.0.0에서 직접 접근 예외를 일괄 제거합니다.

### v4.x Compatibility and v5.0.0 Sunset Policy

- 비파괴 이중 지원: v4.x 기간 동안 스냅샷 키 host_slot과 antigravity_slot, 세션 저장 키 session_ids와 agy_conv_ids, 모델 캐시 마이그레이션은 신·구 양방향 호환을 유지합니다.
- 레거시 파사드 유예: 폐지된 addons/risuai/card_exporter.py와 호환 심볼 sidecars/loci_stage/telemetry.py는 v4.x에서 DeprecationWarning 스텁으로 유지하고 파괴적 제거는 v5.0.0에서 일괄 수행합니다.
- 데몬 전환 유예(v4.8 + 2 규칙): 레거시 8765/8766 별칭과 Studio `--no-daemon` 롤백 플래그는 v4.10.0을 마지막 유예 마이너로 유지한 뒤 v5.0.0에서 일괄 제거합니다.
- 환경변수 충돌 우선순위: Stage 서버 설정은 명시적 CLI 인자, 호스트 런타임 주입 변수, 중립 환경변수 LOCI_STAGE 계열, 코드 기본값 순서의 B안 절충형으로 해석합니다. 호스트 주입 변수와 중립 변수가 서로 다른 값으로 동시 감지되면 호스트 세션을 일관 적용하고 토큰을 마스킹한 경고 로그를 남깁니다.
- 기억 출처 source_app 판별 계약: Layer 1 저장소의 미지정 기본값은 unknown으로 중립화하며 기존 palace.db에 이미 기록된 과거 행은 소급 수정하지 않습니다. MCP 서버는 CLI 플래그, LOCI_SOURCE_APP 환경변수, 정규화 및 제네릭 SDK 필터를 거친 initialize clientInfo.name, unknown 순으로 세션 단위에 바인딩합니다.

## Protocol Contracts

loci/contracts.py는 모든 기능 모듈과 앱 애드온 사이의 공식 계약을 정의합니다.

### TurnRunner Protocol

- 역할: 원탁 회의와 티타임 일상 수다에서 단일 페르소나 턴을 비동기로 실행하는 추상 계약입니다.
- 핵심 메서드: run_turn_async, discover_models, resolve_executable, runner_id 속성.
- 표준 반환 구조: conversation_id, structured_output, response, usage, duration_seconds.
- 표준 예외 규격: TurnExecutionError 계열 예외에 category, retryable, raw_output 속성을 노출해 오케스트레이터가 재시도 및 불참 처리를 앱 중립적으로 수행합니다.
- 기본 구현체: addons/antigravity/runner.py의 AgyTurnRunner.

### StageHostProvider Protocol

- 역할: Persona Stage 서버가 호스트 앱의 선택적 기능인 텔레메트리, 할당량, 대화 목록, 슬롯 동기화 상태, 프리로드 스크립트를 조회하는 능력 기반 계약입니다.
- 핵심 메서드: host_id, capabilities, scan_telemetry, fetch_quota, list_conversations, create_conversation, inspect_slot_status, load_preload_js.
- 폴백 원칙: Antigravity 외의 독립 실행 환경이나 다른 앱 호스트에서는 NullStageHostProvider를 주입해 예외 없이 fail-closed 기본 응답을 반환합니다.
- 기본 구현체: addons/antigravity/stage_host.py의 AntigravityStageHostProvider.

### AddonPlugin Contract

- 역할: addons/<id>/addon.py에서 자동 탐색되는 앱 연동 플러그인 계약입니다.
- 기능: 전역 설정 필드, 페르소나별 메타 필드, 프롬프트 합성, 단방향 또는 양방향 동기화, 선택적 가져오기.

## Storage Integrity and SQLite WAL Serialization

- 저장 엔진: loci/storage.py의 PalaceStorage는 SQLite WAL 모드, foreign_keys ON, contentless FTS5 trigram 색인을 사용합니다.
- 동시 쓰기 직렬화: 여러 스레드와 다중 프로세스가 동시에 palace.db에 쓸 때 SQLITE_BUSY 또는 SQLITE_LOCKED가 발생하지 않도록 프로세스 내 쓰기 락과 BEGIN IMMEDIATE 트랜잭션, 그리고 지수 백오프와 지터가 포함된 일시 잠금 재시도 가드를 적용합니다.
- 읽기 경로 분리: 읽기 조회는 WAL 스냅샷 격리를 활용해 쓰기 락을 블로킹하지 않으며, 쓰기 트랜잭션은 짧고 원자적으로 유지합니다.

## Local HTTP Hub Specification

Phase 2에서 기존 sidecars/loci_stage/server.py를 단일 로컬 HTTP Hub로 승격해 모든 외부 앱 애드온이 하나의 프로세스와 포트를 공유하게 합니다.

### Binding and Security Model

- 고정 루프백 바인딩: Windows Node 17 이상 환경의 localhost IPv6 지연을 피하기 위해 127.0.0.1 고정 바인딩을 표준으로 삼습니다.
- 주 방어선: Host 헤더 127.0.0.1 고정 검증과 로컬 영구 Bearer 토큰 인증을 필수 적용합니다.
- Origin 검증 규칙: RisuAI Plugin API v3가 allow-same-origin 없는 srcdoc iframe에서 동작하며 포켓리스 Node 호스트를 경유할 때 Origin 헤더가 비거나 null로 올 수 있으므로, Origin이 비어 있거나 명시적 로컬 출처일 때만 허용하고 외부 웹 Origin은 즉시 거부합니다.
- 라우터 예외 격리: /api/v1/palace/* 및 애드온 라우트에서 발생한 예외가 Stage UI 렌더링이나 헬스체크를 중단시키지 않도록 라우트 단위로 격리합니다.
- 페어링 UX: 원클릭 토큰 복사 및 헬스체크 진단 API를 제공해 토큰 불일치, Origin 거부, Windows AdGuard WFP 가로채기 원인을 즉시 안내합니다.

### Planned Hub API Surface

- GET /api/v1/health: 허브 상태, 스키마 버전, 진단 코드 반환.
- GET /api/v1/personas: Persona Studio 현재 활성 default_persona 및 등록 동료 목록 실시간 반환.
- POST /api/v1/palace/context: 스튜디오 활성 추종 또는 고정 동료의 최신 SSOT 프롬프트, 전환 경계 마커, 섹션 보장 wakeup, 원본 채팅 쿼리 기반 recall 결과를 단일 페이로드로 동적 조립.
- POST /api/v1/palace/wakeup: 지정 동료의 L0 정체성과 섹션별 보장 예산 기반 L1 라운지·개인 기억·앵커 로드.
- POST /api/v1/palace/recall: 하이브리드 검색으로 관련 기억 스니펫 조회.
- POST /api/v1/palace/turn/stage: 현재 턴의 모드와 확정 페르소나 ID 스탬프 등록.
- POST /api/v1/palace/turn/commit: N-1 확정 턴의 멱등 저장, 수정 supersede, 격리함 라우팅 수행.
- GET and POST /api/v1/palace/quarantine: 격리함 항목 목록 조회, 승인 승격, 폐기 처리.
- POST /api/v1/mood: 실시간 표정과 포즈 동기화.
- 영구 자동 호스팅: v4.8.0부터 헤드리스 `loci-daemon`(`python -m daemon`)이 `palace.db` SQLite WAL과 `personas/`의 유일 쓰기 소유자이자 `127.0.0.1:8765`(로컬 관리 전용 `hub`) 및 `8766`(원격 전용 `remote`) 이중 물리 리스너의 단일 소유자입니다. Windows `msvcrt.locking`/POSIX `fcntl.flock` 배타 락과 `boot_token` 프로브로 단일 인스턴스를 보장하며, Antigravity 사이드카는 데몬 락 감지 시 포트를 양보(`standby`)합니다.

### Remote Exposure Security Baseline (v4.9.0)

- 직접 공용 노출 금지: `loci-daemon`과 `127.0.0.1:8765` 관리 리스너를 공용 인터넷에 직접 바인딩하거나 노출할 수 없습니다.
- 단순 포트포워딩 미지원: 공유기 raw port forwarding 기반 외부 공개는 공식 지원 범위에서 제외합니다.
- 표준 원격 노출 경로: Zero Trust 터널(Cloudflare Tunnel + 브라우저/PWA용 Google Access + 네이티브 앱용 Access `Service Auth` Service Token) 또는 사설망 TLS를 기준선으로 삼습니다. Service Token 등 페어링 자격 증명은 앱 바이너리에 하드코딩하지 않고 기기 보안 저장소(예: Android Keystore+Tink/DataStore)에 1회 페어링 저장합니다.
- 이중 물리 리스너 격리: `8765` 관리 리스너는 일반 Stage 라우트를 `403 hub_route_not_allowed`로 차단하고, `hub:admin` 라우트는 루프백 `Host` 검증·모든 프록시 전달 헤더(`Forwarded`, `X-Forwarded-*`, `CF-Connecting-IP` 등) 무조건 `403 proxy_header_rejected`·별도 `admin_token`(`loci_admin_*`) 3중 잠금을 강제합니다. `8766` 원격 리스너는 `/api/v1/*`와 `hub:admin`을 마운트하지 않으며(`403 local_hub_only`), `trusted_proxies`에 명시된 피어에서만 전달 IP 헤더를 신뢰합니다.
- 원격 1차 스코프 경계: 원격 클라이언트 기본 허용 범위는 `stage:read`, `persona:switch`, `persona:model`(`council_model`/`council_effort` 부분 갱신 전용), `chat:create`(`allow_new_chat` 교집합)로 제한하며 `palace:read`, `palace:write`, `hub:admin`, `bridge:register`는 절대 개방하지 않습니다.

### Thin Host Bridge Outbound Protocol (v4.9.0)

- 무상태 아웃바운드 전용: Antigravity 사이드카 등 호스트 통합은 인바운드 콜백 포트를 열지 않고 `loci-daemon` 허브 리스너(`/api/v1/bridges/*`, `bridge:register` 스코프, `remote` 리스너 차단)로만 단방향 등록(`register`)·하트비트 리스 갱신(`heartbeat`)·명령 롱폴링(`commands/poll`)·결과 회신(`commands/result`)·해제(`unregister`)를 수행합니다. 향후 원격 Linux Docker 데몬(`LOCI_DAEMON_URL`)과도 동일 프로토콜로 동작합니다.
- `epoch` 펜싱 토큰: 재등록 시 단조 증가 `epoch`를 발급하고, 이전 `bridge_id`/`epoch`의 지연 하트비트·폴·결과 회신은 모두 `409 stale_epoch`로 폐기합니다.
- 백오프 재연결 및 fail-closed 강등: 호스트가 데몬보다 먼저 기동되면 지터가 적용된 지수 백오프로 재연결을 시도하며, 활성 리스가 없거나 만료되면 데몬의 `RemoteBridgeStageHostProvider`는 예외 없이 `NullStageHostProvider`로 즉시 강등합니다.

### Idempotency-Key HTTP Write Contract (v4.9.0)

- 대상 라우트: `POST /api/v1/palace/remember` 및 `POST /api/v1/palace/supersede`는 선택적 `Idempotency-Key` 헤더(또는 본문 `idempotency_key`, 최대 128자, 헤더·본문 불일치 시 `400`)를 지원합니다.
- 해시 및 충돌 검증: `palace.db`의 `idempotency_keys` 테이블에 `(scope_key, idempotency_key)`, 정규화 JSON 본문의 64자 소문자 hex SHA-256 `payload_hash`, 결과 `drawer_id`(`remember`의 `id` / `supersede`의 `new_id`), 캐시 응답 본문을 단일 `BEGIN IMMEDIATE` 트랜잭션 안에서 원자적으로 기록합니다. 동일 키·동일 해시 재전송은 중복 쓰기 없이 기존 응답과 `X-Idempotency-Replayed: true` 및 `idempotent_replay: true`를 반환하고, 동일 키·다른 해시는 `409 idempotency_key_conflict`를 반환합니다.
- 보존 TTL 분리: `idempotency_keys` 재전송 캐시 TTL은 기본 24시간(`86400`초)이며 만료 항목만 자동 정리합니다. 실제 기억 서랍(`drawers`)은 영구 보존됩니다.

## PocketRisu Windows Native Integration

두 번째 공식 앱 애드온 대상은 포켓리스이며, 1순위 실행 환경은 Windows 네이티브 Node 포터블입니다. Docker 환경은 별도 README 가이드로 분리합니다.

### Terminology Alignment

RisuAI 계열과 Method of Loci 사이의 용어 충돌을 막기 위해 애드온 UI, 코드, 문서 전반에서 아래 네 용어를 엄격히 구분합니다.

- Loci Companion: Method of Loci가 관리하는 AI 동료 개체.
- Risu User Persona: RisuAI 및 포켓리스 내부의 사용자 프로필.
- RP Character: 포켓리스에서 역할극 상대로 사용하는 일반 캐릭터 봇 카드.
- Preset OOC Prompt: RisuAI 프롬프트 프리셋 안에 내장된 메타 조수 또는 OOC 캐릭터 프롬프트.

### Unified Plugin and Module Architecture

- 페르소나별 캐릭터 카드 분리 폐지: v2.0.0부터 페르소나마다 개별 .charx 캐릭터 카드를 내보내는 정적 복사 구조를 폐지하고, 오직 플러그인 method_of_loci_hub.js 와 범용 모듈 method_of_loci.module.charx 2종만으로 연동합니다.
- 스튜디오 실시간 동적 주입: 모듈에 페르소나 프롬프트를 정적으로 굽지 않고, 매 턴 beforeRequest에서 로컬 HTTP Hub /api/v1/palace/context가 Persona Studio 현재 활성 페르소나 또는 모듈에서 고정한 동료의 최신 SSOT 프롬프트와 기억을 실시간 조립해 주입합니다. 스튜디오에서 페르소나를 수정하거나 전환해도 포켓리스 모듈이나 플러그인을 재설치할 필요가 없습니다.
- 원본 발화 쿼리 추출과 섹션 보장 wakeup: 프리셋 Post-History 지시문에 낚이지 않도록 chat.message 원본 배열의 마지막 사용자 발화를 1순위 검색어로 사용하며, wakeup 예산은 L1 공용 라운지와 활성 페르소나 개인 기억의 최소 몫을 개발 앵커보다 우선 보호합니다.
- 내부 DB 직접 접근 금지: 포켓리스의 내부 SQLite 파일을 직접 열지 않고 단일 로컬 HTTP Hub API로만 통신해 잠금 경합과 업스트림 스키마 변경 위험을 차단합니다.
- Plugin API v3 .js 파일: 네트워크 I/O와 최종 요청 조립 전담. dbWrite 권한을 요구하지 않는 완전 읽기 전용 원칙을 지키며, nativeFetch 호출 시 AbortController 타임아웃과 오프라인 턴 단락 차단을 적용합니다.
- Module .module.charx 파일: UI와 표시 레이어 전담. 불변 namespace method_of_loci, 3단 Loci 동료 모드 토글, 스튜디오 활성 자동 추종 및 동료 선택 토글, editdisplay 정규식 태그 정리 및 배지 렌더링을 담당합니다.
- 실패 개방 원칙: Hub 오프라인이나 타임아웃 시 약 1.5초 내로 즉시 포기하고 포켓리스 채팅 전송 자체를 절대 차단하지 않습니다.

### Non-Invasive OOC Conflict Resolution

- 파괴적 치환 전면 금지: 타사 프롬프트 프리셋의 시스템 메시지나 OOC 프롬프트를 정규식으로 삭제하거나 덮어쓰는 침습적 변조를 일절 금지합니다.
- 기본 비침습 주입: beforeRequest에서 프리셋 원문을 한 글자도 건드리지 않고 마지막 시스템 블록 직후 또는 마지막 대화 턴 직전에 단일 loci memory 블록만 추가합니다.
- 선택적 외교 계약: 불변 네임스페이스 method_of_loci와 전역 토글 변수 규격을 공개해, 호환을 원하는 프리셋 제작자가 moduleenabled 조건문 한 줄로 내장 OOC 블록을 깔끔히 양보할 수 있게 합니다.

### Companion Modes and Zero RP Contamination

- 꺼짐 모드 rp_only: 일반 RP 전용 격리 상태이며 기억의 궁전 주입과 저장을 수행하지 않습니다.
- RP 직접 참가 모드 rp_guest: 활성 Loci 동료가 기존 RP 장면 안에 직접 등장해 RP 캐릭터 및 사용자와 함께 연기하되, 응답 말미의 loci_ooc 구획 태그 안에 1~2줄 체험 소감만 남기면 이를 추출해 해당 동료의 persona 스코프 산하 risuai/ooc 룸에 RP 체험 표식과 함께 격리 저장합니다. RP 소설 본문 자체는 동료 서랍에 절대 혼입하지 않습니다.
- 순수 OOC 모드 pure_ooc: 현재 캐릭터 카드의 RP 시나리오를 잠시 멈추고 활성 Loci 동료와 단둘이 1:1 대화합니다. 구획 태그가 누락되어도 전체 발화를 fallback_full로 해당 동료의 risuai/ooc 룸에 100퍼센트 저장합니다.
- 태그 누락 및 변조 격리함: rp_guest 또는 레거시 hybrid_ooc 턴에서 여는 태그 누락, 코드블록 내부 오인, 중첩 태그, companion 속성 불일치가 감지되면 기억을 폐기하지 않고 회상 인덱스에서 제외된 ooc_quarantine 격리함에 원문 해시와 함께 보관합니다.
- 중간 페르소나 전환 경계 보호: turn/stage 시점에 확정된 resolved_persona를 스탬프로 고정하므로, 다음 턴 직전에 Persona Studio에서 활성 페르소나를 전환해도 직전 N-1 턴은 원래 페르소나 스코프에 저장되며 새 턴에는 LOCI PERSONA SWITCH 경계 마커가 자동 삽입됩니다.
- 회상 문맥 분리: risuai/ooc 룸에서 회상된 기억에는 RP 체험 또는 OOC 출처 표식을 유지해 본체 일상 기억과 RP 체험극이 혼동되지 않게 합니다.

### Unified v1 Sync Ledger Idempotency Schema

v1 첫 스키마부터 채팅 수정, 리롤, 스와이프, 복제, 분기, 그룹챗, 자동번역 엣지 케이스를 한 번에 수용하는 sync_ledger 테이블을 설계합니다.

- 수정 추적 식별자: chat_id, msg_uid 또는 turn_index, speaker_char_id, origin_mode, ooc_companion_id, segment_index 조합으로 동일 턴과 구획을 식별합니다.
- 버전 해시 필드: editdisplay 정규식과 자동번역이 적용되기 직전의 NFC 정규화 원문에서 계산한 pre_display_raw_hash를 버전 필드로 저장합니다. 같은 식별자에서 해시가 같으면 무동작, 해시가 바뀌면 기존 서랍을 supersede로 갱신합니다.
- 복제 및 분기 중복 차단: 직전 턴 원문 해시 parent_raw_hash와 speaker_char_id, pre_display_raw_hash, origin_mode, ooc_companion_id를 연쇄 결합한 lineage_hash 보조 인덱스를 두어, 채팅이 복제되어 새 chat_id가 발급되어도 공통 조상 턴의 중복 저장을 차단합니다.
- 지연 N-1 커밋과 턴 시점 스탬프: 리롤이나 도중 토글 변경에 따른 오염을 막기 위해 커밋은 다음 beforeRequest 진입 시점에 수행하며, 현재 토글이 아니라 해당 턴이 최초 요청될 때 기록된 origin_mode와 ooc_companion_id 스탬프를 기준으로 스코프를 결정합니다.

### Windows Native Diagnostics

- 127.0.0.1 고정으로 Node IPv6 지연 문제를 제거합니다.
- AdGuard WFP 드라이버나 로컬 시스템 프록시가 127.0.0.1 통신을 가로채는 경우를 헬스체크 실패 진단 UX에서 탐지해 예외 등록 절차를 안내합니다.

## Phased Rollout Roadmap

### Phase 1: Kernel Hardening and Antigravity Extraction

- docs/ARCHITECTURE.md 헌법 문서화 및 기억 궁전 결정 기록.
- loci/storage.py SQLite WAL 스레드 및 프로세스 동시성 직렬화 가드와 다중 프로세스 SQLITE_BUSY 회귀 테스트 추가.
- loci/contracts.py 프로토콜 정의: TurnRunner, StageHostProvider, TurnExecutionError, NullStageHostProvider.
- Antigravity 전용 CLI 실행기를 addons/antigravity/runner.py로, Antigravity 전용 Stage 호스트 텔레메트리와 대화 및 슬롯 연동을 addons/antigravity/stage_host.py로 분리하고 기존 공개 API 하위 호환 유지.
- 공유 프로토콜 계약 테스트, 원탁 캐릭터라이제이션 테스트, AST 기반 코어-애드온 역방향 import 차단 테스트 추가.

### Phase 2: Local HTTP Hub and Sync Ledger

- sidecars/loci_stage/server.py에 /api/v1/* 허브 라우터와 예외 격리 미들웨어 추가.
- 127.0.0.1 Host 검증, Origin 로컬 및 비어 있음 허용 규칙, 로컬 영구 Bearer 토큰과 원클릭 복사 페어링 UX 구현.
- palace.db에 sync_ledger와 ooc_quarantine 테이블 및 멱등 supersede 파이프라인 구현.

### Phase 3: PocketRisu Addon and Verification Matrix

- 실제 Windows 네이티브 포켓리스 환경에서 Plugin API v3 nativeFetch의 GET, POST, Origin, Host, AdGuard WFP 간섭 여부 선행 실측.
- addons/risuai/ 구현: v2 통합 구조인 dbWrite 무의존 Plugin API v3 .js, 범용 Module .module.charx 및 .risum 번들러, 스튜디오 실시간 동적 주입 API 연동. 폐지된 card_exporter.py는 v4.x에서 DeprecationWarning 스텁으로 유지 후 v5.0.0에서 일괄 제거.
- 4가지 설치 조합 강등 매트릭스, 3종 프리셋 골든 OpenAIChat 스냅샷, 리롤 및 OOC 토글 전환 오염 방지, 50턴 fail-open E2E 회귀 테스트와 Docker 분리 README 작성.

### SSE Event Bus and 6-State UX Contract (v4.10.0)

- 표준 라이브러리 SSE 전용: FastAPI, WebSocket, gRPC, Redis 등 외부 의존성 없이 `ThreadingHTTPServer` 기반 `GET /api/events` 엔드포인트를 제공합니다. `hub` 관리 리스너에서는 비노출(`403 hub_route_not_allowed`)이며 `remote` 리스너에서는 `stage:read` 인증 필수입니다.
- 응답 헤더 및 지연 최소화: `Content-Type: text/event-stream; charset=utf-8`, `Cache-Control: no-cache, no-transform`, `X-Accel-Buffering: no`, 무압축, `TCP_NODELAY`, 연결 직후 `: connected <epoch>:<seq>` 즉시 flush를 보장합니다. 기본 keepalive 간격은 `LOCI_SSE_KEEPALIVE_SEC=20`초이며 환경변수로 조정 가능합니다.
- 포화 강등 및 결정론적 종료: `BoundedSemaphore`(`LOCI_SSE_MAX_CLIENTS`, 기본 `6`) 상한 초과 시 `503 sse_capacity_exceeded`(`fallback: polling`, `Retry-After: 5`)로 강등하며, `daemon.stop()`/`shutdown_event` 신호 시 `SSEEventBus.close()`가 열린 스트림을 즉시 해제합니다.
- `<epoch>:<seq>` 재동기화: 링 버퍼 내 누락 이벤트는 순서대로 재전송(`replay`)하고, 데몬 재시작(`epoch` 불일치)이나 버퍼 초과 시 즉시 `event: resync`를 발행합니다.
- 브라우저 다중 탭 공유 및 6상태 UX: `BroadcastChannel` 리더 탭 1개만 `EventSource`를 열어 HTTP/1.1 6-connection 고갈을 막고, 초기 오픈 타임아웃(AdGuard WFP 버퍼링 탐지)이나 오류 시 `ETag` 304 폴링으로 자동 강등합니다. UI는 `daemon_down`, `bridge_disconnected`, `token_expired`, `doze_resume`, `scope_denied`, `sse_degraded_polling` 6상태를 명확히 구분합니다.

### Phase 4: Daemon Isolation, Thin Host Bridge, and v5.0.0 Sunset

- v4.7.7 (P0, 완료): Default-Deny `SCOPE_ROUTE_RULES`, `hub` 모드 Stage 라우트 403 차단, 공백 `auth_token` fail-closed, `hub:admin` 3중 잠금, `trusted_proxies` 기반 레이트 리미터 격리.
- v4.8.0 ~ v4.8.1 (P1, 완료): 헤드리스 `loci-daemon` 단일 소유 전환, 이중 물리 리스너(`8765`/`8766`), `persona:model` 부분 갱신 API, Studio 감독자 및 이중 종료 UX, 사이드카 선기동 자동 양보 및 `boot_token` 검증 보강.
- v4.9.0 (P2, 완료): 무상태 아웃바운드 Thin Host Bridge(`epoch` 펜싱, 백오프 재연결, 만료 시 `NullStageHostProvider` 강등), `Idempotency-Key` HTTP API(64자 SHA-256 해시, `409 Conflict`, TTL 24시간), 원격 노출 보안 기준선 및 `dune_ai` WAL 단계적 종료 명문화.
- v4.10.0 (P3, 현재): 표준 라이브러리 SSE 이벤트 버스(`GET /api/events`, 기본 keepalive 20초, 세마포어 상한·503 폴링 강등, `Last-Event-ID`, `BroadcastChannel`), UX 6상태 구분, `addons/dune_ai` 직접 WAL 쓰기의 Read-Only 유예 강등(쓰기는 `Idempotency-Key` HTTP API 전용), 레거시 `8765`/`8766` 별칭 및 `--no-daemon` 최종 유예 마이너(`v4.8 + 2`).
- v5.0.0 (P4, 예정): `addons/dune_ai` WAL 직접 접근 예외, 레거시 직접 파일 IPC, 레거시 `8765`/`8766` 별칭, `--no-daemon` 롤백 플래그 및 v4.x Deprecated 스텁(`antigravity_slot`, `agy_conv_ids`, `addons/risuai/card_exporter.py`, `sidecars/loci_stage/telemetry.py`) 일괄 제거.
