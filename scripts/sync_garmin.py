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
  4) 위치 정보: 목록 응답에 있으면 locationName / startLatitude / startLongitude /
     endLatitude / endLongitude 를 함께 저장한다.
  5) GPS 트랙(2026-12 추가): hiking · mountaineering · trail_running 활동은
       GET /activity-service/activity/{id}/details          (geoPolylineDTO.polyline)
       GET /download-service/files/activity/{id}            (ZIP 안의 .fit 파일 — 문서화된 경로)
       GET /download-service/export/gpx/activity/{id}       (GPX, 대체 경로)
     를 차례로 시도해 좌표를 최대 250점으로 줄여 data/tracks/{id}.json 에 저장한다.
     Personal API 가 해당 경로를 막으면(401/403/404 등) 그 경로만 조용히 끄고
     위치·좌표 등 나머지 동기화는 그대로 끝낸다.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta, timezone
from http import client as http_client
from pathlib import Path
from urllib import error, parse, request

BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
ACTIVITIES_PATH = "/activitylist-service/activities/search/activities"
PROFILE_PATH = "/userprofile-service/userprofile/settings"
ACTIVITY_DETAIL_PATH = "/activity-service/activity/{id}/details"
ACTIVITY_FIT_PATH = "/download-service/files/activity/{id}"
ACTIVITY_GPX_PATH = "/download-service/export/gpx/activity/{id}"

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
TRACKS_DIR = DATA_PATH.parent / "tracks"

# --- GPS 트랙 수집 설정 -------------------------------------------------------
TRACK_SPORTS = frozenset(("hiking", "mountaineering", "trail_running"))
TRACK_MIN_DATE = "2026-01-01"       # 이 날짜 이후 활동만 트랙을 받는다
TRACK_MAX_POINTS = 250               # 활동 1건당 저장하는 최대 좌표 수(첫·끝점 포함)
TRACK_MAX_PER_RUN = 60               # 한 실행에서 새로 받는 트랙 상한
TRACK_SLEEP = 0.35                   # 활동 사이 대기(초) — 서버에 부담을 주지 않게
DIAG_PATTERN = re.compile(r"lat|lon|loc|start|end|gps|poly|track|route|map", re.I)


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
    ("location_name", ("locationName",), None),
    ("start_lat", ("startLatitude",), 5),
    ("start_lon", ("startLongitude",), 5),
    ("end_lat", ("endLatitude",), 5),
    ("end_lon", ("endLongitude",), 5),
)

COORD_KEYS = ("start_lat", "start_lon", "end_lat", "end_lon")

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
    # 좌표 0.0 은 "좌표 없음"과 같으므로 버린다
    for key in COORD_KEYS:
        if out.get(key) == 0 or out.get(key) == 0.0:
            out.pop(key, None)
    if isinstance(out.get("location_name"), str):
        out["location_name"] = out["location_name"].strip()[:120]
        if not out["location_name"]:
            out.pop("location_name")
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


# --------------------------------------------------------------------------
# 진단 로그
# --------------------------------------------------------------------------
def _short(value, limit: int = 60) -> str:
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            text = repr(value)
    text = text.replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def log_list_diagnostics(fetched: list) -> None:
    """목록 응답에 어떤 위치·좌표·트랙 관련 필드가 오는지 이름만 찍는다(비밀값 없음)."""
    dicts = [r for r in fetched if isinstance(r, dict)]
    if not dicts:
        return

    # 1) 필드별 채워진 건수
    counts: dict[str, int] = {}
    for raw in dicts:
        for key, value in raw.items():
            if DIAG_PATTERN.search(key) and value not in (None, "", [], {}):
                counts[key] = counts.get(key, 0) + 1
    if counts:
        summary = ", ".join(f"{k}={v}/{len(dicts)}" for k, v in sorted(counts.items()))
        log(f"목록 응답 위치 관련 필드: {summary}")
    else:
        log("목록 응답에 위치·좌표 관련 필드가 없습니다.")

    # 2) 트랙 종목 첫 활동 하나는 전체 키와 관련 키 샘플을 보여 준다
    sample = None
    for raw in dicts:
        atype = raw.get("activityType")
        sport = atype.get("typeKey") if isinstance(atype, dict) else str(atype or raw.get("activityTypeKey") or "")
        if sport in TRACK_SPORTS:
            sample = (sport, raw)
            break
    if sample is None:
        sample = ("(트랙 종목 없음)", dicts[0])
    sport, raw = sample
    log(f"진단 샘플[{sport}] id={raw.get('activityId') or raw.get('activityID')} 키={sorted(raw.keys())}")
    rel = {k: v for k, v in raw.items() if DIAG_PATTERN.search(k)}
    for key in sorted(rel):
        log(f"  {key} = {_short(rel[key])}")
    for key in ("hasGps", "privacyType", "activityType", "eventType", "activityId"):
        if key in raw and key not in rel:
            log(f"  {key} = {_short(raw[key])}")


# --------------------------------------------------------------------------
# GPS 트랙
# --------------------------------------------------------------------------
def _coord(lat, lon):
    a, b = num(lat), num(lon)
    if a is None or b is None:
        return None
    if not (-90.0 <= a <= 90.0 and -180.0 <= b <= 180.0):
        return None
    if a == 0 and b == 0:
        return None
    return (round(a, 5), round(b, 5))


def downsample(points: list, max_points: int = TRACK_MAX_POINTS) -> list:
    """첫점과 끝점을 지키며 고르게 줄인다."""
    n = len(points)
    if n <= max_points:
        return points
    if max_points <= 2:
        return [points[0], points[-1]][:max_points]
    step = (n - 1) / (max_points - 1)
    picked = []
    last_idx = -1
    for i in range(max_points):
        idx = min(n - 1, int(round(i * step)))
        if idx != last_idx:
            picked.append(points[idx])
            last_idx = idx
    return picked


def polyline_from_details(data) -> tuple[list, dict]:
    """details 응답에서 좌표 목록과 geoPolylineDTO 끝점 정보를 꺼낸다."""
    if not isinstance(data, dict):
        return [], {}
    geo = data.get("geoPolylineDTO")
    pts: list = []
    if isinstance(geo, dict):
        poly = geo.get("polyline")
        if isinstance(poly, list):
            for item in poly:
                if isinstance(item, dict):
                    c = _coord(item.get("lat"), item.get("lon"))
                    if c:
                        pts.append(c)
    if not pts:
        # 일부 응답은 metricDescriptors 의 directLatitude/directLongitude 로 준다
        descs = data.get("metricDescriptors")
        rows = data.get("activityDetailMetrics")
        if isinstance(descs, list) and isinstance(rows, list):
            idx_lat = idx_lon = None
            for d in descs:
                if isinstance(d, dict):
                    if d.get("key") == "directLatitude":
                        idx_lat = d.get("metricsIndex")
                    elif d.get("key") == "directLongitude":
                        idx_lon = d.get("metricsIndex")
            if idx_lat is not None and idx_lon is not None:
                for row in rows:
                    m = row.get("metrics") if isinstance(row, dict) else None
                    if isinstance(m, list) and max(idx_lat, idx_lon) < len(m):
                        c = _coord(m[idx_lat], m[idx_lon])
                        if c:
                            pts.append(c)
    ends = {}
    if isinstance(geo, dict):
        sp = geo.get("startPoint")
        ep = geo.get("endPoint")
        if isinstance(sp, dict):
            c = _coord(sp.get("lat"), sp.get("lon"))
            if c:
                ends["start"] = c
        if isinstance(ep, dict):
            c = _coord(ep.get("lat"), ep.get("lon"))
            if c:
                ends["end"] = c
    return pts, ends


def points_from_gpx(body: bytes) -> list:
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return []
    pts: list = []
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "trkpt" or tag == "rtept":
            c = _coord(el.get("lat"), el.get("lon"))
            if c:
                pts.append(c)
    return pts


def fit_bytes_from_download(body: bytes):
    """다운로드 응답(ZIP 또는 FIT 원본)에서 FIT 파일 바이트를 꺼낸다."""
    if not body:
        return None
    if body[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(body)) as zf:
                names = [n for n in zf.namelist() if n.lower().endswith(".fit")]
                if not names:
                    names = [n for n in zf.namelist() if not n.endswith("/")]
                if not names:
                    return None
                names.sort(key=len)
                return zf.read(names[0])
        except (zipfile.BadZipFile, KeyError, OSError, RuntimeError):
            return None
    if len(body) > 12 and body[8:12] == b".FIT":
        return body
    return None


def _fit_record_point(data: bytes, pos: int, fields: list, endian: str, skip_ts: bool = False):
    lat = lon = None
    p = pos
    for fnum, fsize, _bt in fields:
        if skip_ts and fnum == 253:
            continue          # 압축 타임스탬프 메시지에는 253(타임스탬프) 필드가 빠진다
        if fnum == 0 and fsize == 4:
            lat = int.from_bytes(data[p:p + 4], endian, signed=True)
        elif fnum == 1 and fsize == 4:
            lon = int.from_bytes(data[p:p + 4], endian, signed=True)
        p += fsize
    if lat is None or lon is None:
        return None
    if lat == 0x7FFFFFFF or lon == 0x7FFFFFFF:
        return None          # FIT 의 "값 없음"
    return _coord(lat * (180.0 / 2147483648.0), lon * (180.0 / 2147483648.0))


def points_from_fit(data: bytes) -> list:
    """FIT 파일 바이트에서 record 메시지(global 20)의 (lat, lon) 목록을 꺼낸다. 표준 라이브러리만 사용."""
    if not data or len(data) < 12:
        return []
    hdr_size = data[0]
    if hdr_size not in (12, 14) or data[8:12] != b".FIT":
        return []
    data_size = int.from_bytes(data[4:8], "little")
    pos = hdr_size
    end = min(len(data), pos + data_size)
    defs: dict = {}
    pts: list = []
    while pos < end:
        hdr = data[pos]
        pos += 1
        if hdr & 0x80:
            # 압축 타임스탬프 헤더: 로컬 메시지 타입 2비트, 오프셋 5비트
            local = (hdr >> 5) & 0x03
            d = defs.get(local)
            if not d:
                break
            endian, gnum, fields, dev_bytes = d
            total = sum(sz for fnum, sz, _ in fields if fnum != 253) + dev_bytes
            if pos + total > end:
                break
            if gnum == 20:
                c = _fit_record_point(data, pos, fields, endian, skip_ts=True)
                if c:
                    pts.append(c)
            pos += total
        elif hdr & 0x40:
            # 정의 메시지
            local = hdr & 0x0F
            dev_flag = bool(hdr & 0x20)
            # 정의 메시지: 예약(1) 구조(1) 전역 메시지 번호(2) 필드 수(1)
            if pos + 5 > end:
                break
            arch = data[pos + 1]
            endian = "big" if arch else "little"
            gnum = int.from_bytes(data[pos + 2:pos + 4], endian)
            n = data[pos + 4]
            pos += 5
            if pos + 3 * n > end:
                break
            fields = []
            for _ in range(n):
                fields.append((data[pos], data[pos + 1], data[pos + 2] & 0x1F))
                pos += 3
            dev_bytes = 0
            if dev_flag:
                if pos >= end:
                    break
                nd = data[pos]
                pos += 1
                for _ in range(nd):
                    if pos + 3 > end:
                        break
                    dev_bytes += data[pos + 1]
                    pos += 3
            defs[local] = (endian, gnum, fields, dev_bytes)
        else:
            # 데이터 메시지
            local = hdr & 0x0F
            d = defs.get(local)
            if not d:
                break
            endian, gnum, fields, dev_bytes = d
            total = sum(sz for _, sz, _ in fields) + dev_bytes
            if pos + total > end:
                break
            if gnum == 20:
                c = _fit_record_point(data, pos, fields, endian)
                if c:
                    pts.append(c)
            pos += total
    return pts


def _auth_headers(token: str, accept: str) -> dict:
    return {"Authorization": f"Bearer {token}", "Accept": accept}


def _status_summary(headers) -> str:
    if not headers:
        return ""
    ctype = headers.get("Content-Type", "") if hasattr(headers, "get") else ""
    return f" content-type={ctype}" if ctype else ""


def _track_get(token: str, url: str, accept: str):
    """트랙 조회 1회. 재시도 없이 (status, body, headers) 를 돌려주고 예외를 올리지 않는다."""
    try:
        return http("GET", url, _auth_headers(token, accept), tries=1)
    except SystemExit as exc:
        log(f"트랙 요청 중단 - {exc}")
        return None, None, "network"


def fetch_tracks(token: str, by_id: dict, tracks_dir: Path, max_per_run: int) -> dict:
    """hiking/mountaineering/trail_running 활동의 GPS 트랙을 받아 by_id 와 tracks_dir 에 반영한다.

    경로 우선순위: details(JSON polyline) → files/activity(FIT ZIP) → export/gpx(GPX).
    어떤 실패도 예외로 올리지 않는다(전체 동기화는 계속). 반환값은 실행 통계 dict.
    """
    stats = {
        "candidates": 0, "saved": 0, "from_details": 0, "from_fit": 0, "from_gpx": 0,
        "no_points": 0, "errors": 0, "statuses": {},
        "details_supported": None, "fit_supported": None, "gpx_supported": None,
    }

    def bump(status) -> None:
        key = str(status)
        stats["statuses"][key] = stats["statuses"].get(key, 0) + 1

    candidates = []
    for act in by_id.values():
        if act.get("sport_type") not in TRACK_SPORTS:
            continue
        if str(act.get("start_date_local") or "") < TRACK_MIN_DATE:
            continue
        aid = str(act.get("id") or "")
        if not aid:
            continue
        if (tracks_dir / f"{aid}.json").exists():
            act["has_track"] = True
            continue
        if act.get("has_track") is True or act.get("has_track") is False:
            continue          # 이미 받았거나 없다고 확인한 활동
        candidates.append(act)

    candidates.sort(key=lambda a: (a.get("start_date_local") or "", a.get("id") or ""), reverse=True)
    stats["candidates"] = len(candidates)
    if not candidates:
        log("트랙: 새로 받을 활동이 없습니다.")
        stats["details_supported"] = True
        stats["fit_supported"] = True
        stats["gpx_supported"] = True
        return stats
    if max_per_run <= 0:
        log(f"트랙: 이번 실행에서 건너뜀 (후보 {len(candidates)}건)")
        return stats

    todo = candidates[:max_per_run]
    log(f"트랙: 후보 {len(candidates)}건 중 {len(todo)}건 시도 (종목 {sorted(TRACK_SPORTS)}, {TRACK_MIN_DATE} 이후)")
    paths = {"details": True, "fit": True, "gpx": True}   # 아직 시도할 만한 경로인가
    misses = {"fit": 0, "gpx": 0}
    probed = {"details": False, "fit": False, "gpx": False}
    dead_codes = (401, 402, 403, 405, 406, 501, "network")

    for idx, act in enumerate(todo):
        if not any(paths.values()):
            log("트랙: 모든 경로를 사용할 수 없어 남은 활동은 건너뜁니다.")
            break
        aid = str(act.get("id"))
        points: list = []
        ends: dict = {}
        source = None
        responded_ok = False
        statuses: dict = {}

        for name in ("details", "fit", "gpx"):
            if points:
                break
            if not paths[name]:
                continue
            status = None
            body = None
            headers_out = None
            if name == "details":
                url = BASE_URL + ACTIVITY_DETAIL_PATH.format(id=aid) + "?" + parse.urlencode(
                    {"maxChartSize": 200, "maxPolylineSize": 1000}
                )
                body, headers_out, status = _track_get(token, url, "application/json")
            elif name == "fit":
                url = BASE_URL + ACTIVITY_FIT_PATH.format(id=aid)
                body, headers_out, status = _track_get(token, url, "*/*")
            else:
                url = BASE_URL + ACTIVITY_GPX_PATH.format(id=aid)
                body, headers_out, status = _track_get(token, url, "*/*")
            bump(status)
            statuses[name] = status

            if status == 200 and body:
                responded_ok = True
                if name == "details":
                    try:
                        data = json.loads(body.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        data = None
                    points, ends = polyline_from_details(data)
                    if points:
                        source = "details-polyline"
                    if not probed[name]:
                        keys = sorted(data.keys()) if isinstance(data, dict) else [type(data).__name__]
                        geo = data.get("geoPolylineDTO") if isinstance(data, dict) else None
                        log(f"트랙 probe details id={aid} → HTTP 200{_status_summary(headers_out)} keys={keys}")
                        log(f"  geoPolylineDTO: {_short(geo, 160)} · polyline {len(points)}점")
                elif name == "fit":
                    fit_bytes = fit_bytes_from_download(body)
                    points = points_from_fit(fit_bytes) if fit_bytes else []
                    if points:
                        source = "fit"
                    if not probed[name]:
                        log(
                            f"트랙 probe fit id={aid} → HTTP 200{_status_summary(headers_out)} "
                            f"len={len(body)} fit={len(fit_bytes) if fit_bytes else 0}점수={len(points)}"
                        )
                    misses["fit"] = 0
                else:
                    points = points_from_gpx(body)
                    if points:
                        source = "gpx"
                    if not probed[name]:
                        log(f"트랙 probe gpx id={aid} → HTTP 200{_status_summary(headers_out)} len={len(body)} trkpt={len(points)}")
                    misses["gpx"] = 0
            elif status in dead_codes:
                paths[name] = False
                log(f"트랙: {name} 경로 사용 불가(HTTP {status}) · 이번 실행에서는 {name} 건너뜀")
            elif status == 404:
                if not probed[name]:
                    log(f"트랙 probe {name} id={aid} → HTTP 404")
                if name == "details":
                    paths[name] = False
                    log("트랙: details 는 404 · 이번 실행에서는 details 건너뜀")
                else:
                    misses[name] += 1
                    if misses[name] >= 3:
                        paths[name] = False
                        log(f"트랙: {name} 가 연속 404 · 이번 실행에서는 {name} 건너뜀")
            else:
                if not probed[name] and name != "details":
                    log(f"트랙 probe {name} id={aid} → HTTP {status}")
                log(f"트랙 {name} 실패 id={aid} → HTTP {status}")
            probed[name] = True

        if points:
            pts = downsample(points, TRACK_MAX_POINTS)
            first, last = pts[0], pts[-1]
            if "start" in ends:
                first = ends["start"]
            if "end" in ends:
                last = ends["end"]
            act["start_lat"], act["start_lon"] = first
            act["end_lat"], act["end_lon"] = last
            act["has_track"] = True
            payload = {
                "id": aid,
                "sport_type": act.get("sport_type"),
                "name": act.get("name"),
                "start_date_local": act.get("start_date_local"),
                "source": source,
                "point_count": len(pts),
                "points": [[p[0], p[1]] for p in pts],
            }
            try:
                tracks_dir.mkdir(parents=True, exist_ok=True)
                (tracks_dir / f"{aid}.json").write_text(
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n",
                    encoding="utf-8",
                )
            except OSError as exc:
                stats["errors"] += 1
                log(f"트랙 저장 실패 {aid}: {exc}")
            else:
                stats["saved"] += 1
                if source == "details-polyline":
                    stats["from_details"] += 1
                elif source == "fit":
                    stats["from_fit"] += 1
                else:
                    stats["from_gpx"] += 1
                log(f"트랙 저장 {aid} ({act.get('sport_type')}, {act.get('start_date_local')}) · {len(points)}점 → {len(pts)}점 · {source}")
        elif responded_ok:
            # 경로가 정상 응답(200)했는데 좌표가 없다 → GPS 기록이 없는 활동
            act["has_track"] = False
            stats["no_points"] += 1
            log(f"트랙 없음 {aid} ({act.get('sport_type')}, {act.get('start_date_local')})")
        elif any(paths.values()):
            # 살아 있는 경로가 아직 있으면 다음 실행에서 다시 본다
            stats["errors"] += 1
        else:
            stats["errors"] += 1

        time.sleep(TRACK_SLEEP)

    stats["details_supported"] = paths["details"]
    stats["fit_supported"] = paths["fit"]
    stats["gpx_supported"] = paths["gpx"]
    if not any(paths.values()):
        # 이번 실행에서 모든 경로가 막혔다 → 전에 붙은 has_track=false 표시를 지운다
        for act in by_id.values():
            if act.get("sport_type") in TRACK_SPORTS and act.get("has_track") is False:
                act.pop("has_track", None)
    return stats


def stage_tracks_for_commit(tracks_dir: Path) -> None:
    """GitHub Actions 에서만: 워크플로 커밋 단계가 data/tracks 도 함께 커밋하도록 staged 로 올린다.

    워크플로는 `git add data/activities.json` 뒤 `git diff --cached --quiet` 로 변경 여부를 보고
    `git commit`(경로 지정 없음) 으로 커밋한다. 여기서 data/tracks 를 staged 로 올려 두면
    워크플로 파일을 건드리지 않고도 트랙 파일이 같은 커밋에 들어간다. 실패해도 치명적이지 않다.
    """
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    if not tracks_dir.exists():
        return
    try:
        result = subprocess.run(
            ["git", "add", "-A", "data/tracks"],
            cwd=str(tracks_dir.parent.parent), capture_output=True, text=True, timeout=60,
        )
        if result.returncode == 0:
            log("data/tracks 를 git staging 에 올렸습니다 (워크플로 커밋에 포함).")
        else:
            log(f"data/tracks staging 실패(무시): {result.stderr.strip()[:200]}")
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"data/tracks staging 예외(무시): {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Garmin Connect Personal API → data/activities.json")
    parser.add_argument("--data", default=str(DATA_PATH), help="저장할 JSON 경로")
    parser.add_argument("--full", action="store_true", help="증분이 아니라 전체를 다시 받기")
    parser.add_argument("--dry-run", action="store_true", help="파일을 쓰지 않고 결과만 출력")
    parser.add_argument("--tracks", dest="tracks", action="store_true", default=True, help="GPS 트랙도 받기(기본)")
    parser.add_argument("--no-tracks", dest="tracks", action="store_false", help="GPS 트랙 수집을 건너뛰기")
    parser.add_argument("--max-tracks", type=int, default=TRACK_MAX_PER_RUN, help="한 실행에서 받을 트랙 수 상한")
    parser.add_argument("--tracks-dir", default=str(TRACKS_DIR), help="트랙 JSON 을 저장할 폴더")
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
    log_list_diagnostics(fetched)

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

    tracks_dir = Path(args.tracks_dir)
    if args.tracks and not args.dry_run:
        try:
            tstats = fetch_tracks(token, by_id, tracks_dir, args.max_tracks)
            log(
                "트랙 결과: 후보 {candidates} · 저장 {saved}(details {from_details}, fit {from_fit}, gpx {from_gpx}) · "
                "트랙 없음 {no_points} · 오류 {errors} · 상태 {statuses} · "
                "details 사용가능={details_supported} fit 사용가능={fit_supported} gpx 사용가능={gpx_supported}".format(**tstats)
            )
            stage_tracks_for_commit(tracks_dir)
        except Exception as exc:  # 트랙 문제로 전체 동기화가 실패하면 안 된다
            log(f"트랙 수집을 건너뜁니다 (오류: {type(exc).__name__}: {exc})")
    elif args.dry_run and args.tracks:
        log("--dry-run 이라 트랙 수집은 건너뜁니다.")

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
