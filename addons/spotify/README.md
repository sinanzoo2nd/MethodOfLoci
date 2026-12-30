# Spotify Web API Addon

Method of Loci에서 사용할 수 있는 선택형 Spotify 제어 stdio MCP 애드온입니다. 외부 Python 패키지 없이 표준 라이브러리만 사용하며, 각 사용자가 본인의 Spotify Developer 앱을 직접 연결하는 BYO 구조로 동작합니다.

- 공식 Personal Tier 개발 가이드: https://developer.spotify.com/personal/documentation/web-api/tutorials/building-with-ai
- Personal Tier OpenAPI 스펙: https://developer.spotify.com/reference/web-api/open-api-schema-personal.yaml
- Spotify Developer Terms: https://developer.spotify.com/personal/documentation/terms.md
- Spotify Design Guidelines: https://developer.spotify.com/documentation/design

이 애드온은 유틸리티 애드온으로 `opt_in_per_persona = False` 및 `supports_prompt_addon = False`를 선언하므로 Persona Studio의 페르소나 동기화 체크박스, `03 앱별 애드온` 편집기, 합성 미리보기에는 표시되지 않습니다.

## 사전 요구사항 및 정책 확인

- Python 3.10 이상, 표준 라이브러리 전용입니다.
- Personal Tier 앱 소유 계정은 Spotify Premium 구독이 필수입니다. 구독이 없으면 API 요청이 `403 Forbidden`을 반환합니다.
- 재생 제어 엔드포인트는 대상 사용자 계정의 Spotify Premium 구독과 활성 재생 기기가 필요합니다.
- Redirect URI는 `http://127.0.0.1:8888/callback` 같은 명시적 루프백 IP와 포트만 허용되며, `localhost`와 와일드카드는 차단됩니다.
- Personal Tier 앱은 개인·비상업 용도 전용이며, 앱 소유자 외 최대 5명까지만 User Management 허용 목록에 추가할 수 있습니다.
- 상업적 이용이나 대규모 공개 배포가 필요하면 Spotify Business 티어 신청 안내를 따르십시오: https://developer.spotify.com/business/apply

## Spotify Developer Dashboard 앱 등록 방법

- Spotify Developer Dashboard에 로그인합니다: https://developer.spotify.com/dashboard
- `Create app` 버튼을 눌러 새 앱을 만듭니다. 이름과 설명은 자유롭게 입력하면 됩니다.
- `Which API/SDKs are you planning to use?` 항목에서 `Web API`를 체크합니다.
- `Redirect URIs` 항목에 아래 주소를 오타 없이 그대로 입력하고 `Add`를 누른 뒤 저장합니다.

```text
http://127.0.0.1:8888/callback
```

- Spotify 보안 정책상 `http://localhost:8888/callback`이나 와일드카드 주소는 차단됩니다. 반드시 `127.0.0.1` 또는 `[::1]` 루프백 IP와 포트 번호를 명시해야 합니다. Dashboard 화면이 저장 후 표기를 `localhost`로 바꿔 보이게 하는 경우가 있더라도, 실제 코드와 설정 파일에는 `127.0.0.1`을 그대로 유지하십시오.
- 생성된 앱 개요 화면에서 API 티어가 `Personal`인지 확인하고 `Client ID` 값을 복사합니다.
- 이 애드온은 Authorization Code with PKCE `S256` 방식을 쓰므로 `Client Secret`은 필요하지 않습니다. `Client Secret`은 복사하거나 설정 파일에 저장하지 마십시오.
- 다른 계정으로 테스트해야 하면 앱 설정의 `User Management`에 해당 Spotify 계정의 이름과 이메일을 추가합니다.

## 로컬 설정 파일 생성

저장소 루트에서 템플릿을 복사해 개인 설정 파일을 만듭니다. `*.local.json` 파일은 `.gitignore`로 Git 추적에서 자동 제외됩니다.

```powershell
Copy-Item addons\spotify\config.example.json addons\spotify\config.local.json
```

macOS 또는 Linux에서는 아래 명령을 사용합니다.

```bash
cp addons/spotify/config.example.json addons/spotify/config.local.json
```

`addons/spotify/config.local.json`을 열고 `client_id`에 복사해 둔 값을 입력합니다.

```json
{
  "client_id": "여기에_본인_Client_ID_입력",
  "redirect_uri": "http://127.0.0.1:8888/callback",
  "scopes": [
    "user-read-playback-state",
    "user-modify-playback-state",
    "playlist-read-private",
    "playlist-modify-private",
    "playlist-modify-public"
  ],
  "market": "KR"
}
```

- `client_id`: Spotify Developer Dashboard 앱의 Client ID입니다.
- `redirect_uri`: Dashboard에 등록한 루프백 URI와 일치해야 합니다. 포트를 바꾸려면 Dashboard와 설정 파일을 함께 수정하십시오.
- `scopes`: 기본값은 재생 제어·플레이리스트 읽기 및 쓰기 권한 5종입니다. 플레이리스트 수정 권한이 필요 없으면 `playlist-modify-private`와 `playlist-modify-public`을 제거할 수 있습니다.
- `market`: 검색 및 플레이리스트 조회에 사용할 ISO 3166-1 alpha-2 국가 코드입니다. 비워 두면 기본 마켓 규칙을 따릅니다.

환경변수로 덮어쓸 수도 있습니다.

- `SPOTIFY_CLIENT_ID`
- `SPOTIFY_REDIRECT_URI`
- `SPOTIFY_SCOPES`
- `SPOTIFY_MARKET`

## 최초 PKCE 로그인 및 토큰 관리

저장소 루트에서 로그인 도우미를 실행합니다.

```powershell
# Windows: 브라우저 로그인 및 토큰 발급
py -3 addons/spotify/auth.py

# 동의 화면 강제 표시 — 스코프 변경 후 재승인 시 권장
py -3 addons/spotify/auth.py --show-dialog

# 브라우저 자동 실행 없이 URL만 출력
py -3 addons/spotify/auth.py --no-browser

# 현재 설정 및 토큰 상태 확인 — 토큰 원문 미출력
py -3 addons/spotify/auth.py --status

# 저장된 로컬 토큰 삭제
py -3 addons/spotify/auth.py --logout
```

macOS 또는 Linux에서는 `py -3` 대신 `python3`를 사용합니다.

- 로그인 과정은 `127.0.0.1:8888`에만 일회성 콜백 서버를 잠시 열어 `state` 파라미터를 검증한 뒤 토큰을 교환합니다.
- 발급된 토큰은 `addons/spotify/tokens.local.json`에만 원자적으로 저장됩니다.
- 액세스 토큰은 만료 60초 전이거나 `401` 응답이 발생했을 때 리프레시 토큰으로 자동 갱신됩니다.
- Dashboard에서 리프레시 토큰 수명이 6개월로 설정된 앱은 발급 후 6개월이 지나면 `invalid_grant`와 함께 만료됩니다. 이때 저장된 토큰을 자동 삭제하므로 `auth.py --show-dialog`로 다시 로그인하면 됩니다.

## MCP 클라이언트 등록

사용 중인 MCP 클라이언트 설정 파일의 `mcpServers`에 아래 항목을 추가합니다. `<MethodOfLoci경로>`는 실제 클론 경로로 바꾸십시오.

Windows 예시:

```json
{
  "mcpServers": {
    "spotify": {
      "command": "py",
      "args": [
        "-3",
        "<MethodOfLoci경로>\\addons\\spotify\\mcp_server.py"
      ],
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

macOS 또는 Linux 예시:

```json
{
  "mcpServers": {
    "spotify": {
      "command": "python3",
      "args": [
        "<MethodOfLoci경로>/addons/spotify/mcp_server.py"
      ]
    }
  }
}
```

위 `mcpServers` 스키마는 Antigravity, Claude Desktop, Cursor 공통 규격입니다. 기존 설정 파일에 다른 MCP 서버가 이미 들어 있다면 파일 전체를 덮어쓰지 말고 `"spotify": { ... }` 항목만 `mcpServers` 안쪽에 병합하십시오.

VS Code MCP 설정은 최상위 키가 `servers`이며 `"type": "stdio"`가 필요합니다.

```json
{
  "servers": {
    "spotify": {
      "type": "stdio",
      "command": "py",
      "args": [
        "-3",
        "<MethodOfLoci경로>\\addons\\spotify\\mcp_server.py"
      ],
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

PowerShell 5.1 또는 명령 프롬프트에서 경로에 공백이나 한글이 포함된 경우, `auth.py` 경로를 큰따옴표로 감싼 형태를 그대로 실행하면 됩니다.

설정 파일을 저장한 뒤 Antigravity 등 MCP 클라이언트를 리로드하거나 재시작합니다. 등록 후 PC나 모바일에서 Spotify 앱을 한 번 열어 기기를 활성 상태로 두어야 원격 재생 명령이 바로 적용됩니다.

## 제공 MCP 도구

| 도구 이름 | 역할 | 비고 |
| :--- | :--- | :--- |
| `spotify_search` | 곡·앨범·아티스트·플레이리스트 검색 | Personal Tier 상한 `limit` 1~10, 60초 인메모리 캐시 |
| `spotify_play` | 검색어 즉시 재생, URI 직접 재생, 또는 현재 재생 재개 | Premium 필요 |
| `spotify_pause` | 현재 재생 일시정지 | Premium 필요 |
| `spotify_next` | 다음 곡으로 건너뛰기 | Premium 필요 |
| `spotify_previous` | 이전 곡으로 건너뛰기 | Premium 필요 |
| `spotify_seek` | 지정한 `position_ms`로 이동 | Premium 필요 |
| `spotify_volume` | 볼륨 0~100 설정 | Premium 필요 |
| `spotify_playback_mode` | 셔플 및 반복 모드 `track` / `context` / `off` 설정 | Premium 필요 |
| `spotify_now_playing` | 현재 재생 곡, 진행률, 장치, 볼륨 조회 | `user-read-playback-state` |
| `spotify_devices` | 사용 가능한 재생 장치 목록 조회 및 재생 전환 | 전환 시 Premium 필요 |
| `spotify_queue` | 대기열 조회 및 트랙·에피소드 URI 추가 | 추가 시 Premium 필요 |
| `spotify_playlists` | 현재 사용자 소유·팔로우 플레이리스트 목록 조회 | `playlist-read-private` |
| `spotify_playlist_items` | 사용자 소유 플레이리스트 곡·에피소드 목록 조회 | `playlist-read-private`, 60초 인메모리 캐시, 에디토리얼 목록은 `404` |
| `spotify_playlist_create` | 현재 사용자 플레이리스트 생성 (`POST /me/playlists`) | 기본 `public=false`, 이름 100자·설명 300자·`collaborative` 상호배타 검증 |
| `spotify_playlist_update` | 플레이리스트 이름·공개 여부·협업·설명 수정 (`PUT /playlists/{id}`) | 수정 직후 해당 플레이리스트 캐시 자동 무효화 |
| `spotify_playlist_add_items` | 플레이리스트에 트랙·에피소드 URI 추가 (`POST /playlists/{id}/items`) | 100곡 초과 자동 청킹·`position` 오프셋 누적·부분 실패 구조화 리포트·캐시 무효화 |
| `spotify_playlist_remove_items` | 플레이리스트에서 트랙·에피소드 URI 삭제 (`DELETE /playlists/{id}/items`) | `destructiveHint=true`, 동일 URI 중복 곡 전량 삭제, 100곡 청킹·`snapshot_id` 체이닝·캐시 무효화 |

## 사용 스코프

- `user-read-playback-state`: 현재 재생 상태, 장치 목록, 대기열 조회
- `user-modify-playback-state`: 재생, 정지, 건너뛰기, 볼륨, 셔플, 반복, 장치 전환, 대기열 추가
- `playlist-read-private`: 내 플레이리스트 목록과 내부 항목 읽기
- `playlist-modify-private`: 비공개 플레이리스트 생성·수정·항목 추가 및 삭제
- `playlist-modify-public`: 공개 플레이리스트 생성·수정·항목 추가 및 삭제

기존에 구 3종 스코프만 들어 있는 `addons/spotify/config.local.json`을 사용 중이었다면, 로컬 설정 파일은 자동으로 덮어쓰지 않으므로 아래 순서로 권한을 확장하십시오.

- `addons/spotify/config.local.json`의 `scopes` 배열에 `"playlist-modify-private"`와 `"playlist-modify-public"`을 추가합니다.
- 저장소 루트에서 `py -3 addons/spotify/auth.py --show-dialog`를 실행해 브라우저 동의 화면에서 새 권한을 승인합니다.
- Persona Studio `03 애드온` 상태창에서 스코프 드리프트 경고가 사라졌는지 확인한 뒤 MCP 클라이언트를 재시작합니다.

## 자주 겪는 오류와 해결 방법

| 증상 또는 HTTP 상태 | 주요 원인 | 해결 방법 |
| :--- | :--- | :--- |
| `INVALID_CLIENT: Invalid redirect URI` | `localhost` 사용, 포트 누락, Dashboard 등록 값 불일치 | Dashboard와 `config.local.json` 양쪽 모두 `http://127.0.0.1:8888/callback`으로 일치시킵니다. |
| `401 Unauthorized` / `invalid_grant` | 액세스 토큰 또는 리프레시 토큰 만료·폐기 | `py -3 addons/spotify/auth.py --show-dialog`로 재인증합니다. |
| `403 Forbidden` / `INSUFFICIENT_SCOPE` | allowlist 미등록, 앱 소유자 Premium 아님, 구 3종 스코프 고정 또는 수정 스코프 누락, 재생 제어 사용자 Premium 아님 | `config.local.json`의 `scopes`에 `playlist-modify-private`·`playlist-modify-public`이 있는지 확인한 뒤 `py -3 addons/spotify/auth.py --show-dialog`로 재인증하고, Dashboard의 Premium 상태와 User Management 목록을 확인합니다. |
| `404 NO_ACTIVE_DEVICE` | 활성 Spotify Connect 기기가 없음 | PC나 모바일 Spotify 앱을 열고 `spotify_devices`로 기기 ID를 확인해 전달합니다. |
| `404` 플레이리스트 조회 실패 | Spotify 공식 에디토리얼 플레이리스트 조회 | Personal Tier API는 Spotify 소유 에디토리얼 플레이리스트 항목 조회를 허용하지 않습니다. 사용자 소유 플레이리스트를 사용하십시오. |
| `429 QUOTA_EXCEEDED` | Personal Tier 계정 할당량 초과 | 자동 재시도하지 않고 `Retry-After` 시간 동안 해당 엔드포인트 호출을 차단합니다. 시간이 지난 뒤 다시 호출하십시오. |
| `429` 일반 rate limit | 짧은 시간 내 과도한 호출 | `Retry-After` 헤더 시간만큼 대기한 뒤 최대 3회까지 자동 재시도합니다. |
| `bind_failed` | `8888` 포트를 다른 프로그램이 사용 중 | Dashboard Redirect URI와 `config.local.json`의 포트를 다른 미사용 포트로 함께 바꿉니다. |

## 보안 및 약관 준수

- `config.local.json`과 `tokens.local.json`은 `.gitignore`로 이중 차단되어 Git에 커밋되지 않습니다. `client_id`나 토큰 원문은 채팅 로그, 이슈, 기억 궁전 DB에 기록하지 마십시오.
- Personal OpenAPI 스펙에 포함된 엔드포인트만 호출합니다.
- 검색 결과와 플레이리스트 항목은 할당량 절약을 위한 60초 인메모리 캐시 외에는 디스크나 SQLite에 저장하지 않으며 AI 학습·파인튜닝·피딩에 사용하지 않습니다.
- Spotify 콘텐츠를 UI나 공개 화면에 노출할 경우 Spotify Design Guidelines에 따라 Spotify 로고와 출처를 표기하십시오.

## 사용 및 비활성화

Persona Studio `03 애드온` 탭의 `ON · 끄기` / `OFF · 켜기` 버튼이나 CLI로 파일 삭제 없이 잠시 꺼 둘 수 있습니다. 비활성 상태에서는 MCP 도구 호출이 API 요청 없이 즉시 안내 메시지를 반환합니다.

```powershell
py -3 adapters/cli.py persona addon-disable spotify
py -3 adapters/cli.py persona addon-enable spotify
```

## 테스트 실행

```powershell
py -3 -m unittest addons/spotify/test_spotify_addon.py -v
```
