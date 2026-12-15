#!/usr/bin/env python3
"""Strava 활동을 내려받아 data/activities.json 을 갱신한다.

GitHub Actions(.github/workflows/sync-strava.yml)가 매일 1회 실행하고,
로컬에서는 아래처럼 직접 돌릴 수 있다.

    export STRAVA_CLIENT_ID=...
    export STRAVA_CLIENT_SECRET=...
    export STRAVA_REFRESH_TOKEN=...
    python3 scripts/sync_strava.py            # 신규 활동만 증분 수집
    python3 scripts/sync_strava.py --full     # 전체를 다시 받아 덮어쓰기
    python3 scripts/sync_strava.py --dry-run  # 파일을 쓰지 않고 결과만 확인

동작 방식
  1) /oauth/token 으로 refresh_token → access_token 갱신
  2) /api/v3/athlete/activities 를 per_page=200 으로 페이지네이션
     · 기존 데이터가 있으면 마지막 활동 14일 전부터만 받아(늦게 올라온 활동 대비) 증분 수집
     · 없으면 전체 수집(최대 40,000건)
  3) id 기준으로 병합하고 start_date 내림차순으로 정렬해 저장
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib import error, parse, request

TOKEN_URL = "https://www.strava.com/oauth/token"
API_URL = "https://www.strava.com/api/v3"
PER_PAGE = 200
MAX_PAGES = 200          # 200건 × 200페이지 = 40,000건 상한
OVERLAP_SECONDS = 14 * 86400
KST = timezone(timedelta(hours=9))

# 저장할 필드(대시보드가 쓰는 값 + 나중에 쓸 만한 값). 없는 값은 파일에서 뺀다.
KEEP_FIELDS = (
    "id", "name", "sport_type", "start_date", "start_date_local", "timezone",
    "distance", "moving_time", "elapsed_time", "total_elevation_gain",
    "elevation_high", "elevation_low", "average_speed", "max_speed",
    "average_cadence", "average_heartrate", "max_heartrate", "has_heartrate",
    "calories", "kilojoules", "suffer_score", "pr_count", "achievement_count",
    "kudos_count", "comment_count", "athlete_count", "trainer", "commute",
    "manual", "workout_type", "private",
)
FLOAT_ROUND = {
    "distance": 1, "total_elevation_gain": 1, "elevation_high": 1, "elevation_low": 1,
    "average_speed": 3, "max_speed": 3, "average_cadence": 1,
    "average_heartrate": 1, "max_heartrate": 1, "calories": 1, "kilojoules": 1, "suffer_score": 1,
}

DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "activities.json"


def log(msg: str) -> None:
    print(f"[sync] {msg}", flush=True)


def need_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(
            f"[sync] 환경 변수 {name} 가 비어 있습니다. "
            "저장소 Settings → Secrets and variables → Actions 에 "
            "STRAVA_CLIENT_ID / STRAVA_CLIENT_SECRET / STRAVA_REFRESH_TOKEN 을 추가해 주세요."
        )
    return value


def post_form(url: str, data: dict) -> dict:
    body = parse.urlencode(data).encode()
    req = request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
    )
    with request.urlopen(req, timeout=45) as res:
        return json.loads(res.read().decode("utf-8"))


def get_json(url: str, token: str) -> tuple[dict | list, dict]:
    """GET 요청. 429/5xx 는 짧게 기다렸다 다시 시도한다."""
    last_err = None
    for attempt in range(1, 4):
        req = request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        try:
            with request.urlopen(req, timeout=60) as res:
                return json.loads(res.read().decode("utf-8")), dict(res.headers)
        except error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            last_err = f"HTTP {exc.code}: {detail}"
            if exc.code == 401:
                raise SystemExit(
                    "[sync] Strava 인증이 거부되었습니다(401). refresh_token 이 만료·폐기되었는지 확인해 "
                    "새 토큰으로 Secrets 를 갱신해 주세요. " + detail
                )
            if exc.code in (429, 500, 502, 503, 504) and attempt < 3:
                wait = 20 * attempt
                log(f"Strava 응답 {exc.code} · {wait}초 후 재시도")
                time.sleep(wait)
                continue
            raise SystemExit(f"[sync] Strava API 오류 - {last_err}")
        except error.URLError as exc:
            last_err = str(exc.reason)
            if attempt < 3:
                log(f"네트워크 오류({last_err}) · 재시도")
                time.sleep(10 * attempt)
                continue
            raise SystemExit(f"[sync] 네트워크 오류 - {last_err}")
    raise SystemExit(f"[sync] Strava API 호출 실패 - {last_err}")


def refresh_access_token() -> tuple[str, dict]:
    payload = post_form(
        TOKEN_URL,
        {
            "client_id": need_env("STRAVA_CLIENT_ID"),
            "client_secret": need_env("STRAVA_CLIENT_SECRET"),
            "grant_type": "refresh_token",
            "refresh_token": need_env("STRAVA_REFRESH_TOKEN"),
        },
    )
    token = payload.get("access_token")
    if not token:
        raise SystemExit(f"[sync] access_token 을 받지 못했습니다: {payload}")
    new_refresh = payload.get("refresh_token")
    if new_refresh and new_refresh != os.environ.get("STRAVA_REFRESH_TOKEN", "").strip():
        log(
            "주의: Strava 가 refresh_token 을 새로 발급했습니다. "
            "저장소 Secrets 의 STRAVA_REFRESH_TOKEN 을 새 값으로 바꿔 주세요(값은 로그에 남기지 않습니다)."
        )
    expires = payload.get("expires_at")
    if expires:
        log(f"access_token 갱신 완료 (만료 {datetime.fromtimestamp(expires, KST):%Y-%m-%d %H:%M} KST)")
    return token, payload.get("athlete") or {}


def clean(activity: dict) -> dict:
    out: dict = {}
    for key in KEEP_FIELDS:
        value = activity.get(key)
        if value is None:
            continue
        if key in FLOAT_ROUND and isinstance(value, (int, float)):
            value = round(float(value), FLOAT_ROUND[key])
        out[key] = value
    sport = out.get("sport_type") or activity.get("type")
    if sport:
        out["sport_type"] = sport
    if "start_date_local" not in out and activity.get("start_date"):
        out["start_date_local"] = activity["start_date"]
    return out


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def newest_epoch(activities: list[dict]) -> int | None:
    newest = None
    for act in activities:
        stamp = parse_time(act.get("start_date") or act.get("start_date_local"))
        if stamp and (newest is None or stamp > newest):
            newest = stamp
    return int(newest.timestamp()) if newest else None


def load_store(path: Path) -> dict:
    if not path.exists():
        return {"synced_at": None, "athlete": None, "activities": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"[sync] {path} 를 읽지 못했습니다(JSON 오류): {exc}")
    if not isinstance(raw, dict):
        raise SystemExit(f"[sync] {path} 형식이 올바르지 않습니다(최상위가 객체가 아님).")
    activities = raw.get("activities") or []
    if not isinstance(activities, list):
        raise SystemExit(f"[sync] {path} 의 activities 가 배열이 아닙니다.")
    return {"synced_at": raw.get("synced_at"), "athlete": raw.get("athlete"), "activities": activities}


def fetch_activities(token: str, after: int | None) -> list[dict]:
    collected: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        query = {"per_page": PER_PAGE, "page": page}
        if after:
            query["after"] = after
        batch, headers = get_json(f"{API_URL}/athlete/activities?{parse.urlencode(query)}", token)
        if isinstance(batch, dict):  # 오류 응답
            raise SystemExit(f"[sync] 예상치 못한 응답: {batch}")
        if not batch:
            log(f"{page}페이지: 0건 · 수집 끝")
            break
        collected.extend(batch)
        log(f"{page}페이지: {len(batch)}건 (누적 {len(collected)}건)")
        if len(batch) < PER_PAGE:
            break
        remaining = (headers.get("X-RateLimit-Remaining") or headers.get("x-ratelimit-remaining") or "").strip()
        if remaining.isdigit() and int(remaining) <= 5:
            log("호출 한도가 거의 찼습니다. 잠시 쉽니다.")
            time.sleep(90)
    else:
        log(f"페이지 상한({MAX_PAGES})에 닿아 수집을 멈췄습니다. --full 로 다시 실행해 보세요.")
    return collected


def dump_json(payload: dict) -> str:
    """활동 1건 = 1줄. git diff 가 새 활동만 보여 주도록."""
    activities = payload.get("activities") or []
    head = {k: v for k, v in payload.items() if k != "activities"}
    lines = ["{"]
    for key, value in head.items():
        lines.append(f"  {json.dumps(key, ensure_ascii=False)}: {json.dumps(value, ensure_ascii=False)},")
    lines.append('  "activities": [')
    for idx, act in enumerate(activities):
        body = json.dumps(act, ensure_ascii=False, separators=(", ", ": "))
        tail = "," if idx < len(activities) - 1 else ""
        lines.append("    " + body + tail)
    lines.append("  ]")
    lines.append("}")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Strava 활동을 data/activities.json 으로 동기화")
    parser.add_argument("--data", default=str(DATA_PATH), help="저장할 JSON 경로")
    parser.add_argument("--full", action="store_true", help="증분이 아니라 전체를 다시 받기")
    parser.add_argument("--dry-run", action="store_true", help="파일을 쓰지 않고 결과만 출력")
    args = parser.parse_args()

    path = Path(args.data)
    store = load_store(path)
    by_id = {str(act.get("id")): act for act in store["activities"] if act.get("id") is not None}

    after = None
    if not args.full and store["activities"]:
        newest = newest_epoch(store["activities"])
        if newest:
            after = newest - OVERLAP_SECONDS
    if after:
        log(f"기존 {len(by_id)}건 · {datetime.fromtimestamp(after, KST):%Y-%m-%d} 이후 증분 수집")
    else:
        log(f"기존 {len(by_id)}건 · 전체 수집")

    token, athlete = refresh_access_token()
    fetched = fetch_activities(token, after)

    added = 0
    for raw in fetched:
        act = clean(raw)
        key = str(act.get("id"))
        if key in by_id:
            merged = dict(by_id[key])
            merged.update({k: v for k, v in act.items() if v is not None})
            by_id[key] = merged
        else:
            by_id[key] = act
            added += 1

    merged_list = sorted(
        by_id.values(),
        key=lambda a: (a.get("start_date") or a.get("start_date_local") or "", str(a.get("id"))),
        reverse=True,
    )

    athlete_info = {}
    for key in ("id", "firstname", "lastname", "username", "city", "country"):
        value = (athlete or {}).get(key)
        if value:
            athlete_info[key] = value
    if not athlete_info and isinstance(store.get("athlete"), dict):
        athlete_info = store["athlete"]

    payload = {
        "synced_at": datetime.now(timezone.utc).astimezone(KST).isoformat(timespec="seconds"),
        "athlete": athlete_info or None,
        "count": len(merged_list),
        "source": "Strava API /athlete/activities",
        "activities": merged_list,
    }
    text = dump_json(payload)

    log(f"수집 {len(fetched)}건 · 신규 {added}건 · 전체 {len(merged_list)}건")

    if args.dry_run:
        log("--dry-run 이라 파일을 쓰지 않았습니다.")
        return 0

    path.parent.mkdir(parents=True, exist_ok=True)
    previous = path.read_text(encoding="utf-8") if path.exists() else ""
    if previous == text:
        log("변경 없음 · 파일을 그대로 둡니다.")
        return 0
    path.write_text(text, encoding="utf-8")
    log(f"저장 완료 → {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
