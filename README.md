# strava-activities

Garmin Connect 활동을 매일 자동으로 받아 한 장짜리 대시보드로 보여 주는 저장소입니다.
(저장소 이름은 처음 만든 그대로 두었습니다.)

- 대시보드: **https://hejkozy.github.io/strava-activities/**
- 데이터: `data/activities.json` (Garmin Connect Personal API 활동 목록에서 필요한 필드만)
- 동기화: `.github/workflows/sync-garmin.yml` — 매일 05:00 KST + 수동 실행
- 스크립트: `scripts/sync_garmin.py` (파이썬 표준 라이브러리만 사용)

## Garmin Connect Personal API 요약

| 항목 | 값 |
| --- | --- |
| 베이스 URL | `https://personal.connectapi.garmin.com` |
| 토큰 교환 | `POST /personalapitoken-service/personal-api/personal-api-key/token`, 헤더 `Authorization: ApiKey <키>` |
| 토큰 응답 | **JSON 이 아니라 토큰 문자열(JWT)** 그대로. 수명 24시간, refresh token 없음 |
| 활동 목록 | `GET /activitylist-service/activities/search/activities?start=0&limit=100[&startDate=YYYY-MM-DD]` |
| 페이지 크기 | 최대 100건 (1000 을 주면 500 오류) |
| 데이터 호출 | 헤더 `Authorization: Bearer <토큰>`, `Accept: application/json` |

활동 목록 한 건에 거리·이동시간·상승고도·평균/최대 심박·케이던스·칼로리·훈련 효과가 모두 들어 있어
활동별 상세 조회 없이 대시보드를 채웁니다.

## 워크플로 파일 켜기

워크플로 파일은 GitHub App 권한(`workflows`)이 없으면 푸시할 수 없어서, 내용을 `ci/sync-garmin.yml` 에 두었습니다.
아래 둘 중 하나로 `.github/workflows/sync-garmin.yml` 자리에 옮기면 매일 자동 동기화가 시작됩니다.

- **Pickle GitHub App 에 Workflows 권한을 주고** 파일을 옮기기: GitHub → Settings → Applications → Pickle →
  Repository permissions 에서 **Workflows: Read and write** 로 바꾼 뒤(설치 화면에 뜨는 승인 버튼까지), 아래를 실행합니다.

  ```bash
  mkdir -p .github/workflows && git mv ci/sync-garmin.yml .github/workflows/sync-garmin.yml
  git commit -m "ci: Garmin 동기화 워크플로 활성화" && git push
  ```

- **웹에서 직접 만들기**: GitHub 저장소에서 **Add file → Create new file**, 이름에
  `.github/workflows/sync-garmin.yml` 을 입력하고 `ci/sync-garmin.yml` 내용을 붙여 넣은 뒤 Commit 합니다.

## 처음 한 번만 하면 되는 설정

### 1. Personal API 키 만들기

1. Garmin Connect 웹에 로그인 → 프로필 → **설정** → **Personal API Key**
2. **Create Key** → 약관 동의 → 만료 기간 선택(30일 / 90일 / 180일 / 1년) → **Create**
3. 키는 **한 번만 표시**됩니다. 바로 복사해 두세요. 잊으면 삭제 후 새로 만들어야 합니다.

> 만료일이 다가오면 Garmin 이 일주일 전쯤 메일을 보냅니다. 만료되면 동기화가 401로 멈추고
> Actions 로그에 "API 키가 거부되었습니다" 가 남습니다. 새 키를 만들어 Secret 만 바꾸면 됩니다.

### 2. 저장소 Secrets

Settings → Secrets and variables → Actions 에 아래 이름으로 저장합니다.

| 이름 | 값 |
| --- | --- |
| `GARMIN_PERSONAL_API_KEY` | 위에서 만든 Personal API 키 |

### 3. 첫 동기화

Actions → **Garmin 동기화** → **Run workflow**.
끝나면 `data/activities.json` 이 커밋되고 대시보드에 그래프와 기록이 나타납니다.

## 로컬에서 돌려 보기

```bash
export GARMIN_PERSONAL_API_KEY=...
python3 scripts/sync_garmin.py --dry-run   # 파일을 쓰지 않고 결과만 확인
python3 scripts/sync_garmin.py             # 증분 동기화
python3 scripts/sync_garmin.py --full      # 전체 다시 받기
python3 -m http.server 8000                # http://localhost:8000 에서 대시보드 보기
```

> `index.html` 은 `data/activities.json` 을 `fetch` 로 읽습니다. 파일을 더블클릭해 `file://` 로 열면
> 브라우저가 읽기를 막으므로, 로컬에서는 위처럼 간단한 서버로 열어 주세요.
> `--dry-run` 은 응답에 들어 있는 필드 이름도 함께 찍어 주므로, 필드가 예상과 다를 때 확인용으로 씁니다.

## 데이터 형식

`data/activities.json`

```json
{
  "synced_at": "2026-12-15T05:03:11+09:00",
  "athlete": { "display_name": "..." },
  "count": 412,
  "source": "Garmin Connect Personal API /activitylist-service/activities/search/activities",
  "activities": [
    { "id": "12345678901", "name": "점심 러닝", "sport_type": "running",
      "start_date_local": "2026-12-14T12:04:00", "start_date": "2026-12-14T03:04:00Z",
      "distance": 10240.5, "moving_time": 3412, "elapsed_time": 3500,
      "elevation_gain": 42.0, "average_speed": 3.001, "max_speed": 4.12,
      "average_hr": 148.2, "max_hr": 172.0, "calories": 720 }
  ]
}
```

- 거리·고도는 **m**, 시간은 **초**, 심박은 **bpm** 입니다. 화면에서 km·m·h:mm 로 환산합니다.
- `sport_type` 은 Garmin 의 `activityType.typeKey` (`running`, `trail_running`, `hiking`, `walking`, `cycling`, `strength_training` …).
  대시보드는 이를 러닝 / 하이킹·등산 / 기타 세 묶음으로 보여 줍니다.
- 활동 1건이 1줄이라 `git diff` 에는 새로 들어온 활동만 보입니다.
- `activities` 가 비어 있고 `synced_at` 이 `null` 이면 대시보드는 "Garmin 데이터 동기화 대기 중입니다" 안내를 보여 줍니다.

## 알아 둘 점

- 증분 동기화는 마지막 활동의 14일 전부터 다시 읽어, 늦게 업로드된 활동도 잡습니다. 전체를 다시 받으려면 `--full`.
- Personal API 에는 요청 한도 헤더가 없고, 응답은 캐시하지 않도록(`no-store`) 내려옵니다.
- 저장소가 공개이므로 **대시보드와 활동 기록도 공개**됩니다. 공개되면 안 되는 기록이 있으면
  Garmin Connect 에서 해당 활동을 비공개로 두거나, 공개 저장소가 아닌 곳에 배포해야 합니다.
