#!/usr/bin/env python3
"""Garmin Connect Personal API 에서 활동을 받아 data/activities.json 을 갱신한다.

GitHub Actions(.github/workflows/sync-garmin.yml)가 매일 1회 실행하고,
로컬에서는 아래처럼 직접 돌릴 수 있다.

    export GARMIN_PERSONAL_API_KEY=...
    python3 scripts/sync_garmin.py              # 신규 활동만 증분 수집
    python3 scripts/sync_garmin.py --full       # 전체를 다시 받기
    python3 scripts/sync_garmin.py --dry-run    # 파일을 쓰지 않고 결과만 확인

Personal API 동작 (2026-12 확인)
  1) Personal API 키를 액세스 토큰으로 교환한다.
       POST https://personal.connectapi.garmin.com
            /personalapitoken-service/personal-api/personal-api-key/token
       Authorization: ApiKey <키>
       → 응답 본문이 JSON 이 아니라 **토큰 문자열(JWT) 그대로**
     토큰 수명은 24시간이고 refresh token 은 없다. 필요할 때 다시 교환하면 된다.
  2) 데이터 조회는 Authorization: Bearer <토큰>
       GET /activitylist-service/activities/search/activities?start=0&limit=100[&startDate=YYYY-MM-DD]
     페이지당 최대 100건(1000 은 500 오류), 최신 활동부터 내려온다.
  3) 활동 1건에 거리·시간·상승고도·평균/최대 심박·케이던스·칼로리 등이 이미 들어 있어
     활동별 상세 조회 없이 목록만으로 대시보드를 채울 수 있다.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from http import client as http_client
from pathlib import Path
from urllib import error, parse, request

BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
ACTIVITIES_PATH = "/activitylist-service/activities/search/activities"
PROFILE_PATH = "/userprofile-service/userprofile/settings"

PAGE_SIZE = 100          # Personal API 최대 페이지 크기
MAX_PAGES = 300          # 100 × 300 = 30,000건 상한
OVERLAP_DAYS = 14        # 증분 동기화 때 겹쳐 읽는 기간
KST = timezone(timedelta(hours=9))

# --- 재시도 정책 -----------------------------------------------------------
# 가민 서버가 잠깐 502/503/504 를 돌려주는 일이 있다. 2026-12-16 09:02Z 자동 실행이
# 토큰 교환에서 504 를 받고 3회 만에 포기해 실패 메일이 갔다. 같은 일이 다시 있어도
# 몇 분 안에 스스로 회복하도록 시도 횟수를 넉넉히 둔다.
RETRY_STATUS = frozenset((408, 425, 429, 500, 502, 503, 504))
RETRY_DELAYS = (10, 20, 40, 60, 90)   # 합계 220초 · 최대 6회 시도
REQUEST_TIMEOUT = 60                  # 요청 1회 타임아웃(초)
RETRY_BUDGET = 600                    # 한 실행에서 재시도로 기다릴 수 있는 총 시간(초)
RUN_DEADLINE = 900                    # 시작 후 이 시간(초)을 넘기면 재시도를 멈춘다 (워크플로 20분 안전선)

_STARTED = time.monotonic()
_RETRY_SPENT = 0.0

DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "activities.json"


def log(msg: str) -> None:
    print(f"[garmin] {msg}", flush=True)


def need_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(
            f"[garmin] 환경 변수 {name} 가 비어 있습니다. "
            "저장소 Settings → Secrets and variables → Actions 에 "
            "GARMIN_PERSONAL_API_KEY 를 추가해 주세요."
        )
    return value


def retry_wait(attempt: int, retry_after: str | None = None) -> float | None:
    """다음 재시도까지 기다릴 초. 기다리면 안 되는 상황(한도 초과)이면 None."""
    global _RETRY_SPENT
    wait = float(RETRY_DELAYS[min(attempt - 1, len(RETRY_DELAYS) - 1)])
    if retry_after:
        try:
            hinted = float(str(retry_after).strip())
        except (TypeError, ValueError):
            hinted = 0.0
        if 0 < hinted <= 120:          # 서버가 알려 준 대기 시간을 존중한다
            wait = max(wait, hinted)
    if _RETRY_SPENT + wait > RETRY_BUDGET:
        log(f"재시도 대기 한도({RETRY_BUDGET:.0f}초)에 닿아 더 기다리지 않습니다.")
        return None
    if time.monotonic() - _STARTED + wait > RUN_DEADLINE:
        log(f"실행 시간 한도({RUN_DEADLINE:.0f}초)에 닿아 더 기다리지 않습니다.")
        return None
    _RETRY_SPENT += wait
    return wait


def http(method: str, url: str, headers: dict, body: bytes | None = None, tries: int | None = None):
    tries = max(1, tries if tries is not None else len(RETRY_DELAYS) + 1)
    retries = tries - 1
    last = None
    for attempt in range(1, tries + 1):
        req = request.Request(url, data=body, method=method, headers=headers)
        try:
            with request.urlopen(req, timeout=REQUEST_TIMEOUT) as res:
                return res.read(), res.headers, res.status
        except error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")[:400]
            last = (exc.code, text)
            if exc.code not in RETRY_STATUS or attempt >= tries:
                return None, exc.headers, exc.code
            wait = retry_wait(attempt, exc.headers.get("Retry-After") if exc.headers else None)
            if wait is None:
                return None, exc.headers, exc.code
            log(f"응답 {exc.code} · {wait:.0f}초 후 재시도 ({attempt}/{retries})")
            time.sleep(wait)
        except (error.URLError, TimeoutError, ConnectionError, http_client.HTTPException) as exc:
            reason = getattr(exc, "reason", None) or exc
            last = ("network", str(reason))
            if attempt >= tries:
                raise SystemExit(f"[garmin] 네트워크 오류 - {reason}")
            wait = retry_wait(attempt)
            if wait is None:
                raise SystemExit(f"[garmin] 네트워크 오류 - {reason}")
            log(f"네트워크 오류({reason}) · {wait:.0f}초 후 재시도 ({attempt}/{retries})")
            time.sleep(wait)
    code, text = last if last else ("?", "")
    raise SystemExit(f"[garmin] 요청 실패 {code} - {text}")


def obtain_token(api_key: str) -> str:
    body, headers, status = http(
        "POST",
        BASE_URL + TOKEN_PATH,
        {
            "Authorization": f"ApiKey {api_key}",
            "Accept": "*/*",
            "Content-Length": "0",
        },
        body=b"",
    )
    if status == 401 or status == 403:
        raise SystemExit(
            "[garmin] API 키가 거부되었습니다."
            f" ({status}) Personal API 키가 만료·삭제되지 않았는지 확인하고, "
            "새 키를 만들어 Secrets 의 GARMIN_PERSONAL_API_KEY 를 갱신해 주세요."
        )
    if body is None:
        raise SystemExit(
            f"[garmin] 토큰 교환 실패 ({status}) · {len(RETRY_DELAYS) + 1}회 시도 후 중단"
        )
    token = body.decode("utf-8", "replace").strip().strip('"')
    if not token or token.startswith("{"):
        raise SystemExit(f"[garmin] 토큰 응답을 해석하지 못했습니다: {token[:200]}")
    return token


def get_json(path: str, token: str, params: dict | None = None):
    url = BASE_URL + path + ("?" + parse.urlencode(params) if params else "")
    body, headers, status = http(
        "GET", url, {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    )
    if status == 401:
        raise SystemExit("[garmin] 토큰이 거부되었습니다(401). API 키를 새로 발급해 주세요.")
    if body is None:
        raise SystemExit(f"[garmin] 조회 실패 {status} - {path}")
    if not body:
        return None
    try:
        return json.loads(body.decode("utf-8"))
    except json.JSONDecodeError:
        raise SystemExit(f"[garmin] JSON 이 아닌 응답 - {path}: {body[:200]!r}")


# --------------------------------------------------------------------------
# 저장 필드
# --------------------------------------------------------------------------
# (저장 이름, 원본 후보 키들, 숫자 반올림 자리)
FIELD_MAP = (
    ("sport_type", ("activityTypeKey", "sportTypeKey", "typeKey"), None),
    ("date_local", ("startTimeLocal",), None),
    ("date_utc", ("startTimeGMT",), None),
    ("distance", ("distance",), 1),
    ("moving_time", ("movingDuration", "duration"), 0),
    ("elapsed_time", ("elapsedDuration", "duration"), 0),
    ("elevation_gain", ("elevationGain", "totalElevationGain"), 1),
    ("elevation_loss", ("elevationLoss",), 1),
    ("average_speed", ("averageSpeed",), 3),
    ("max_speed", ("maxSpeed",), 3),
    ("average_hr", ("averageHR", "avgHR"), 1),
    ("max_hr", ("maxHR",), 1),
    ("calories", ("calories",), 0),
    ("cadence", (
        "averageRunningCadenceInStepsPerMinute",
        "averageBikingCadenceInRevPerMinute",
        "averageBikingCadenceInRpm",
    ), 1),
    ("aerobic_te", ("aerobicTrainingEffect",), 1),
    ("anaerobic_te", ("anaerobicTrainingEffect",), 1),
    ("training_load", ("activityTrainingLoad",), 1),
    ("steps", ("steps",), 0),
)

KEEP_RAW = ("activityName", "activityId", "activityType")


def num(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.replace(",", ""))
        except ValueError:
            return None
    return None


def clean(raw: dict) -> dict | None:
    """Garmin 활동 1건 → 대시보드가 쓰는 최소 필드."""
    if not isinstance(raw, dict):
        return None
    activity_id = raw.get("activityId") or raw.get("activityID")
    if activity_id is None:
        return None

    sport = ""
    atype = raw.get("activityType")
    if isinstance(atype, dict):
        sport = str(atype.get("typeKey") or atype.get("typeId") or "")
    elif isinstance(atype, str):
        sport = atype
    if not sport:
        sport = str(raw.get("activityTypeKey") or "")

    out: dict = {"id": str(activity_id), "sport_type": sport or "other"}
    name = raw.get("activityName")
    if isinstance(name, str) and name.strip():
        out["name"] = name.strip()[:200]

    for key, candidates, digits in FIELD_MAP:
        if key == "sport_type":
            continue
        for cand in candidates:
            value = raw.get(cand)
            if value is None:
                continue
            if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip()):
                if digits is None:
                    out[key] = value
                else:
                    n = num(value)
                    if n is not None:
                        out[key] = round(n, digits) if digits else int(round(n))
                break

    # startTimeLocal 은 "2026-12-14 07:12:33" 형태의 로컬 벽시계 시각
    local = out.get("date_local")
    if isinstance(local, str):
        out["start_date_local"] = local.replace(" ", "T")
    gmt = out.get("date_utc")
    if isinstance(gmt, str):
        out["start_date"] = gmt.replace(" ", "T") + "Z"
    out.pop("date_local", None)
    out.pop("date_utc", None)
    if "start_date_local" not in out and "start_date" in out:
        out["start_date_local"] = out["start_date"].rstrip("Z")

    # 0 으로만 채워진 값은 파일을 키우기만 하므로 뺀다
    for key in ("cadence", "aerobic_te", "anaerobic_te", "training_load", "steps", "elevation_loss"):
        if out.get(key) in (0, 0.0):
            out.pop(key, None)
    return out


# --------------------------------------------------------------------------
# 저장소 읽기/쓰기
# --------------------------------------------------------------------------
def load_store(path: Path) -> dict:
    if not path.exists():
        return {"synced_at": None, "athlete": None, "activities": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"[garmin] {path} 를 읽지 못했습니다(JSON 오류): {exc}")
    if not isinstance(raw, dict):
        raise SystemExit(f"[garmin] {path} 형식이 올바르지 않습니다.")
    activities = raw.get("activities") or []
    if not isinstance(activities, list):
        raise SystemExit(f"[garmin] {path} 의 activities 가 배열이 아닙니다.")
    return {"synced_at": raw.get("synced_at"), "athlete": raw.get("athlete"), "activities": activities}


def parse_local(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip().replace(" ", "T")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(text[:26], fmt)
        except ValueError:
            continue
    return None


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
        lines.append("    " + body + ("," if idx < len(activities) - 1 else ""))
    lines.append("  ]")
    lines.append("}")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# 수집
# --------------------------------------------------------------------------
def fetch_activities(token: str, start_date: str | None, dry_run: bool) -> list[dict]:
    collected: list[dict] = []
    for page in range(MAX_PAGES):
        params = {"start": page * PAGE_SIZE, "limit": PAGE_SIZE}
        if start_date:
            params["startDate"] = start_date
        batch = get_json(ACTIVITIES_PATH, token, params)
        if not batch:
            log(f"{page + 1}페이지: 0건 · 수집 끝")
            break
        if not isinstance(batch, list):
            raise SystemExit(f"[garmin] 예상치 못한 응답 형식: {str(batch)[:200]}")
        if dry_run and page == 0:
            log("응답 필드 예시: " + ", ".join(sorted(batch[0].keys()))[:600])
        collected.extend(batch)
        log(f"{page + 1}페이지: {len(batch)}건 (누적 {len(collected)}건)")
        if len(batch) < PAGE_SIZE:
            break
    else:
        log(f"페이지 상한({MAX_PAGES})에 닿았습니다. --full 로 다시 시도해 보세요.")
    return collected


def main() -> int:
    parser = argparse.ArgumentParser(description="Garmin Connect Personal API → data/activities.json")
    parser.add_argument("--data", default=str(DATA_PATH), help="저장할 JSON 경로")
    parser.add_argument("--full", action="store_true", help="증분이 아니라 전체를 다시 받기")
    parser.add_argument("--dry-run", action="store_true", help="파일을 쓰지 않고 결과만 출력")
    args = parser.parse_args()

    path = Path(args.data)
    store = load_store(path)
    by_id = {str(a.get("id")): a for a in store["activities"] if a.get("id")}

    start_date = None
    if not args.full and store["activities"]:
        newest = max(
            (d for d in (parse_local(a.get("start_date_local")) for a in store["activities"]) if d),
            default=None,
        )
        if newest:
            start_date = (newest - timedelta(days=OVERLAP_DAYS)).strftime("%Y-%m-%d")
    if start_date:
        log(f"기존 {len(by_id)}건 · {start_date} 이후 증분 수집")
    else:
        log(f"기존 {len(by_id)}건 · 전체 수집")

    token = obtain_token(need_env("GARMIN_PERSONAL_API_KEY"))
    log("액세스 토큰 발급 완료 (수명 24시간)")
    fetched = fetch_activities(token, start_date, args.dry_run)

    added = 0
    for raw in fetched:
        act = clean(raw)
        if not act:
            continue
        key = act["id"]
        if key in by_id:
            merged = dict(by_id[key])
            merged.update({k: v for k, v in act.items() if v not in (None, "")})
            by_id[key] = merged
        else:
            by_id[key] = act
            added += 1

    merged_list = sorted(
        by_id.values(),
        key=lambda a: (a.get("start_date_local") or a.get("start_date") or "", str(a.get("id"))),
        reverse=True,
    )

    athlete = {}
    if isinstance(store.get("athlete"), dict):
        athlete = store["athlete"]
    try:
        profile = get_json(PROFILE_PATH, token)
    except SystemExit as exc:
        # 프로필은 없어도 활동 데이터는 쓸 수 있으므로 여기서 실행을 끝내지 않는다
        log(f"프로필 조회를 건너뜁니다 - {exc}")
        profile = None
    if isinstance(profile, dict):
        for src, dst in (
            ("displayName", "display_name"), ("fullName", "full_name"),
            ("userName", "username"), ("timeZone", "timezone"),
        ):
            if profile.get(src):
                athlete[dst] = profile[src]

    payload = {
        "synced_at": datetime.now(timezone.utc).astimezone(KST).isoformat(timespec="seconds"),
        "athlete": athlete or None,
        "count": len(merged_list),
        "source": "Garmin Connect Personal API /activitylist-service/activities/search/activities",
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
