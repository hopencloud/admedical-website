"""
클라우드 파이프라인 — GitHub Actions 에서 매일 실행.

동작:
  1. Supabase `ads` 테이블에서 MAX(review_num) 조회 → collector seed
  2. collector 로 admedical.org 에서 신규 시안 이미지 다운로드 (임시 폴더)
  3. 다운로드된 이미지들 OpenAI Vision OCR → 심의번호별로 텍스트 합치기
  4. 마스킹 → Supabase `ads` upsert
  5. compute_statistics 로 statistics.json 재계산 → website/assets/data/
  6. this_week / this_month TOP20 재계산
  7. (매주 월요일) 지난주 TOP20, (매월 1일) 지난달 TOP20 추가
  8. 정적 HTML 재생성 — prerender_static → compute_dept_expressions → render_dept_pages
  9. 임시 폴더 정리
 10. git commit + push (호출자가 처리; 여기선 파일만 갱신)

수집 실패(차단·접속 불가)와 '신규 0건'은 다르다:
  · collector 가 연속 에러로 멈추면 수집 실패(CollectionError)로 보고 종료 코드 1 로 끝낸다.
    이때 통계·HTML 은 한 글자도 다시 쓰지 않으므로 직전의 정상 데이터가 사이트에 그대로 남는다.
    (0건으로 덮어쓰거나 빈 통계를 커밋하지 않는다.)
  · 조회는 정상인데 신규가 0건인 날은 실패가 아니므로 통계·페이지 재생성을 그대로 진행한다.

후속 단계(정적 렌더·진료과 집계·진료과 페이지)는 각각 try/except 로 감싼다. 하나가 실패해도
나머지 단계와 이미 갱신된 유효한 결과물은 커밋되도록 하고, 실패는 실행 요약에 남긴다.

로컬 SQLite / launchd / macOS 권한 / 맥북 슬립 등 로컬 인프라 의존성 0.
(2026-12-26 — 개편된 api.kma.org/graphql API 는 GitHub Actions 에서도 동작한다.)
"""
from __future__ import annotations
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from tqdm import tqdm

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

load_dotenv(ROOT / ".env")

# collector 를 임포트하기 전에 저장 경로를 임시 폴더로 지정.
TMP_DIR = Path(tempfile.mkdtemp(prefix="admedical_"))
os.environ["ADMEDICAL_SAVE_DIR"] = str(TMP_DIR)

import collector  # noqa: E402
from masking import clean_ocr_text  # noqa: E402
from vision_ocr import vision_ocr  # noqa: E402


KST = timezone(timedelta(hours=9))

# 단계 하나가 매달려 파이프라인 전체(90분)를 잡아먹지 않도록 하는 기본 상한(초).
STEP_TIMEOUT_DEFAULT = 1800


class CollectionError(RuntimeError):
    """수집 자체가 실패했을 때(연속 에러·차단·seed 미확인).

    이 경우 통계·HTML 을 덮어쓰지 않고 main() 이 종료 코드 1 로 끝낸다.
    """


def db():
    from supabase import create_client
    url = os.environ["SUPABASE_URL"]
    key = os.environ["SUPABASE_SERVICE_KEY"]
    return create_client(url, key)


# ---------- 1. Collector ----------

def supabase_max_review_num(sb) -> int | None:
    """Supabase `ads` 테이블에서 가장 큰 review_num. GitHub Actions 러너는 로컬 SQLite/metadata.csv 가
    없으므로 collector.auto_seed() 대신 Supabase 를 seed 소스로 사용."""
    r = sb.table("ads").select("review_num").order("review_num", desc=True).limit(1).execute()
    return r.data[0]["review_num"] if r.data else None


def run_collector(seed_hint: int | None) -> dict:
    """Supabase 최대 심의번호 다음 번호부터 collector.collect_new 로 신규 시안을 내려받는다.

    2026-12-23 사이트 개편 이후 조회 API(api.kma.org/graphql)는 IP당 60초 10회 한도가
    있다. collector.RateGate 가 응답 헤더를 보며 간격을 지키므로 여기서 따로 sleep 하지 않는다.
    한 번에 밀린 만큼(며칠치) 따라잡아야 하므로 시도 한도를 넉넉히 잡는다.

    반환: collector.collect_new() 의 stats dict.
    연속 에러로 중단됐으면 CollectionError 를 던진다 (신규 0건과 구분).
    """
    log = collector.setup_logging()
    if seed_hint is None:
        seed_hint = supabase_max_review_num(db())
    if seed_hint is None:
        raise CollectionError("seed 미확인 — Supabase ads 테이블에서 최대 심의번호를 얻지 못했습니다")
    seed = seed_hint + 1
    log.info(f"수집 시작: seed={seed}, 저장={TMP_DIR}")

    session = collector.make_session()
    stats = collector.collect_new(
        session, log, seed,
        miss_limit=int(os.environ.get("ADMEDICAL_MISS_LIMIT", "40")),
        max_attempts=int(os.environ.get("ADMEDICAL_MAX_ATTEMPTS", "400")),
    )

    error_streak = int(stats.get("error_streak", 0))
    blocked = (error_streak >= collector.STOP_ON_ERROR_STREAK
               or str(stats.get("reason", "")).startswith("연속 에러")
               or (stats.get("errors", 0) > 0 and stats.get("attempts", 0) == stats.get("errors", 0)))
    if blocked:
        raise CollectionError(
            f"조회 API 연속 에러 {error_streak}회 — 차단/접속 불가로 판단 "
            f"(시도 {stats.get('attempts', 0)}회, 저장 {stats.get('saved', 0)}건, "
            f"에러 {stats.get('errors', 0)}회, 사유: {stats.get('reason')})"
        )
    if stats.get("saved", 0) == 0:
        log.info("신규 0건 (조회는 정상) — 기존 데이터 기준으로 통계·페이지를 다시 계산합니다")
    return stats


# ---------- 2. OCR + Supabase upload ----------

FILENAME_RE = re.compile(r"^(\d{6})-중-(\d+)(?:_\d+)?\.[A-Za-z0-9]+$")


def parse_filename(name: str) -> tuple[str, int] | None:
    """'260702-중-215678_1.png' → ('2026-07-02', 215678)"""
    m = FILENAME_RE.match(name)
    if not m:
        return None
    ymd, num = m.group(1), int(m.group(2))
    yy, mm, dd = int(ymd[:2]), int(ymd[2:4]), int(ymd[4:6])
    year = 2000 + yy
    return f"{year:04d}-{mm:02d}-{dd:02d}", num


def collect_pages() -> dict[int, dict]:
    """TMP_DIR 스캔 → { review_num: {'date': ..., 'pages': [Path,...]} }"""
    groups: dict[int, dict] = defaultdict(lambda: {"date": None, "pages": []})
    for p in TMP_DIR.iterdir():
        if not p.is_file() or p.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
            continue
        parsed = parse_filename(p.name)
        if not parsed:
            continue
        d, num = parsed
        groups[num]["date"] = d
        groups[num]["pages"].append(p)
    return dict(groups)


def existing_review_nums(sb) -> set[int]:
    existing: set[int] = set()
    page = 0
    while True:
        r = sb.table("ads").select("review_num").range(page * 1000, page * 1000 + 999).execute()
        rows = r.data or []
        if not rows:
            break
        existing.update(row["review_num"] for row in rows)
        if len(rows) < 1000:
            break
        page += 1
    return existing


def ocr_pages(pages: list[Path]) -> str:
    """각 페이지 OCR 후 공백 결합. 실패 페이지는 건너뜀."""
    texts = []
    for p in pages:
        try:
            t = vision_ocr(str(p), detail="high")
            if t:
                texts.append(t.strip())
        except Exception as e:
            print(f"  [OCR 실패] {p.name}: {e}")
    return "\n\n".join(texts)


def make_display_no(review_date: str, review_num: int) -> str:
    d = datetime.strptime(review_date, "%Y-%m-%d")
    return f"{d.strftime('%y%m%d')}-중-{review_num}"


def process_new_reviews(sb) -> int:
    groups = collect_pages()
    if not groups:
        print("[OCR] 신규 시안 없음")
        return 0

    existing = existing_review_nums(sb)
    todo_nums = sorted(n for n in groups if n not in existing)
    print(f"[OCR] 그룹 {len(groups)}개, 신규 {len(todo_nums)}개")

    if not todo_nums:
        return 0

    success = 0
    for i, num in enumerate(todo_nums, 1):
        g = groups[num]
        review_date = g["date"]
        pages = sorted(g["pages"])
        print(f"  [{i}/{len(todo_nums)}] #{num} ({review_date}) — {len(pages)}장 OCR...")
        combined = ocr_pages(pages)
        if not combined.strip():
            print(f"    ↳ 텍스트 없음, 건너뜀")
            continue
        try:
            masked = clean_ocr_text(combined)
        except Exception as e:
            print(f"    ↳ 마스킹 실패: {e}")
            continue
        try:
            sb.table("ads").upsert({
                "review_num": num,
                "review_date": review_date,
                "review_no_display": make_display_no(review_date, num),
                "ocr_text": masked or "",
                "page_count": len(pages),
            }, on_conflict="review_num").execute()
            success += 1
        except Exception as e:
            print(f"    ↳ 업로드 실패: {e}")
    return success


# ---------- 3. 후속 단계: 통계 + TOP20 + 정적 렌더 + 진료과 페이지 ----------

def run_subprocess(cmd: list[str], timeout: int | None = None) -> bool:
    print(f"\n$ {' '.join(cmd)}")
    try:
        r = subprocess.run(cmd, cwd=str(ROOT), timeout=timeout)
        return r.returncode == 0
    except subprocess.TimeoutExpired:
        print(f"[시간 초과] {timeout}초 안에 끝나지 않아 이 단계를 중단했습니다")
        return False
    except Exception as e:
        print(f"[실행 오류] {type(e).__name__}: {e}")
        return False


def run_step(name: str, script: str, results: list[dict]) -> bool:
    """스크립트 하나를 돌리고 결과를 results 에 기록한다.

    실패해도 예외를 밖으로 던지지 않는다 — 한 단계가 실패해도 나머지 단계와
    이미 갱신된 유효한 JSON/HTML 은 커밋되어야 하기 때문이다.
    """
    timeout = int(os.environ.get("ADMEDICAL_STEP_TIMEOUT", str(STEP_TIMEOUT_DEFAULT)))
    print(f"\n--- {name} ---")
    ok = False
    try:
        ok = run_subprocess([sys.executable, str(ROOT / "scripts" / script)], timeout=timeout)
    except Exception as e:  # subprocess 호출 자체의 오류까지 포함해 이 단계만 실패로 기록
        print(f"[{name}] 예외: {type(e).__name__}: {e}")
        ok = False
    if ok:
        print(f"[{name}] OK")
    else:
        print(f"[{name}] ❌ 실패 — 기록하고 다음 단계로 계속합니다")
    results.append({"name": name, "script": script, "ok": ok})
    return ok


def run_stats_and_top20() -> list[dict]:
    """통계·TOP20 → 정적 렌더 → 진료과 집계 → 진료과 페이지.

    맥북 daily_pipeline.sh 의 12~14 단계(prerender_static · compute_dept_expressions ·
    render_dept_pages)를 클라우드로 옮긴 것. 각 단계는 run_step 이 try/except 로 감싸고
    실패해도 계속 진행한다.
    """
    results: list[dict] = []
    today = datetime.now(KST).date()

    print("\n=== 3/4 Statistics + TOP20 ===")
    steps = [
        ("일일 통계", "compute_statistics.py"),
        ("이번주 TOP20", "compute_this_week_top20.py"),
        ("이번달 TOP20", "compute_this_month_top20.py"),
    ]
    if today.weekday() == 0:  # 월요일
        steps.append(("지난주 TOP20", "compute_weekly_top20.py"))
    if today.day == 1:
        steps.append(("지난달 TOP20", "compute_monthly_top20.py"))
    for name, script in steps:
        run_step(name, script, results)

    print("\n=== 4/4 정적 렌더 + 진료과 페이지 ===")
    post_steps = [
        # 통계·TOP20 JSON 을 HTML 에 박아 넣는다 (크롤러·애드센스 대응). 반드시 통계 뒤에.
        ("정적 렌더", "prerender_static.py"),
        # 진료과별 통과 표현 집계 (Supabase 조회 → website/assets/data/dept/*.json)
        ("진료과 집계", "compute_dept_expressions.py"),
        # 진료과 페이지 + 목차 렌더 (OPENAI_API_KEY, gpt-4o)
        ("진료과 페이지", "render_dept_pages.py"),
    ]
    for name, script in post_steps:
        run_step(name, script, results)
    return results


# ---------- 4. 요약 ----------

def log_summary(stats: dict | None, n_uploaded: int | None,
                results: list[dict], elapsed_min: float) -> None:
    """실행 결과를 콘솔과 GitHub Actions Step Summary 에 남긴다."""
    lines = ["", "=== 실행 요약 ==="]
    if stats:
        lines.append(
            f"수집: 저장 {stats.get('saved', 0)}건 · 스킵 {stats.get('skipped', 0)} · "
            f"미스 {stats.get('misses', 0)} · 에러 {stats.get('errors', 0)} · "
            f"시도 {stats.get('attempts', 0)}회 ({stats.get('reason')}, "
            f"범위 {stats.get('seed')}~{stats.get('last')})"
        )
    if n_uploaded is not None:
        lines.append(f"OCR 업로드: {n_uploaded}건")
    ok_count = sum(1 for r in results if r["ok"])
    lines.append(f"단계 성공: {ok_count}/{len(results)}")
    for r in results:
        lines.append(f"  {'OK ' if r['ok'] else '실패'}  {r['name']} ({r['script']})")
    failed = [f"{r['name']} ({r['script']})" for r in results if not r["ok"]]
    if failed:
        lines.append(f"[주의] 실패한 단계 {len(failed)}개: {', '.join(failed)} — "
                     "나머지 유효한 결과물은 그대로 커밋됩니다")
    else:
        lines.append("실패한 단계: 없음")
    lines.append(f"소요: {elapsed_min:.1f}분")
    for line in lines:
        print(line)

    md = ["## admedical cloud_pipeline 결과", ""]
    if stats:
        md.append(f"- 수집: 저장 {stats.get('saved', 0)}건 (시도 {stats.get('attempts', 0)}회, "
                  f"에러 {stats.get('errors', 0)}회, {stats.get('reason')})")
    if n_uploaded is not None:
        md.append(f"- OCR 업로드: {n_uploaded}건")
    md.append(f"- 단계 성공: {ok_count}/{len(results)}")
    for r in results:
        md.append(f"  - {'OK' if r['ok'] else '실패'}: {r['name']} (`{r['script']}`)")
    md.append(f"- 실패한 단계: {', '.join(failed) if failed else '없음'}")
    md.append(f"- 소요: {elapsed_min:.1f}분")
    write_step_summary(md)


def write_step_summary(md_lines: list[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(md_lines) + "\n")
    except OSError as e:
        print(f"[요약] GITHUB_STEP_SUMMARY 기록 실패: {e}")


# ---------- main ----------

def main() -> int:
    started = time.time()
    print(f"[cloud_pipeline] 시작 {datetime.now(KST).isoformat()}")
    print(f"[cloud_pipeline] TMP_DIR={TMP_DIR}")
    stats: dict | None = None
    n_uploaded: int | None = None
    results: list[dict] = []

    try:
        # 1. Collector — 차단/실패면 여기서 끊는다. 통계·HTML 은 건드리지 않는다.
        print("\n=== 1/4 Collector ===")
        try:
            stats = run_collector(seed_hint=None)
        except CollectionError as e:
            print(f"\n[cloud_pipeline] ❌ 수집 실패 — {e}")
            print("[cloud_pipeline] 통계·페이지를 갱신하지 않고 종료합니다 (직전 정상본 유지).")
            write_step_summary([
                "## admedical cloud_pipeline — 수집 실패",
                "",
                f"- {e}",
                "- 통계·HTML 무변경 — 직전 정상 데이터가 사이트에 그대로 남습니다.",
                "- 다음 예약 실행에서 다시 시도합니다. 계속되면 API 차단 여부를 확인하세요.",
            ])
            return 1

        # 2. OCR + Supabase upload
        print("\n=== 2/4 OCR + Supabase ===")
        sb = db()
        n_uploaded = process_new_reviews(sb)
        print(f"[OCR] 업로드 완료: {n_uploaded}건")

        # 3~4. Stats + TOP20 + 정적 렌더 + 진료과 페이지
        results = run_stats_and_top20()

        elapsed = time.time() - started
        print(f"\n[cloud_pipeline] 완료 (소요 {elapsed/60:.1f}분)")
        log_summary(stats, n_uploaded, results, elapsed / 60)
        return 0
    except Exception as e:
        print(f"\n[cloud_pipeline] ❌ 예기치 못한 오류로 중단: {type(e).__name__}: {e}")
        write_step_summary([
            "## admedical cloud_pipeline — 오류로 중단",
            "",
            f"- `{type(e).__name__}: {e}`",
            "- 갱신 도중의 결과물은 커밋되지 않았을 수 있습니다.",
        ])
        raise
    finally:
        # 임시 폴더 정리
        try:
            shutil.rmtree(TMP_DIR, ignore_errors=True)
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
