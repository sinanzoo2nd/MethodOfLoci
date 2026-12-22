# Method of Loci PocketRisu and RisuAI Addon

이 애드온은 Method of Loci의 기억의 궁전을 포켓리스 및 RisuAI와 양방향으로 연동합니다. 1순위 표준 실행 환경은 Windows 네이티브 Node 포터블입니다.

## Terminology Alignment

- Loci Companion: Method of Loci가 관리하는 AI 동료 개체
- Risu User Persona: 포켓리스와 RisuAI 내부의 사용자 프로필
- RP Character: 포켓리스에서 역할극 상대로 사용하는 일반 캐릭터 봇 카드
- Preset OOC Prompt: RisuAI 프롬프트 프리셋 안에 내장된 OOC 캐릭터 프롬프트

## Support Status Matrix

실측이 완료되지 않은 포크를 추정만으로 사전 분기 처리하지 않고, 실제 제보된 환경 진단 로그를 기준으로 단일 `addons/risuai/` 어댑터에 최소 패치만 추가하는 원칙을 따릅니다.

- 확인됨: Windows 네이티브 Node 포터블 PocketRisu (`2.5.0` `split` 경로, `nativeFetch`, 자동 커밋, 무드 동기화 실측 완료)
- 호환 설계 및 미실측: 원본 RisuAI 데스크톱·Node, 기타 Plugin API v3.0 호환 포크
- 실험적 및 opt-in: `https://risuai.xyz` 공식 웹 (`Local Hub` 모달의 `PRESET` 버튼에서 명시적으로 활성화한 경우에만 허용하며, 브라우저 LNA·Mixed Content 정책에 따라 미보증)

다른 포크에서 문제가 발생하면 설정 패널 상단의 `훅 진단 (v2.6.1)` 1줄 전체와 사용 중인 포크 이름 및 버전만 제보하면 원인 진단과 어댑터 보강이 가능합니다.

## Generated Bundle

Persona Studio 또는 CLI에서 `risuai` 애드온 동기화를 실행하면 페르소나별 캐릭터 카드 분리 없이 지정한 `export_dir`에 통합 플러그인, 범용 모듈, 규약 문서만 단일 버전(`RISUAI_BUNDLE_VERSION = 2.6.1`)으로 생성됩니다.

- `method_of_loci_hub.js`: RisuAI Plugin API v3 플러그인 v2.6.1, 마스터 스위치 `loci_enabled` 연동 차단 가드, `nativeFetch`→루프백 `fetch` 2단 폴백 어댑터, `split` 2분할 캐시 최적화 주입(`<loci:memory:static>` 및 비-`system` `<loci:memory:dynamic>`), 외부 `cache_control` 블록 보존 및 선두 브레이크포인트 직전 슬롯 자동 편입, `max_recall_tokens=700`·`recall_limit=4`·`snippet=140`·`include_map=false` 기본 다이어트, 원문 비노출 동기 와이어 해시 진단(`stage='after_loci_inject'`, 4상태·`firstDiffIndex`·5분 내 모드 전환 카운터·구버전 `before_char` 경고·opt-in `debug_wire_diag`), 실패 사유 코드 1줄 진단, 응답 완료 시 `output` 리스너 및 `afterRequest` 후속 감시 기반 최신 턴 자동 저장, 지연 N-1·오프라인 재접속 최대 3턴 룩백 복구, 예비용 수동 즉시 저장 버튼 전담
- `method_of_loci.risum`: 포켓리스 및 RisuAI 모듈 메뉴에서 바로 가져올 수 있는 독립 모듈 번들 v2.6.1
- `method_of_loci.module.charx`: 불변 네임스페이스 `method_of_loci`, 내장 `module.risum`, 커스텀 토글 UI, RP 직접 참가 및 순수 OOC 프레임 규약, `<order>` 우선순위·CSS 토글 기반 표시 정리 정규식을 담은 범용 모듈 아카이브 v2.6.1
- `PRESET_AUTHOR_CONTRACT.md`: 프리셋 제작자용 3줄 `moduleenabled` 협력 규약 문서

## Windows Native Node Portable Setup

- 헤드리스 `loci-daemon`(`python -m daemon`, Persona Studio 실행 시 자동 기동·트레이 종료 후에도 유지 옵션 지원)이 `http://127.0.0.1:8765` 로컬 허브와 `8766` 원격 리스너를 단일 소유합니다. Antigravity 사이드카는 데몬 락을 감지하면 포트를 양보하고 아웃바운드 브리지로 연결됩니다.
- `v4.6.0` 이상 허브로 Persona Studio 또는 Persona Stage를 재기동해야 `static_prefix`, `dynamic_tail`, `static_hash`, `token_usage` 2분할 캐시 경로가 활성화됩니다. 구버전 허브에서는 자동으로 `context_text` 기반 레거시 폴백으로 동작합니다.
- Persona Studio 하단 `Hub · 격리함` 버튼 또는 트레이 메뉴의 `Local Hub · 격리함 관리`, 혹은 Persona Stage 상단 `Hub` 버튼에서 로컬 허브 주소와 영구 Bearer 토큰을 복사하고 `allowed_origins` 및 OOC 격리함을 관리할 수 있습니다.
- 포켓리스 설정의 플러그인 메뉴에서 `method_of_loci_hub.js`를 가져와 활성화하고 `replacer` 권한 요청 팝업을 허용합니다.
- 포켓리스 설정의 모듈 메뉴에서 `method_of_loci.risum` 또는 `method_of_loci.module.charx`를 가져와 전역 또는 원하는 채팅에서 활성화합니다.
- 포켓리스 액션 버튼의 `Loci Hub` 또는 설정의 `Method of Loci 허브 설정`을 열어 주소와 Bearer 토큰을 붙여넣고 `저장 및 연결 테스트`를 실행합니다.
- 모듈 토글의 `Method of Loci 연동 활성화`가 마스터 ON/OFF 스위치입니다. OFF 또는 미설정 상태에서는 로어북, 기억 주입, 턴 스테이징, 저장, 표정 동기화가 모두 완전 차단됩니다.
- 모듈 토글의 `Loci 동료 선택` 기본값은 `스튜디오 활성 자동 추종`입니다. Persona Studio에서 활성 페르소나를 바꾸거나 프롬프트를 수정해도 포켓리스 모듈이나 플러그인을 재설치할 필요 없이 다음 턴부터 즉시 반영됩니다.
- 모듈 토글의 `Loci 동료 모드`에서 `RP 직접 참가`, `순수 OOC` 중 원하는 방식을 선택합니다.
  - `RP 직접 참가`: 활성 Loci 동료가 현재 RP 장면 안에 직접 등장해 기존 RP 캐릭터와 함께 상호작용하고, 응답 말미의 `<loci_ooc>` 태그 안쪽 1~2줄 체험 소감만 `[RP 체험]`으로 분리 저장합니다.
  - `순수 OOC`: 현재 카드의 RP 시나리오를 잠시 멈추고 활성 Loci 동료와 단둘이 1:1로 대화하며 기억의 궁전에 100퍼센트 저장합니다.
- Chromium · Edge 브라우저 환경의 Private Network Access 프리플라이트 요청도 로컬 허브가 검증된 로컬 출처에 한해 자동 허용합니다.
- Windows에서 AdGuard WFP 드라이버가 `127.0.0.1` 루프백을 가로채면 AdGuard 네트워크 필터링 예외 목록에 로컬 루프백 또는 Node·Python 실행 파일을 등록합니다.

## Plugin Arguments and Cache Layout (`v2.6.1`)

RisuAI 기본 플러그인 인자 화면에서 아래 선택 항목을 조정할 수 있습니다.

- `layout_mode`: 기본값 `split`. 정적 프로필과 고정 `wakeup`을 선두 `<loci:memory:static>`에 두고, 분 단위 시각·변동 `wakeup`·`recall`·초경량 리마인더를 마지막 `user` 사본 앞단 `<loci:memory:dynamic>`에 래핑해 Anthropic·Gemini의 중간 `system` 상단 병합을 차단합니다. A/B 비교나 긴급 롤백이 필요할 때만 `legacy_tail`로 전환합니다.
- `max_prompt_tokens`: 기본값 `6000`. 지정 시 레거시 8000자 제한을 끄고 stdlib `loci-charclass-v1` 토큰 예산과 32000자 DoS 방어 천장만 적용합니다.
- `max_wakeup_tokens`: 기본값 `1200`. 정적·동적 `wakeup` 분할 예산입니다.
- `reminder_lines`: 기본값 `2`, 범위 `2`~`4`. 장문 RP에서 OOC 태그 누출이 늘어나면 `3`이나 `4`로 높여 지시 준수력을 보강합니다.
- `debug_wire_diag`: 기본값 `0`(OFF). `1`로 켜면 `after_loci_inject` 시점의 원문 비노출 와이어 해시 1줄 요약만 로컬 콘솔에 기록합니다. Hub나 외부 서버로는 전송하지 않습니다.

## Failure Diagnostic Codes

`nativeFetch`→루프백 `globalThis.fetch` 2단 폴백은 함수 부재 또는 HTTP 상태가 없는 즉각적 브릿지 거부이면서 루프백 대상일 때만 1회 허용됩니다. 401·403 등 명시적 HTTP 응답, 타임아웃, OS 드라이버 차단 의심에서는 지연 폭주와 보안 우회를 막기 위해 폴백하지 않고 `fail=` 사유 코드를 그대로 표시합니다.

- `no_native_fetch`: `api.nativeFetch`가 없고 루프백 `fetch` 폴백도 쓸 수 없는 런타임입니다.
- `forbidden_origin`: 로컬 허브가 `Origin` 또는 `Host` 헤더를 거부했습니다. Studio `Local Hub` 모달의 `ORIGINS` 또는 `PRESET` 설정과 `127.0.0.1` 주소를 확인하십시오.
- `http_401` / `http_403`: Bearer 토큰 누락·불일치 또는 인증 거부입니다. `Local Hub` 모달에서 토큰을 다시 복사하십시오.
- `cors_pna` / `lna_denied`: 브라우저의 Private Network Access 또는 Local Network Access 권한이 차단됐습니다.
- `mixed_content`: `https://` 웹 페이지에서 `http://127.0.0.1` 호출이 브라우저에 의해 차단됐습니다.
- `timeout`: 허브 응답 제한 시간을 초과했습니다. Persona Studio 또는 Stage 실행 상태와 응답 지연을 확인하십시오.
- `os_filter_suspected`: 연결 거부 또는 리셋이 발생했습니다. 허브 실행 여부와 Windows AdGuard WFP 등 로컬 필터링 예외 설정을 확인하십시오.

## Plugin Security Disclosure

### Requested Permissions

- `replacer`: `beforeRequest` 비침습 `<loci:memory:static>` 및 `<loci:memory:dynamic>` 멱등 주입, `afterRequest` 비침습 최신 턴 자동 저장 폴백, `output` 리스너 기반 최신 턴 자동 저장과 표정 태그 감지에만 사용합니다.
- `dbWrite`: 일절 요청하지 않습니다. 플러그인은 RisuAI 내부 DB에 어떤 쓰기 작업도 수행하지 않습니다.
- `db`, `mainDom`, `fetchLogs`, `provider`, `sendChat`, `inlay`: 일절 요청하지 않습니다.

### Network Transmission Table

- `GET http://127.0.0.1:8765/api/v1/health`: 연결 진단 및 인증 확인, 헤더 `X-Loci-Hub-Token` 사용.
- `GET http://127.0.0.1:8765/api/v1/personas`: 현재 Persona Studio 활성 페르소나 및 등록 동료 목록 조회.
- `POST http://127.0.0.1:8765/api/v1/palace/context`: 실시간 활성 또는 고정 페르소나의 `static_prefix`/`dynamic_tail`/`context_text`/`static_hash`/`token_usage` 일괄 조회(`max_recall_tokens=700`, `include_map=false` 예산 필드 포함, 와이어 해시·메시지 본문·모드 전환 카운터 미전송).
- `POST http://127.0.0.1:8765/api/v1/palace/turn/stage`: 현재 턴의 모드와 확정 페르소나 ID 스탬프 기록.
- `POST http://127.0.0.1:8765/api/v1/palace/turn/commit`: 응답 완료 직후 최신 턴 자동 저장, 직전 확정 N-1 턴 멱등 보정, 수동 예비 저장 시 `<loci_ooc>` 구획 추출 및 리롤 대체 저장.
- `POST http://127.0.0.1:8765/api/v1/mood`: 선택적 `<loci_mood>` 표정 태그 동기화.
- 외부 인터넷 서버 전송: 없음. 오직 사용자가 설정한 로컬 루프백 허브와만 통신합니다.

## Allowed Origins Opt-In Policy

- `data/local_hub.json`의 `allowed_origins`는 기본값이 빈 배열이며 루프백 전용으로 동작합니다.
- Studio `Local Hub` 모달의 `ORIGINS` 입력란과 `PRESET` 버튼은 와일드카드(`*`), `"null"`, 경로·쿼리·프래그먼트·비루프백 평문 `http`를 모두 거부하며, 스킴·호스트·포트 정확 일치 항목만 명시적 확인 후 저장합니다.
- `Origin: null` 요청은 커스텀 토큰 헤더 인증이 강제되며 응답에 CORS `Access-Control-Allow-Origin` 헤더를 절대 에코하지 않습니다.

## Docker Deployment Notes

Docker 컨테이너 안에서 포켓리스를 실행하는 사용자는 아래 사항을 직접 구성합니다.

- 브라우저에서 직접 `nativeFetch`가 나가는 환경이라면 호스트 브라우저 기준 `http://127.0.0.1:8765`가 그대로 도달합니다.
- 포켓리스 서버 프록시를 경유해 컨테이너 내부에서 호스트의 Method of Loci Hub로 접근해야 한다면 Docker 실행 시 `--add-host=host.docker.internal:host-gateway`를 추가하고, `data/local_hub.json`의 `allowed_origins`에 컨테이너 접속 Origin을 명시 등록합니다.
- 보안상 호스트 방화벽에서 로컬 허브 포트를 외부 네트워크에 개방하지 말고 루프백 또는 신뢰된 내부 브리지 인터페이스로만 제한합니다.
