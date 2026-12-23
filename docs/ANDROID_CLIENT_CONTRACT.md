# Method of Loci Android Client Contract

이 문서는 비공개 로컬 클라이언트 프로젝트 `clients/android/`가 `loci-daemon` v5.2.0 원격 리스너 `8766`과 통신할 때 지켜야 하는 공개 API 계약입니다. 민감 토큰, 서명 키, 개인 퍼펫 자산은 이 문서와 공개 저장소에 절대 포함하지 않습니다.

## 저장소 격리 및 역할 경계

- 비공개 안드로이드 소스는 `.gitignore`에 등록된 `clients/android/` 경로에 로컬 동거하며, 별도 버전 관리가 필요하면 해당 디렉터리 내부에만 독립 `git init`으로 private 원격을 연결합니다.
- `Persona Stage`는 앱 중립 무대, 활성 전환, 라이브 스포트라이트, 원탁·티파티 리모컨 역할을 유지합니다.
- `Persona Studio`는 메타·프롬프트·버전·격리함·Doctor·토큰 회전·원탁 프리셋 거울 관리 콘솔 역할을 맡습니다.
- 새 채팅 생성 기능은 공식 Google Antigravity 안드로이드 앱에 위임합니다. 원격 `allow_new_chat` 기본값과 Stage 기본 UI 노출은 v5.2.0부터 `false`로 내려 두며, 백엔드 `POST /api/conversations/create` 계약은 유예 기간 동안 유지합니다.
- 기억 열람·편집 콘솔과 사고 독백 노출은 기억 헌법에 따라 설계 단계부터 영구 금지합니다.

## 백엔드 사전 사실 확인 결과

| 항목 | 현행 v5.2.0 상태 | 비고 |
| --- | --- | --- |
| `8766` SSE 버퍼링 방지 헤더 | 구현 완료 | `Cache-Control: no-cache, no-transform`, `X-Accel-Buffering: no`, `TCP_NODELAY`, `retry: 3000`, `: connected <epoch>:<seq>` 송출 확인 (`sidecars/loci_stage/server.py`) |
| `stage:read` 파츠 서빙 경로 | 개방 완료 | `/api/puppet/`, `/api/live2d/`, `/api/media/avatar/`, `/api/media/stage/`, `/api/snapshot`, `/api/events`, `/api/council/detail` 허용 (`loci/hub_auth.py`) |
| 기기별 Bearer 토큰 개별 폐기 | 2차 과제 | 현행 `loci/remote.py`는 단일 256비트 토큰 회전만 지원하며 기기별 토큰 목록·개별 폐기는 추후 확장 대상 |

## 기술 스택 및 2계층 에셋 계약

- UI 프레임워크: 순정 Kotlin과 Jetpack Compose, 퍼펫 무대 영역은 로컬 격리 `WebViewAssetLoader` 하이브리드를 표준으로 삼습니다.
- 실행 코드 번들: `puppet_engine.js`는 원격 내려받기를 금지하고 Gradle 빌드 시 `sidecars/loci_stage/web`에서 복사해 SHA-256 매니페스트를 APK에 기록합니다.
- 비실행 파츠 캐시: SVG를 제외한 PNG·WebP 이미지와 메타 JSON만 네이티브 OkHttp가 매직바이트·MIME·크기 검증 후 ETag 디스크 캐시로 저장해 로컬 핸들러로 WebView에 공급합니다.
- 격리 불변식: `shouldInterceptRequest` 외부 네트워크 전면 차단, `addJavascriptInterface` 금지, 가상 호스트 출처 제한 `addWebMessageListener` 열거형 브리지 `ready`·`anim_done`만 허용, `WebView.pauseTimers()` 금지 및 JS `pause` 메시지로 `requestAnimationFrame`만 정지, `onRenderProcessGone` 안전 재생성과 정적 아바타 폴백을 필수 적용합니다.

## 원격 스코프 허용 경계

- 허용 스코프: `stage:read`, `persona:switch`, `persona:model` (`POST /api/personas/council-model`), 선택적 `chat:create` (`allow_new_chat` 교집합, 기본 `false`).
- 영구 금지 스코프: `palace:read`, `palace:write`, `hub:admin`, `bridge:register`.
- `8766` 원격 리스너에서 `/api/v1/*`, `/api/hub/token/rotate`, `/api/hub/quarantine/resolve`, `/api/daemon/*` 요청은 `403 local_hub_only`로 차단됩니다.

## 보안 저장소 및 QR 페어링 스키마 v1

- 저장소: `EncryptedSharedPreferences` 대신 Android Keystore와 Tink AEAD, Jetpack DataStore 조합을 사용합니다.
- 백업 차단: `allowBackup="false"`, Android 12 이상 `dataExtractionRules`의 `cloud-backup`·`device-transfer` 제외, API 30 이하 `fullBackupContent` 제외를 모두 적용합니다.
- 복구 실패 처리: `AEADBadTagException` 또는 `KeyPermanentlyInvalidatedException` 발생 시 크래시나 재시도 루프 없이 저장된 자격 증명을 파기하고 `token_expired` 재페어링 화면으로 fail-closed 전환합니다.
- QR 페이로드 v1 필드: `schema_version` (`1`), `base_url` (`https://` 필수), `cf_client_id`, `cf_client_secret`, `bearer_token`, `cf_expires_at` (ISO-8601 UTC, D-14 만료 예고 배너), `min_daemon_version` (예: `5.2.0`).
- 화면 보호: 페어링·자격 증명 화면에 `FLAG_SECURE`와 로그·클립보드 마스킹을 적용합니다. CF Service Token과 원격 Bearer 토큰은 독립 슬롯으로 회전합니다.

## SSE 수명주기 및 HTTP 오류 분류 규칙

- 수명주기: 포그라운드 서비스 없이 `ProcessLifecycleOwner`에 결속합니다. `ON_STOP` 진입 후 8초 유예 뒤에 SSE 연결을 명시 해제하고 JS `pause` 메시지를 보냅니다.
- OkHttp SSE 설정: `followRedirects(false)`, `Accept-Encoding: identity`, `readTimeout` 45초, Wi-Fi·셀룰러 전환 콜백 수신 시 즉시 기존 연결 단절.
- 재동기화 순서: `Last-Event-ID: <epoch>:<seq>` 재연결 우선, `event: resync` 수신 시 `GET /api/snapshot` ETag 재조회, `503 sse_capacity_exceeded` 수신 시 5초 간격 ETag `304` 폴링으로 강등하고 최대 30초 지수 백오프로 SSE 재승격 시도.
- 배너 디바운스: 3초 이내 상태 깜빡임은 합쳐 UI 흔들림을 막습니다.

| HTTP 응답 패턴 | 판별 상태 | 재시도 정책 |
| --- | --- | --- |
| `302` 리다이렉트 또는 HTML `403` (CF Access 만료) | `token_expired` | 즉시 중단, 재페어링 유도 |
| JSON `401` (원격 Bearer 불일치·회전) | `token_expired` | 즉시 중단, 재페어링 유도 |
| JSON `403` `local_hub_only` 또는 `scope_denied` | `scope_denied` | 즉시 중단, 진단 화면 안내 |
| `502`, `530` (Cloudflare Tunnel 단절) | `daemon_down` | 지수 백오프 최대 30초 |
| `503` `sse_capacity_exceeded` (공유 6슬롯 포화) | `sse_degraded_polling` | 정상 강등, 5초 ETag 폴링 |
| `snapshot.bridge.connected == false` | `bridge_disconnected` | SSE 유지, 호스트 재연결 대기 |
| Doze 해제·장기 백그라운드 복귀 진행 중 | `doze_resume` | `Last-Event-ID` 또는 `resync` 1회 완료 시 해제 |

## 1차 MVP 범위 및 출시 게이트

- 1차 화면 3종: QR·수동 페어링, 메인 무대·원탁·티파티 리모컨, 연결 진단 (마스크된 토큰 정보·버전·상태 표시).
- 1차 제외 항목: 알림, 홈 위젯, 백그라운드 상시 SSE, WebGL2 메쉬 디포머 구현 (단, JS 브리지 스키마에 `capability` 협상 필드 예약 권장).
- CI 자동 불변식: 릴리스 APK 내 디버그 결함 주입 코드 0바이트, WebView 외부 네트워크 요청 0건, API 화이트리스트 통과 검증.
- 출시 게이트: Pixel/AOSP와 Samsung One UI 실기기 2대 필수 게이트 통과 (6상태 전이, Doze 해제 직후 Wi-Fi·5G 전환, 토큰 회전·CF 만료, 503 강등·재승격, 화면 회전 터치 간섭). Android 10, 구형 WebView, 4GB 저사양, `targetSdk 35` 16KB page size는 에뮬레이터 및 출시 전 수동 보조 게이트로 검증합니다.
- 배포: 레포 외부 보관 서명 키로 빌드한 APK 사이드로드를 기본으로 하며 태그는 `android-v*` 접두사를 사용합니다.
