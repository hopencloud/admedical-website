"""
의료광고심의위원회 사이트에서 신규 통과 시안을 다운로드.

매일 새벽 자동 실행되며, 직전까지 수집된 최대 승인번호 다음부터 +1씩 증가시키며 조회.
연속 N회 결과 없음이면 종료.

저장 경로: <ROOT>/기존데이터/수집/
파일명: 전체승인번호 + 확장자 (예: 261223-중-226175.png)
다중 파일: _1, _2 suffix
메타: <저장 경로>/metadata.csv

실행:
    source venv/bin/activate
    python scripts/collector.py                  # seed 자동 (Supabase/metadata.csv 최대값 + 1)
    python scripts/collector.py --seed 226175    # 명시적 seed
    python scripts/collector.py --miss-limit 30  # 종료 조건 변경

2026-12-23 사이트 개편 (구 → 신):
  옛 사이트의 JSP 엔드포인트
      https://www.admedical.org/application/approval_confirm.do
      https://www.admedical.org/application/approval_confirm_proc.do   (POST approval_num)
  는 사라졌다. 지금은 www → admedical.org 302, 옛 조회 API 는 307 로 /auth/login-method/ 에
  보내 버려 HTML 이 온다 (JSON 이 아니라 collector 가 전부 error 로 처리해 신규 0건이 됐다).

  새 사이트는 Next.js 이고, 공개 "승인광고확인" 페이지
      https://admedical.org/approval-check/
  가 GraphQL
      POST https://api.kma.org/graphql
      query AdReviewApprovedAdCheck($input: AdReviewApprovedAdCheckInput!) { ... }
  로 "심의필증 번호 뒤 숫자(일련번호)"를 조회한다. 로그인 없이 호출된다.
  시안 이미지는
      GET https://api.kma.org/api/ad-review/public/approved-ad/{승인번호}/{페이지}
          ?n={datePart}&v={imageVersion}
  에서 받는다 (Content-Type 이 png 또는 jpeg — 확장자는 응답 헤더에서 정한다).

  조회 API 는 IP 당 60초에 10회 제한이 있다 (X-Ratelimit-Limit: 10, X-Ratelimit-Reset: 60).
  넘기면 HTTP 200 이지만 ok:false, message "요청이 많습니다. 잠시 후 다시 시도해 주세요."
  가 온다. RateGate 가 응답 헤더를 보며 간격을 지키고, 한도에 닿으면 Reset 만큼 쉰다.
  이미지 다운로드는 이 한도에 잡히지 않는다 (측정: 이미지 3회 받아도 remaining 그대로).
"""
from __future__ import annotations

import argparse
import csv
import logging
import mimetypes
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

ROOT = Path(__file__).parent.parent

SITE_ORIGIN = "https://admedical.org"
APPROVAL_PAGE_URL = f"{SITE_ORIGIN}/approval-check/"
API_URL = "https://api.kma.org/graphql"
IMAGE_BASE = "https://api.kma.org/api/ad-review/public/approved-ad"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# 공개 페이지가 보내는 쿼리와 같은 것. 응답:
#   data.adReviewApprovedAdCheck = {ok, message, data:{truncated, items:[{...}]}}
GQL_QUERY = """
  query AdReviewApprovedAdCheck($input: AdReviewApprovedAdCheckInput!) {
    adReviewApprovedAdCheck(input: $input) {
      ok
      message
      data {
        truncated
        items {
          approvalNumber
          datePart
          approvedOn
          expiresOn
          expired
          draftImageCount
          hiddenDraftCount
          draftUnavailable
          imageVersion
          mediaFiles {
            kind
            byteLength
          }
          mediaVersion
        }
      }
    }
  }
"""

GQL_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/graphql-response+json, application/json;q=0.9",
    "Origin": SITE_ORIGIN,
    "Referer": APPROVAL_PAGE_URL,
    "X-Requested-With": "XMLHttpRequest",
}

# 조회 한도는 IP당 60초 10회. 6.6초 간격이면 분당 약 9회로 한도 아래에 머문다.
API_MIN_INTERVAL = float(os.environ.get("ADMEDICAL_API_INTERVAL", "6.6"))
# 연속으로 이만큼 에러가 나면 API 접속 자체가 막힌 것으로 보고 수집을 중단한다.
STOP_ON_ERROR_STREAK = 5

# "제261223-중-226175호" → datePart 261223, code 중, seq 226175
APPROVAL_NO_RE = re.compile(r"^제?\s*(\d{6})-([^-]+)-(\d+)\s*호?$")

# 저장 위치. 기본값은 OCR(batch_vision_ocr.py)이 읽는 폴더와 **같아야 한다**.
# 예전 기본값은 ~/Desktop/admedical_ads 였는데, OCR 은 기존데이터/수집 을 읽어서
# 새로 받은 시안이 OCR 대상에서 통째로 빠지는 구조였다. (바탕화면에 빈 폴더만 계속 생겼다)
# ADMEDICAL_SAVE_DIR 로 오버라이드 가능 (클라우드 파이프라인에서 /tmp 로 지정).
SAVE_DIR = Path(os.environ.get("ADMEDICAL_SAVE_DIR", str(ROOT / "기존데이터" / "수집")))
METADATA_PATH = SAVE_DIR / "metadata.csv"
METADATA_COLUMNS = [
    "approval_suffix", "full_approval_no", "valid_until",
    "filename", "file_kind", "org_file_name", "fetched_at",
]

EXT_BY_CONTENT_TYPE = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
}


def setup_logging() -> logging.Logger:
    log_dir = ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = log_dir / f"collector_{ts}.log"

    logger = logging.getLogger("collector")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter("[%(asctime)s] %(levelname)s %(message)s", datefmt="%H:%M:%S")
    fh = logging.FileHandler(path, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    return logger


def load_known_suffixes() -> set[int]:
    if not METADATA_PATH.exists():
        return set()
    out: set[int] = set()
    with open(METADATA_PATH, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            s = row.get("approval_suffix")
            if s and s.isdigit():
                out.add(int(s))
    return out


def load_known_from_supabase() -> set[int] | None:
    """이미 수집된 심의번호 전체. 빈 번호 판별의 기준이 된다.

    metadata.csv 는 로컬 수집 폴더에 붙어 있어 폴더를 옮기거나 정리하면 비어 버린다.
    실제 보유 여부의 기준은 Supabase 다.
    """
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_KEY") or os.environ.get("SUPABASE_ANON_KEY")
    if not (url and key):
        return None
    try:
        from supabase import create_client
        sb = create_client(url, key)
    except Exception:
        return None

    out: set[int] = set()
    page, size = 0, 1000
    while True:
        rows = sb.table("ads").select("review_num").range(
            page * size, page * size + size - 1).execute().data or []
        out.update(r["review_num"] for r in rows)
        if len(rows) < size:
            break
        page += 1
    return out


def auto_seed() -> int | None:
    """가장 큰 review_num 반환. 우선순위:
       1. Supabase `ads` 테이블 (원격, 신뢰) — 클라우드 파이프라인 진실의 근원
       2. metadata.csv (로컬)
       3. index.sqlite (레거시, 있으면)
    """
    candidates: list[int] = []

    # 1. Supabase
    try:
        from dotenv import load_dotenv  # 지연 임포트: 로컬 개발 환경 없어도 CLI 는 뜨게
        load_dotenv(ROOT / ".env")
        from supabase import create_client
        url = os.environ.get("SUPABASE_URL")
        key = os.environ.get("SUPABASE_SERVICE_KEY") or os.environ.get("SUPABASE_ANON_KEY")
        if url and key:
            sb = create_client(url, key)
            r = sb.table("ads").select("review_num").order("review_num", desc=True).limit(1).execute()
            if r.data:
                candidates.append(int(r.data[0]["review_num"]))
    except Exception:
        pass

    # 2. metadata.csv
    suffixes = load_known_suffixes()
    if suffixes:
        candidates.append(max(suffixes))

    # 3. sqlite (레거시)
    db_path = ROOT / "index.sqlite"
    if db_path.exists():
        try:
            conn = sqlite3.connect(db_path)
            row = conn.execute("SELECT MAX(review_num) FROM files WHERE review_num > 0").fetchone()
            conn.close()
            if row and row[0]:
                candidates.append(int(row[0]))
        except Exception:
            pass

    return max(candidates) if candidates else None


class RateGate:
    """api.kma.org/graphql 조회 한도(IP당 60초 10회)를 지키는 문지기.

    응답 헤더 X-Ratelimit-Remaining / X-Ratelimit-Reset 을 보고 간격을 잡는다.
    한도가 다 닳았으면 Reset 만큼 쉰 뒤 다음 요청을 보낸다.
    """

    def __init__(self, min_interval: float | None = None):
        self.min_interval = API_MIN_INTERVAL if min_interval is None else min_interval
        self.remaining: int | None = None
        self.reset: int | None = None
        self.last_call = 0.0

    def pace(self, log: logging.Logger | None = None) -> None:
        wait = self.min_interval - (time.monotonic() - self.last_call)
        if self.remaining is not None and self.remaining <= 0:
            wait = max(wait, (self.reset or 60) + 2)
        if wait > 0:
            if wait >= 5 and log is not None:
                log.info("조회 한도 대기 %d초", int(wait))
            time.sleep(wait)
        # 쉰 뒤에는 한도 창이 새로 열렸다고 본다 (다음 응답 헤더로 다시 채워진다).
        if self.remaining is not None and self.remaining <= 0:
            self.remaining = None
        self.last_call = time.monotonic()

    def update(self, headers) -> None:
        try:
            self.remaining = int(headers.get("X-Ratelimit-Remaining"))
            self.reset = int(headers.get("X-Ratelimit-Reset"))
        except (TypeError, ValueError):
            pass


_default_gate: RateGate | None = None


def _gate(gate: RateGate | None = None) -> RateGate:
    global _default_gate
    if gate is not None:
        return gate
    if _default_gate is None:
        _default_gate = RateGate()
    return _default_gate


def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": USER_AGENT,
        "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
    })
    return s


def _is_rate_limited_message(msg: str) -> bool:
    return "많습니다" in msg or ("잠시" in msg and "다시" in msg)


def fetch_approval(session: requests.Session, seq: int, log: logging.Logger,
                   gate: RateGate) -> dict:
    """승인번호(뒤 숫자) 하나를 새 조회 API 로 묻는다.

    반환: {"status": "ok"|"miss"|"error", "items": [...], "truncated": bool, "message": str}
      - miss  : 조회는 성공했는데 일치하는 승인 광고가 없음
      - error : 요청 실패 / 예상 못 한 응답 (한도 초과는 여기서 회복해 재시도한다)
    """
    body = {
        "operationName": "AdReviewApprovedAdCheck",
        "query": GQL_QUERY,
        "variables": {"input": {"approvalSeq": str(seq)}},
    }
    http_errors = 0
    rate_waits = 0
    while True:
        gate.pace(log)
        try:
            r = session.post(API_URL, json=body, headers=GQL_HEADERS, timeout=30)
        except requests.RequestException as e:
            http_errors += 1
            if http_errors > 3:
                log.warning("[%s] 조회 요청 실패: %s", seq, e)
                return {"status": "error", "items": [], "message": str(e)}
            wait = 4 * http_errors
            log.warning("[%s] 조회 오류(%s) — %d초 후 재시도 (%d/3)",
                        seq, type(e).__name__, wait, http_errors)
            time.sleep(wait)
            continue

        gate.update(r.headers)

        if r.status_code == 429:
            rate_waits += 1
            if rate_waits > 5:
                return {"status": "error", "items": [], "message": "HTTP 429 반복"}
            wait = int(r.headers.get("Retry-After") or gate.reset or 60) + 2
            log.warning("[%s] HTTP 429 요청 제한 — %d초 대기 (%d/5)", seq, wait, rate_waits)
            time.sleep(wait)
            gate.remaining = None
            continue

        if r.status_code >= 500:
            http_errors += 1
            if http_errors > 3:
                return {"status": "error", "items": [], "message": f"HTTP {r.status_code}"}
            time.sleep(4 * http_errors)
            continue

        try:
            payload = r.json()
        except ValueError:
            # 2026-12-23 개편 전에는 옛 API 가 HTML 로그인 페이지로 보내 이 경우가 됐다.
            # 이제 또 바뀌었다면 여기서 바로 드러나게 한다.
            http_errors += 1
            if http_errors > 3:
                log.warning("[%s] JSON 이 아닌 응답 (HTTP %s, %s) — API 주소가 또 바뀌었을 수 있습니다",
                            seq, r.status_code, (r.headers.get("content-type") or "?"))
                return {"status": "error", "items": [], "message": "non-json response"}
            time.sleep(4 * http_errors)
            continue

        if payload.get("errors"):
            msg = "; ".join(str(e.get("message", e)) for e in payload["errors"])[:200]
            return {"status": "error", "items": [], "message": msg}

        res = (payload.get("data") or {}).get("adReviewApprovedAdCheck")
        if not isinstance(res, dict):
            return {"status": "error", "items": [], "message": "unexpected response shape"}

        if not res.get("ok"):
            msg = res.get("message") or ""
            if _is_rate_limited_message(msg):
                rate_waits += 1
                if rate_waits > 5:
                    return {"status": "error", "items": [], "message": msg}
                wait = (gate.reset or 60) + 2
                log.warning("[%s] 요청 제한(%s) — %d초 대기 (%d/5)", seq, msg, wait, rate_waits)
                time.sleep(wait)
                gate.remaining = None
                continue
            return {"status": "error", "items": [], "message": msg}

        data = res.get("data") or {}
        items = data.get("items") or []
        return {
            "status": "ok" if items else "miss",
            "items": items,
            "truncated": bool(data.get("truncated")),
            "message": res.get("message") or "",
        }


def sanitize(name: str) -> str:
    return re.sub(r"[/\x00\x3a]", "_", name)


# 이미지가 아닌 첨부(동영상·음성)는 받지 않는다.
# OCR 파이프라인이 처리하지 못해 DB 에 기록조차 남지 않고, 용량만 크다.
# 사이트는 텍스트만 쓴다.
DOWNLOAD_IMAGES_ONLY = os.environ.get("ADMEDICAL_IMAGES_ONLY", "1") == "1"


def download_image(session: requests.Session, seq: int, page: int, date_part: str,
                   image_version: str, log: logging.Logger) -> tuple[bytes | None, str | None]:
    """승인 시안 이미지 한 장. (bytes, 확장자) 또는 (None, None)."""
    url = f"{IMAGE_BASE}/{seq}/{page}"
    delay = 2.0
    for attempt in range(3):
        try:
            r = session.get(
                url,
                params={"n": date_part, "v": image_version},
                headers={"Referer": APPROVAL_PAGE_URL},
                timeout=60,
            )
            if r.status_code == 429 or 500 <= r.status_code < 600:
                raise requests.HTTPError(f"HTTP {r.status_code}")
            if r.status_code != 200:
                log.warning("[%s] 이미지 %d HTTP %s", seq, page, r.status_code)
                return None, None
            ct = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
            if not ct.startswith("image/"):
                log.warning("[%s] 이미지 %d content-type %s — 건너뜀", seq, page, ct)
                return None, None
            ext = EXT_BY_CONTENT_TYPE.get(ct) or mimetypes.guess_extension(ct) or ".img"
            return r.content, ext
        except requests.RequestException as e:
            if attempt == 2:
                log.warning("[%s] 이미지 %d 다운로드 실패: %s", seq, page, e)
                return None, None
            time.sleep(delay)
            delay *= 2
    return None, None


def append_metadata(suffix: int, full_no: str, valid_until: str,
                    filename: str, file_kind: str, org_file_name: str) -> None:
    is_new = not METADATA_PATH.exists()
    with open(METADATA_PATH, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=METADATA_COLUMNS)
        if is_new:
            w.writeheader()
        w.writerow({
            "approval_suffix": suffix,
            "full_approval_no": full_no,
            "valid_until": valid_until,
            "filename": filename,
            "file_kind": file_kind,
            "org_file_name": org_file_name,
            "fetched_at": datetime.now().isoformat(timespec="seconds"),
        })


def parse_approval_number(raw: str, fallback_suffix: int) -> tuple[str, str, int]:
    """"제261223-중-226175호" → ("261223", "중", 226175).
    형식을 해석하지 못하면 datePart 없이 suffix 로만 채운다."""
    m = APPROVAL_NO_RE.match((raw or "").strip())
    if not m:
        return "", "중", fallback_suffix
    return m.group(1), m.group(2), int(m.group(3))


def process_one(session: requests.Session, suffix: int, log: logging.Logger,
                gate: RateGate | None = None) -> str:
    """returns 'hit' | 'skip' | 'miss' | 'error'

    'skip' = 심의번호는 존재하는데 받을 이미지가 없는 경우(동영상 시안만·표시 불가 등).
             'miss' 로 처리하면 연속 미스로 잡혀 수집이 조기 종료된다.
    """
    gate = _gate(gate)
    res = fetch_approval(session, suffix, log, gate)
    if res["status"] == "error":
        log.warning("[%s] error: %s", suffix, res.get("message"))
        return "error"
    if res["status"] == "miss":
        return "miss"

    items = res["items"]
    if res.get("truncated"):
        log.warning("[%s] 같은 번호의 승인 광고가 10건을 넘어 잘렸습니다 (truncated)", suffix)

    saved = False
    exists = False
    for item in items:
        raw_no = item.get("approvalNumber") or ""
        date_part, code, num = parse_approval_number(raw_no, suffix)
        if not date_part:
            date_part = str(item.get("datePart") or "")
            if not date_part:
                log.warning("[%s] 심의번호에서 날짜를 얻지 못했습니다: %r", suffix, raw_no)
                exists = True
                continue
        full_no = sanitize(f"{date_part}-{code}-{num}")
        valid_until = item.get("expiresOn") or ""
        exists = True

        if item.get("expired"):
            log.info("[%s] %s 유효기간 만료 — 건너뜀", suffix, full_no)
            continue

        n_img = int(item.get("draftImageCount") or 0)
        image_version = (item.get("imageVersion") or "").strip()
        media = item.get("mediaFiles") or []
        if n_img <= 0 or item.get("draftUnavailable") or not image_version:
            log.info("[%s] %s 시안 이미지 없음 (이미지 %d장, 동영상·음성 %d, 표시불가 %d) — 건너뜀",
                     suffix, full_no, n_img, len(media), int(item.get("hiddenDraftCount") or 0))
            continue
        if DOWNLOAD_IMAGES_ONLY and n_img <= 0:
            continue

        for i in range(n_img):
            stem = full_no if n_img == 1 else f"{full_no}_{i + 1}"
            # 이미 받아둔 파일이 있으면 다시 받지 않는다 (확장자가 달라도 stem 으로 찾는다)
            if any(SAVE_DIR.glob(f"{stem}.*")):
                continue
            content, ext = download_image(session, suffix, i, date_part, image_version, log)
            if content is None:
                continue
            dest = SAVE_DIR / f"{stem}{ext}"
            tmp = dest.with_suffix(dest.suffix + ".part")
            with open(tmp, "wb") as f:
                f.write(content)
            os.replace(tmp, dest)
            append_metadata(suffix, full_no, valid_until, dest.name, "image", f"{suffix}/{i}")
            saved = True
            log.info("[%s] saved %s (%d bytes, %s)", suffix, dest.name, len(content), valid_until)

    if saved:
        return "hit"
    return "skip" if exists else "miss"


def collect_new(session: requests.Session, log: logging.Logger, seed: int, *,
                miss_limit: int = 40, max_attempts: int = 250,
                gate: RateGate | None = None, known: set[int] | None = None) -> dict:
    """seed 부터 +1 씩 조회하며 신규 시안을 내려받는다.

    (collector.py main 과 cloud_pipeline.py 가 같은 루프를 쓰도록 한 곳에 모았다.)
    """
    gate = _gate(gate)
    known = known or set()
    cursor = seed
    miss_streak = 0
    error_streak = 0
    saved = skipped = misses = errors = attempts = 0

    while miss_streak < miss_limit and attempts < max_attempts:
        if cursor in known:
            log.info("[%s] skip (이미 수집됨)", cursor)
            cursor += 1
            continue

        attempts += 1
        outcome = process_one(session, cursor, log, gate)
        if outcome == "hit":
            saved += 1
            miss_streak = 0
            error_streak = 0
        elif outcome == "skip":
            skipped += 1
            miss_streak = 0
            error_streak = 0
        elif outcome == "miss":
            misses += 1
            miss_streak += 1
            error_streak = 0
            log.info("[%s] miss (streak %d/%d)", cursor, miss_streak, miss_limit)
        else:
            errors += 1
            error_streak += 1
            log.warning("[%s] error (연속 %d/%d)", cursor, error_streak, STOP_ON_ERROR_STREAK)
            if error_streak >= STOP_ON_ERROR_STREAK:
                log.error("연속 에러 %d회 — API 접속 불가로 판단, 수집을 중단합니다", error_streak)
                break
            # 이 번호는 건너뛰지 않고 다시 시도한다 (에러로 번호를 잃지 않게)
            time.sleep(3)
            continue
        cursor += 1

    if miss_streak >= miss_limit:
        reason = f"연속 미스 {miss_limit}회 도달"
    elif error_streak >= STOP_ON_ERROR_STREAK:
        reason = f"연속 에러 {error_streak}회"
    elif attempts >= max_attempts:
        reason = f"최대 시도 {max_attempts}회 도달"
    else:
        reason = "기타"

    stats = {
        "reason": reason, "saved": saved, "skipped": skipped, "misses": misses,
        "errors": errors, "error_streak": error_streak, "attempts": attempts,
        "seed": seed, "last": cursor - 1,
    }
    log.info("종료(%s): 신규 저장 %d건, 스킵 %d, 미스 %d, 에러 %d, 시도 %d회, 범위 %d~%d",
             reason, saved, skipped, misses, errors, attempts, seed, cursor - 1)
    return stats


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=int, default=None,
                        help="시작 승인번호 (생략하면 Supabase/metadata.csv/index.sqlite 최대값 + 1)")
    # 2026-12-23 개편 후에는 같은 날 번호 사이에도 구멍이 있다.
    # 12-24 첫 번호 226268 앞의 14개(226254~226267)가 비어 있었다(이전 시스템에서
    # 승인된 건이 아직 안 올라온 것으로 보임). 15로 두면 그런 날 통째로 멈춘다.
    parser.add_argument("--miss-limit", type=int, default=40,
                        help="연속 결과 없음 종료 한도 (기본 40)")
    parser.add_argument("--max-attempts", type=int, default=250,
                        help="최대 조회 시도 횟수 (기본 250)")
    args = parser.parse_args()

    log = setup_logging()

    SAVE_DIR.mkdir(parents=True, exist_ok=True)

    if args.seed is None:
        last = auto_seed()
        if last is None:
            log.error("metadata.csv가 비어있고 --seed도 없음. --seed N 으로 시작 번호 지정 필요.")
            sys.exit(1)
        seed = last + 1
        log.info("auto seed: %s (마지막 %s + 1)", seed, last)
    else:
        seed = args.seed

    known = load_known_suffixes()
    log.info("이미 수집된 항목(metadata.csv): %d개", len(known))

    session = make_session()
    gate = RateGate()

    # ---------- 빠진 번호 되짚기 ----------
    #
    # 의협은 승인번호를 발급 순서대로 게시하지 않는다. 어제는 없던 번호가
    # 오늘 생기기도 한다. 그런데 다음 실행의 시작점은 '가장 큰 번호 + 1' 이라
    # 한 번 지나친 구멍은 영영 다시 보지 않는다.
    # 실제로 217804 가 이렇게 통째로 빠졌다 (217805·217806 은 수집됨).
    #
    # 그래서 최근 구간에 뚫린 구멍을 매번 다시 확인한다.
    # 판별 기준은 Supabase (metadata.csv 는 폴더를 옮기면 비어 버린다)
    holdings = load_known_from_supabase()
    if holdings:
        known |= holdings
        top = max(holdings)
        window = int(os.environ.get("ADMEDICAL_GAP_WINDOW", "80"))
        cap = int(os.environ.get("ADMEDICAL_GAP_MAX", "40"))
        # 프론티어 근처만 본다. 오래된 구멍은 애초에 발급되지 않은 번호일 가능성이 높고,
        # 매 실행마다 수백 건을 다시 조회하면 사이트에 부담이 된다.
        gaps = [n for n in range(top - window, top) if n not in holdings][-cap:]
        if gaps:
            log.info("빠진 번호 %d개 재확인 (최근 %d번 구간)", len(gaps), window)
            for n in gaps:
                outcome = process_one(session, n, log, gate)
                if outcome == "hit":
                    log.info("[%s] 빠졌던 번호를 새로 수집", n)
                    known.add(n)
                elif outcome == "skip":
                    known.add(n)

    log.info("수집 시작: seed=%d miss_limit=%d max_attempts=%d",
             seed, args.miss_limit, args.max_attempts)
    collect_new(session, log, seed, miss_limit=args.miss_limit,
                max_attempts=args.max_attempts, gate=gate, known=known)


if __name__ == "__main__":
    main()
