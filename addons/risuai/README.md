# Method of Loci PocketRisu and RisuAI Addon

이 애드온은 Method of Loci의 기억의 궁전을 포켓리스 및 RisuAI와 양방향으로 연동합니다. 1순위 표준 실행 환경은 Windows 네이티브 Node 포터블입니다.

## Terminology Alignment

- Loci Companion: Method of Loci가 관리하는 AI 동료 개체
- Risu User Persona: 포켓리스와 RisuAI 내부의 사용자 프로필
- RP Character: 포켓리스에서 역할극 상대로 사용하는 일반 캐릭터 봇 카드
- Preset OOC Prompt: RisuAI 프롬프트 프리셋 안에 내장된 OOC 캐릭터 프롬프트

## Generated Bundle

Persona Studio 또는 CLI에서 `risuai` 애드온 동기화를 실행하면 페르소나별 캐릭터 카드 분리 없이 지정한 `export_dir`에 통합 플러그인, 범용 모듈, 규약 문서만 단일 버전(`RISUAI_BUNDLE_VERSION = 2.4.0`)으로 생성됩니다.

- `method_of_loci_hub.js`: RisuAI Plugin API v3 플러그인 v2.4.0, 마스터 스위치 `loci_enabled` 연동 차단 가드, 로컬 HTTP Hub 실시간 페르소나 프롬프트·기억 동적 주입, 원본 `chat.message` 쿼리 추출, 채팅별 직렬 실행 큐(`runSerializedForChat`), 응답 완료 시 `output` 리스너 및 `afterRequest` 후속 감시 기반 최신 턴 자동 저장, 지연 N-1·오프라인 재접속 최대 3턴 룩백 복구, 예비용 수동 즉시 저장 버튼 전담
- `method_of_loci.risum`: 포켓리스 및 RisuAI 모듈 메뉴에서 바로 가져올 수 있는 독립 모듈 번들 v2.4.0
- `method_of_loci.module.charx`: 불변 네임스페이스 `method_of_loci`, 내장 `module.risum`, 커스텀 토글 UI, RP 직접 참가 및 순수 OOC 프레임 규약, `<order>` 우선순위·CSS 토글 기반 표시 정리 정규식을 담은 범용 모듈 아카이브 v2.4.0
- `PRESET_AUTHOR_CONTRACT.md`: 프리셋 제작자용 3줄 `moduleenabled` 협력 규약 문서

## Windows Native Node Portable Setup

- Persona Studio 트레이 또는 Antigravity Persona Stage 중 하나만 실행되어 있어도 `http://127.0.0.1:8765` 로컬 허브가 배타 소켓과 자동 인수인계로 상시 대기합니다.
- Persona Studio 하단 `Hub · 격리함` 버튼 또는 트레이 메뉴의 `Local Hub · 격리함 관리`, 혹은 Persona Stage 상단 `Hub` 버튼에서 로컬 허브 주소와 영구 Bearer 토큰을 복사하고 OOC 격리함을 관리할 수 있습니다.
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

## Plugin Security Disclosure

### Requested Permissions

- `replacer`: `beforeRequest` 비침습 `<loci:memory>` 블록 동적 주입, `afterRequest` 비침습 최신 턴 자동 저장 폴백, `output` 리스너 기반 최신 턴 자동 저장과 표정 태그 감지에만 사용합니다.
- `dbWrite`: 일절 요청하지 않습니다. 플러그인은 RisuAI 내부 DB에 어떤 쓰기 작업도 수행하지 않습니다.
- `db`, `mainDom`, `fetchLogs`, `provider`, `sendChat`, `inlay`: 일절 요청하지 않습니다.

### Network Transmission Table

- `GET http://127.0.0.1:8765/api/v1/health`: 연결 진단 및 인증 확인, 헤더 `X-Loci-Hub-Token` 사용.
- `GET http://127.0.0.1:8765/api/v1/personas`: 현재 Persona Studio 활성 페르소나 및 등록 동료 목록 조회.
- `POST http://127.0.0.1:8765/api/v1/palace/context`: 실시간 활성 또는 고정 페르소나의 최신 SSOT 프롬프트, 전환 경계 마커, 섹션 보장 L0·L1 요약, 원본 채팅 발화 기반 기억 검색 결과 일괄 조회.
- `POST http://127.0.0.1:8765/api/v1/palace/turn/stage`: 현재 턴의 모드와 확정 페르소나 ID 스탬프 기록.
- `POST http://127.0.0.1:8765/api/v1/palace/turn/commit`: 응답 완료 직후 최신 턴 자동 저장, 직전 확정 N-1 턴 멱등 보정, 수동 예비 저장 시 `<loci_ooc>` 구획 추출 및 리롤 대체 저장.
- `POST http://127.0.0.1:8765/api/v1/mood`: 선택적 `<loci_mood>` 표정 태그 동기화.
- 외부 인터넷 서버 전송: 없음. 오직 사용자가 설정한 로컬 루프백 허브와만 통신합니다.

## Docker Deployment Notes

Docker 컨테이너 안에서 포켓리스를 실행하는 사용자는 아래 사항을 직접 구성합니다.

- 브라우저에서 직접 `nativeFetch`가 나가는 환경이라면 호스트 브라우저 기준 `http://127.0.0.1:8765`가 그대로 도달합니다.
- 포켓리스 서버 프록시를 경유해 컨테이너 내부에서 호스트의 Method of Loci Hub로 접근해야 한다면 Docker 실행 시 `--add-host=host.docker.internal:host-gateway`를 추가하고, `data/local_hub.json`의 `allowed_origins`에 컨테이너 접속 Origin을 명시 등록합니다.
- 보안상 호스트 방화벽에서 로컬 허브 포트를 외부 네트워크에 개방하지 말고 루프백 또는 신뢰된 내부 브리지 인터페이스로만 제한합니다.
