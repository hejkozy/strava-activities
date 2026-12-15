# strava-activities

Strava 활동을 매일 자동으로 받아 한 장짜리 대시보드로 보여 주는 저장소입니다.

- 대시보드: **https://hejkozy.github.io/strava-activities/**
- 데이터: `data/activities.json` (Strava API `/athlete/activities` 응답에서 필요한 필드만)
- 동기화: `.github/workflows/sync-strava.yml` — 매일 05:00 KST + 수동 실행
  (지금은 `ci/sync-strava.yml` 에 같은 내용이 있습니다 — 아래 “워크플로 파일 켜기” 참고)
- 스크립트: `scripts/sync_strava.py` (파이썬 표준 라이브러리만 사용)

## 워크플로 파일 켜기

워크플로 파일은 GitHub App 권한(`workflows`)이 없으면 푸시할 수 없어서, 내용을 `ci/sync-strava.yml` 에 두었습니다.
아래 둘 중 하나로 `.github/workflows/sync-strava.yml` 자리에 옮기면 매일 자동 동기화가 시작됩니다.

- **Pickle GitHub App 에 Workflows 권한을 주고** 파일을 옮기기: GitHub → Settings → Applications → Pickle →
  Repository permissions 에서 **Workflows: Read and write** 로 바꾼 뒤, 저장소에서 아래를 실행합니다.

  ```bash
  mkdir -p .github/workflows && git mv ci/sync-strava.yml .github/workflows/sync-strava.yml
  git commit -m "ci: Strava 동기화 워크플로 활성화" && git push
  ```

- **웹에서 직접 만들기**: GitHub 저장소에서 **Add file → Create new file**, 이름에
  `.github/workflows/sync-strava.yml` 을 입력하고 `ci/sync-strava.yml` 내용을 붙여 넣은 뒤 Commit 합니다.

## 처음 한 번만 하면 되는 설정

### 1. Strava API 애플리케이션

1. https://www.strava.com/settings/api 에서 앱을 만듭니다.
   - Authorization Callback Domain: `localhost`
   - 나머지 항목은 아무 값이나 채워도 됩니다.
2. 발급된 **Client ID**, **Client Secret** 을 적어 둡니다.

### 2. refresh_token 받기

아래 주소에서 본인 계정으로 승인하면 `code` 가 붙은 주소로 이동합니다.

```
https://www.strava.com/oauth/authorize?client_id=내_CLIENT_ID&response_type=code&redirect_uri=http://localhost&approval_prompt=force&scope=read,activity:read_all
```

그 `code` 로 한 번 교환하면 `refresh_token` 이 나옵니다(10분 안에).

```bash
curl -X POST https://www.strava.com/oauth/token \
  -F client_id=내_CLIENT_ID \
  -F client_secret=내_CLIENT_SECRET \
  -F code=받은_CODE \
  -F grant_type=authorization_code
```

`scope=activity:read_all` 이어야 비공개 활동까지 들어옵니다. `read` 만 주면 공개 활동만 동기화됩니다.

### 3. 저장소 Secrets

Settings → Secrets and variables → Actions 에 아래 세 개를 추가합니다.

| 이름 | 값 |
| --- | --- |
| `STRAVA_CLIENT_ID` | Strava 앱 Client ID |
| `STRAVA_CLIENT_SECRET` | Strava 앱 Client Secret |
| `STRAVA_REFRESH_TOKEN` | 위에서 받은 refresh_token |

### 4. 첫 동기화

Actions → **Strava 동기화** → **Run workflow**.
끝나면 `data/activities.json` 이 커밋되고 대시보드에 그래프와 기록이 나타납니다.

## 로컬에서 돌려 보기

```bash
export STRAVA_CLIENT_ID=...
export STRAVA_CLIENT_SECRET=...
export STRAVA_REFRESH_TOKEN=...

python3 scripts/sync_strava.py --dry-run   # 파일을 쓰지 않고 결과만 확인
python3 scripts/sync_strava.py             # 증분 동기화
python3 scripts/sync_strava.py --full      # 전체 다시 받기
python3 -m http.server 8000                # http://localhost:8000 에서 대시보드 보기
```

> `index.html` 은 `data/activities.json` 을 `fetch` 로 읽습니다. 파일을 더블클릭해 `file://` 로 열면
> 브라우저가 읽기를 막으므로, 로컬에서는 위처럼 간단한 서버로 열어 주세요.

## 데이터 형식

`data/activities.json`

```json
{
  "synced_at": "2026-12-15T05:03:11+09:00",
  "athlete": { "id": 123456, "firstname": "...", "lastname": "..." },
  "count": 412,
  "source": "Strava API /athlete/activities",
  "activities": [
    { "id": 9876543210, "name": "점심 러닝", "sport_type": "Run", "start_date_local": "2026-12-14T12:04:00Z",
      "distance": 10240.5, "moving_time": 3412, "elapsed_time": 3500, "total_elevation_gain": 42.0,
      "average_heartrate": 148.2, "max_heartrate": 172.0, "calories": 720.0,
      "average_speed": 3.001, "max_speed": 4.12, "pr_count": 1, "achievement_count": 3, "kudos_count": 5 }
  ]
}
```

- 거리·고도는 **m**, 시간은 **초**, 심박은 **bpm** 원본 그대로입니다. 화면에서 km·m·h:mm 로 환산합니다.
- 활동 1건이 1줄이라 `git diff` 에는 새로 들어온 활동만 보입니다.
- `activities` 가 비어 있고 `synced_at` 이 `null` 이면 대시보드는 "Strava 데이터 동기화 대기 중입니다" 안내를 보여 줍니다.

## 알아 둘 점

- 증분 동기화는 마지막 활동의 14일 전부터 다시 읽어, 늦게 업로드된 활동도 잡습니다. 전체를 다시 받으려면 `--full`.
- Strava 호출 한도(15분당 200회, 하루 2,000회)에 걸리면 스크립트가 잠시 쉬었다 다시 시도합니다.
- Strava 가 새 `refresh_token` 을 발급하면(로그에 경고가 남습니다) Secrets 의 값을 바꿔 주세요.
- 저장소가 공개이므로 **대시보드와 활동 기록도 공개**됩니다. 감추고 싶은 활동은 Strava 에서 해당 활동을 비공개로 두거나 `activity:read` 권한만 주고 동기화하세요.
