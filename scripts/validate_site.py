"""
사이트 불변조건 검사 — 배포 전/후 자동 점검.

왜 있는가:
    실제로 새어나간 버그들이다. 전부 사람이 눈으로 봐야만 발견되던 것들이라
    검사 항목으로 고정한다.

      · 사이트맵의 .html 확장자가 되살아나 12개 URL 이 308 리다이렉트를 탐
        (네이버는 리디렉션 URL 을 수집 실패 처리한다)
      · 아직 게시 전인 날을 '0건'으로 표시해 심의가 0건이었던 것처럼 보임
      · 헤더가 JS 주입이라 크롤러에게 내부 링크가 안 보임
      · 이미지 alt 누락

사용:
    python scripts/validate_site.py            # 로컬 파일 검사 (커밋 전)
    python scripts/validate_site.py --live     # 배포된 사이트까지 검사
    python scripts/validate_site.py --live-only

실패하면 종료 코드 1. CI 가 이걸 보고 막는다.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).parent.parent
WEB = ROOT / "website"
BASE_URL = "https://www.admedical.co.kr"

# 검색엔진 소유확인용 파일 — 규칙 적용 대상이 아니다
SKIP_NAMES = {
    "naver48bf0a622da5771affd07f27cfa1ad53.html",
    "naver536ba2b5323508822dfc8329784571b2.html",
}
SKIP_DIRS = {"admin"}          # 관리자 페이지는 noindex 영역

# 2026-12-26 P0: 뉴스 자동발행 중단 (news-daily 워크플로 disable, 자체 집계는 월 1회로 제한).
# 매일 1편 발행을 전제로 한 "기사 공백·신선도" 검사는 중단 중에는 경고만 남긴다.
# 자동발행을 다시 켜면 False 로 되돌릴 것.
NEWS_AUTOPUBLISH_PAUSED = True

failures: list[str] = []
warnings: list[str] = []


def fail(check: str, detail: str) -> None:
    failures.append(f"{check}: {detail}")


def warn(check: str, detail: str) -> None:
    warnings.append(f"{check}: {detail}")


def public_pages() -> list[Path]:
    return [p for p in sorted(WEB.rglob("*.html"))
            if p.name not in SKIP_NAMES and not SKIP_DIRS & set(p.parts)]


def rel(p: Path) -> str:
    return str(p.relative_to(WEB))


# ==========================================================
# 로컬 파일 검사
# ==========================================================

def check_internal_links() -> None:
    """내부 링크에 .html 이 남으면 cleanUrls 때문에 전부 308 리다이렉트를 탄다."""
    for p in public_pages():
        text = p.read_text(encoding="utf-8")
        bad = re.findall(r'href="(/[^"]*?\.html[^"]*)"', text)
        if bad:
            fail("내부링크 확장자", f"{rel(p)} → {bad[:3]}")

    js = (WEB / "assets" / "js" / "site.js").read_text(encoding="utf-8")
    bad = re.findall(r'href="(/[^"]*?\.html[^"]*)"', js)
    if bad:
        fail("내부링크 확장자", f"site.js → {bad[:3]}")


# 2026-12-23 admedical.org 개편으로 사라진 옛 조회 URL. 302 로 로그인 페이지에 보내
# 공개 조회가 안 된다(2026-12-26 죽은 링크 정리). 새 공개 주소는 아래 값이다.
RETIRED_URLS = {
    "www.admedical.org/application/approval_confirm.do": "https://admedical.org/approval-check/",
    "www.admedical.org/application/approval_confirm_proc.do": "https://admedical.org/approval-check/",
}


def check_retired_links() -> None:
    """개편으로 죽은 옛 admedical.org 링크가 HTML·JS 에 다시 들어오면 실패."""
    targets = public_pages() + sorted((WEB / "assets" / "js").glob("*.js"))
    for p in targets:
        text = p.read_text(encoding="utf-8")
        for old, new in RETIRED_URLS.items():
            if old in text:
                fail("죽은 링크", f"{rel(p)} → {old} (새 주소: {new})")


def check_static_header() -> None:
    """헤더가 JS 주입으로 남아 있으면 네이버 Yeti 가 내부 링크를 못 읽는다."""
    for p in public_pages():
        text = p.read_text(encoding="utf-8")
        if 'id="site-header"' in text:
            fail("헤더 정적화", f"{rel(p)} 에 JS 주입 슬롯이 남아 있음")
        elif "site-header:begin" not in text:
            fail("헤더 정적화", f"{rel(p)} 에 정적 헤더가 없음")


def check_images_alt() -> None:
    for p in public_pages():
        for tag in re.findall(r"<img\b[^>]*>", p.read_text(encoding="utf-8")):
            m = re.search(r'alt="([^"]*)"', tag)
            if not m:
                fail("이미지 alt", f"{rel(p)} → alt 속성 없음: {tag[:70]}")
            elif not m.group(1).strip():
                fail("이미지 alt", f"{rel(p)} → alt 가 비어 있음: {tag[:70]}")


def check_headings() -> None:
    """H1 은 정확히 1개, H2 는 최소 1개. 검색엔진이 문서 구조를 읽는 기준이다."""
    for p in public_pages():
        text = p.read_text(encoding="utf-8")
        h1 = len(re.findall(r"<h1\b", text))
        h2 = len(re.findall(r"<h2\b", text))
        if h1 != 1:
            fail("제목 구조", f"{rel(p)} → H1 이 {h1}개 (정확히 1개여야 함)")
        if h2 < 1:
            fail("제목 구조", f"{rel(p)} → H2 가 없음")


def check_title_tag() -> None:
    """<title> 은 문서에 정확히 1개.

    SVG 안에 툴팁용 <title> 을 넣었더니 네이버 SEO 진단이 '제목 태그 2개' 로
    잡았다. SVG 규격상으로는 문제없지만 검사기는 문서 전체를 센다.
    """
    for p in public_pages():
        n = len(re.findall(r"<title[\s>]", p.read_text(encoding="utf-8")))
        if n != 1:
            fail("제목 태그", f"{rel(p)} → <title> 이 {n}개 (정확히 1개여야 함)")


def check_description_length() -> None:
    """네이버는 페이지 설명을 80자 이내로 권장한다. 넘으면 잘려 나온다."""
    for p in public_pages():
        m = re.search(r'<meta name="description" content="([^"]*)"',
                      p.read_text(encoding="utf-8"))
        if m and len(m.group(1)) > 80:
            warn("페이지 설명", f"{rel(p)} → {len(m.group(1))}자 (권장 80자 이내)")


def check_prerender() -> None:
    """알맹이가 JS 렌더로만 존재하면 안 된다.

    /top20 은 순위표 전체가, 메인은 통계 숫자 전체가 JS 로만 그려졌다.
    크롤러가 받는 HTML 에는 "로딩 중...", "- 건" 만 있었고 /top20 의 정적 본문은
    559자였다. 구글 애드센스가 '가치가 별로 없는 콘텐츠' 로 반려한 직접 원인이다
    (2026-08-10). scripts/prerender_static.py 가 채운다.
    """
    targets = [("top20.html", "top20", 20), ("index.html", "stats", 1)]
    for name, key, min_items in targets:
        text = (WEB / name).read_text(encoding="utf-8")
        m = re.search(rf"<!-- prerender:{key}:begin -->(.*?)<!-- prerender:{key}:end -->",
                      text, flags=re.S)
        if not m:
            fail("정적 렌더", f"{name} → prerender:{key} 마커가 없음")
            continue
        body = re.sub(r"<[^>]+>", "", m.group(1)).strip()
        if len(body) < 100:
            fail("정적 렌더", f"{name} → prerender:{key} 가 비어 있음 "
                              f"(prerender_static.py 를 돌려야 함)")
        if min_items > 1 and m.group(1).count("<li") < min_items:
            fail("정적 렌더", f"{name} → 항목이 {m.group(1).count('<li')}개 "
                              f"({min_items}개 이상이어야 함)")

    # 메인 첫 화면 숫자판. 마커 블록 밖이라 2026-08-10 반려 뒤에도 "-" 로 남아 있었고
    # 2026-09-20 재반려 때까지 크롤러는 빈 숫자판을 봤다.
    index_text = (WEB / "index.html").read_text(encoding="utf-8")
    for tile_id in ("stat-yesterday", "stat-week", "stat-last-week", "stat-last-month"):
        m = re.search(rf'<div id="{tile_id}"[^>]*>(.*?)</div>', index_text, flags=re.S)
        if not m:
            fail("정적 렌더", f"index.html → #{tile_id} 를 찾을 수 없음")
            continue
        value = re.sub(r"<[^>]+>", "", m.group(1)).strip()
        if not value or value in {"-", "–", "—"}:
            fail("정적 렌더", f"index.html → #{tile_id} 가 '{value or '빈칸'}' "
                              f"(prerender_static.py 를 돌려야 함)")


def check_dataset_schema() -> None:
    """Dataset 스키마의 description 은 50~5000자.

    구글이 요구하는 범위다. 벗어나면 검색결과에서 그 기능이 아예 빠진다
    ('심각한 문제'). meta description 을 네이버 기준 80자로 자른 걸 그대로
    재사용해서 /expressions/* 11개가 전부 31~48자로 나갔다 (2026-10-22).
    """
    for p in public_pages():
        for block in re.findall(
                r'<script type="application/ld\+json">(.*?)</script>',
                p.read_text(encoding="utf-8"), flags=re.S):
            try:
                data = json.loads(block)
            except json.JSONDecodeError:
                continue
            if data.get("@type") != "Dataset":
                continue
            n = len(data.get("description", ""))
            if not 50 <= n <= 5000:
                fail("Dataset 스키마",
                     f"{rel(p)} → description 이 {n}자 (구글 요구: 50~5000자)")


def check_social_meta() -> None:
    """OG/트위터 카드 필수 필드. 공유·네이버 미리보기에 직접 쓰인다."""
    required = [
        ('property="og:title"', "og:title"),
        ('property="og:description"', "og:description"),
        ('property="og:image"', "og:image"),
        ('property="og:image:alt"', "og:image:alt"),
        ('property="og:url"', "og:url"),
        ('property="og:locale"', "og:locale"),
        ('name="twitter:card"', "twitter:card"),
        ('name="twitter:image"', "twitter:image"),
        ('name="description"', "meta description"),
    ]
    for p in public_pages():
        text = p.read_text(encoding="utf-8")
        missing = [label for needle, label in required if needle not in text]
        if missing:
            fail("소셜/메타", f"{rel(p)} → 누락: {', '.join(missing)}")


def check_interactive_assets() -> None:
    """폼만 있고 동작 스크립트가 없으면 눌러도 아무 일도 안 일어난다.

    실제로 /contact 에 폼을 넣으면서 동작 스크립트를 빠뜨려
    사용자가 눌러도 아무 일도 일어나지 않는 상태로 배포됐다.
    """
    pairs = [
        ("ad-slot", "/assets/js/ads.js", "광고 슬롯"),
    ]
    for p in public_pages():
        text = p.read_text(encoding="utf-8")
        for marker, script, label in pairs:
            if marker in text and script not in text:
                fail("스크립트 누락", f"{rel(p)} → {label}은 있는데 {script} 가 없음")

    for name in ("ads.js", "site.js"):
        if not (WEB / "assets" / "js" / name).exists():
            fail("스크립트 누락", f"assets/js/{name} 파일이 없음")


def check_canonical() -> None:
    for p in public_pages():
        text = p.read_text(encoding="utf-8")
        m = re.search(r'<link rel="canonical" href="([^"]+)"', text)
        if not m:
            fail("canonical", f"{rel(p)} 에 canonical 없음")
            continue
        if ".html" in m.group(1):
            fail("canonical", f"{rel(p)} → 확장자 포함: {m.group(1)}")
        if not m.group(1).startswith(BASE_URL):
            fail("canonical", f"{rel(p)} → 절대 URL 아님: {m.group(1)}")


def check_jsonld() -> None:
    for p in public_pages():
        blocks = re.findall(
            r'<script type="application/ld\+json">(.*?)</script>',
            p.read_text(encoding="utf-8"), flags=re.S)
        for i, block in enumerate(blocks):
            try:
                json.loads(block)
            except json.JSONDecodeError as e:
                fail("JSON-LD", f"{rel(p)} #{i + 1} 파싱 실패: {e}")


def check_sitemap() -> None:
    path = WEB / "sitemap.xml"
    if not path.exists():
        fail("사이트맵", "sitemap.xml 없음")
        return

    text = path.read_text(encoding="utf-8")
    try:
        ET.fromstring(text.encode())
    except ET.ParseError as e:
        fail("사이트맵", f"XML 파싱 실패: {e}")
        return

    locs = re.findall(r"<loc>(.*?)</loc>", text)
    bad = [u for u in locs if ".html" in u]
    if bad:
        fail("사이트맵", f"확장자 포함 URL {len(bad)}개 → {bad[:3]}")

    dupes = {u for u in locs if locs.count(u) > 1}
    if dupes:
        fail("사이트맵", f"중복 URL: {sorted(dupes)[:3]}")

    # 실제 파일이 있는 공개 페이지가 사이트맵에 빠지지 않았는지
    # (2026-12-26 P0: noindex 페이지 — keywords/*, questions/* — 는 사이트맵에 넣지 않는 것이 정책이다)
    for p in public_pages():
        if 'name="robots" content="noindex' in p.read_text(encoding="utf-8"):
            continue
        slug = rel(p).removesuffix(".html").removesuffix("/index")
        url = f"{BASE_URL}/" if slug in ("index", "") else f"{BASE_URL}/{slug}"
        if url not in locs:
            warn("사이트맵", f"{rel(p)} 누락 ({url})")

    check_sitemap_lastmod(text)


def check_sitemap_lastmod(text: str) -> None:
    """기사 lastmod 가 한꺼번에 '방금' 으로 갱신됐는지 (2026-12-08).

    lastmod 를 파일 수정시각(st_mtime)으로 정하고 있었다. GitHub Actions 러너는
    매번 새로 checkout 하므로 모든 파일의 mtime 이 checkout 시각이 되고, 그래서
    기사 79편의 lastmod 가 **매일 오늘 날짜로** 바뀌었다. `indexnow.py
    --changed 2` 의 "최근 변경분만" 필터가 무력화돼 매일 전체를 재제출했다.
    빙·네이버가 "모든 페이지가 매일 바뀐다" 고 보면 lastmod 신호를 무시한다.

    **과거 날짜에 몰린 것은 정상이다.** 2026-11-02 에 뉴스레터를 걷어내면서
    기사 46편을 한꺼번에 고쳤고, 그건 실제로 그날 바뀐 것이다. 비정상은
    "전부 방금 바뀐 것으로 되어 있다" 쪽이므로 **오늘·어제 날짜만** 본다.
    과거 날짜로 검사하면 정당한 일괄 수정 때문에 영구히 경고가 남는다.
    """
    arts: list[str] = []
    for block in re.findall(r"<url>(.*?)</url>", text, flags=re.S):
        loc = re.search(r"<loc>(.*?)</loc>", block)
        lm = re.search(r"<lastmod>(.*?)</lastmod>", block)
        if loc and lm and "/news/" in loc.group(1):
            arts.append(lm.group(1)[:10])
    if len(arts) < 10:
        return

    today = datetime.now(KST).date()
    fresh = sum(1 for d in arts
                if d in (today.isoformat(), (today - timedelta(days=1)).isoformat()))
    share = fresh / len(arts)
    if share >= 0.5:
        fail("사이트맵 lastmod",
             f"기사 {len(arts)}개 중 {fresh}개({share:.0%})의 lastmod 가 오늘·어제입니다 — "
             f"lastmod 가 파일 mtime 으로 돌아갔을 가능성이 큽니다. "
             f"이대로면 indexnow 가 매일 전체를 재제출합니다 "
             f"(news_render._file_mtime 은 git 커밋 날짜를 써야 합니다)")


def check_rss() -> None:
    path = WEB / "rss.xml"
    if not path.exists():
        warn("RSS", "rss.xml 없음 (아직 글이 없으면 정상)")
        return
    try:
        root = ET.fromstring(path.read_text(encoding="utf-8").encode())
    except ET.ParseError as e:
        fail("RSS", f"XML 파싱 실패: {e}")
        return
    for item in root.findall(".//item"):
        link = (item.findtext("link") or "")
        if ".html" in link:
            fail("RSS", f"확장자 포함 링크: {link}")
        if not item.findtext("title"):
            fail("RSS", "제목 없는 item 존재")


def check_news_index() -> None:
    path = WEB / "assets" / "data" / "news-index.json"
    if not path.exists():
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    posts = data.get("posts", [])

    for post in posts:
        html = WEB / "news" / f"{post['slug']}.html"
        if not html.exists():
            fail("뉴스 인덱스", f"{post['slug']} → HTML 파일 없음")
        for field in ("title", "summary", "date"):
            if not post.get(field):
                fail("뉴스 인덱스", f"{post['slug']} → {field} 비어 있음")
        cover = post.get("cover")
        if cover and not (WEB / cover.lstrip("/")).exists():
            fail("뉴스 인덱스", f"{post['slug']} → 표지 이미지 없음: {cover}")

    slugs = [p["slug"] for p in posts]
    if len(slugs) != len(set(slugs)):
        fail("뉴스 인덱스", "중복 slug 존재")

    # 썸네일 — 목록·메인·SNS 공유에 쓰인다
    for post in posts:
        thumb = post.get("thumb")
        if not thumb:
            fail("뉴스 썸네일", f"{post['slug']} → 썸네일 없음")
        elif not (WEB / thumb.lstrip("/")).exists():
            fail("뉴스 썸네일", f"{post['slug']} → 파일 없음: {thumb}")

    # 최신 글이 먼저 와야 한다 (같은 날 여러 편이면 발행 시각으로 비교)
    keys = [p.get("published_at") or f'{p["date"]}T00:00:00+09:00' for p in posts]
    if keys != sorted(keys, reverse=True):
        fail("뉴스 정렬", "최신 글이 맨 위가 아님 — news-index.json 정렬 확인 필요")

    # 주제 이탈 — 해외환자 유치·의료관광, 특정 병원 한 곳의 소식 (2026-11-05)
    # "인천세종병원의 해외 환자 유치 사례" 가 실제로 발행됐다. 심의와 무관한
    # 병원 홍보 글이었고 의료진 실명까지 들어갔다.
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        import news_sources
    except Exception:
        return
    for post in posts:
        title = post["title"]
        if news_sources.is_offtopic(title):
            fail("뉴스 주제", f"{post['slug']} → 사이트 주제 밖(해외환자·의료관광): {title}")
        elif news_sources.is_institution_story(title):
            fail("뉴스 주제", f"{post['slug']} → 특정 병원 소식(홍보): {title}")

    check_data_story_angles()
    check_news_day_gaps(posts)


def check_news_day_gaps(posts: list[dict]) -> None:
    """발행이 빠진 날이 중간에 있는지.

    신선도 검사(`check_live_news_freshness`)는 **최신 기사의 나이**만 본다.
    그래서 흐름 중간에 뚫린 구멍은 못 잡는다 — 2026-12-02 가 그랬다.
    최신 기사가 12-03 이라 나이는 0일이었고 검사는 조용했다.

    원인은 발행 실패가 아니었다. GitHub 예약 실행이 최대 20시간 밀려
    12-02 UTC 분이 한국시간 12-03 01:19 에 돌았다. 실행은 "신규 1편" 으로
    성공했으므로 실패 알림도 없었다.

    이미 지난 구멍은 메울 수 없으므로 경고로 둔다. 실패로 하면 과거의
    구멍 하나가 이후 모든 배포를 영구히 막는다.
    """
    if NEWS_AUTOPUBLISH_PAUSED:
        return
    days = sorted({p["date"] for p in posts if p.get("date")}, reverse=True)[:14]
    if len(days) < 3:
        return
    try:
        have = {date.fromisoformat(d) for d in days}
    except ValueError:
        return

    newest, oldest = max(have), min(have)
    missing = []
    cur = oldest
    while cur < newest:
        cur += timedelta(days=1)
        if cur not in have and cur != newest:
            missing.append(cur.isoformat())

    if missing:
        warn("뉴스 발행 공백",
             f"기사가 없는 날: {', '.join(missing)} "
             f"(하루 1편이 설계값이다. 예약 실행이 밀리면 한국시간 날짜가 "
             f"넘어가 그날이 비고, 실행은 성공으로 남아 알림이 없다)")


def check_data_story_angles() -> None:
    """자체 집계 기사 정책 — 2026-12-26 P0 개편: 월 1회(28일 간격) · 고정 각도 1종.

    예전에는 5개 각도(riser/dept-focus/weekly-count/top-expressions/dept-compare)를
    날마다 돌려쓰며 같은 주간 데이터를 여러 편으로 재발행했다. 그 템플릿 기사 66편이
    애드센스 '가치가 별로 없는 콘텐츠' 반려의 핵심 원인이었다.
    이제 검사할 것은:
      1) build_topic 이 고정 각도(ANGLE_KEY) 하나만 내고, angle_key 를 갖는가
      2) news_data_story.data_story_due 가 28일 간격을 강제하는가
         (오늘 쓴 직후 = False, 28일 뒤 = True)
      3) 2026-12-27 이후 발행분에 자체 집계 기사가 28일 안에 다시 나오지 않았는가
    """
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import news_data_story
    except Exception as e:
        fail("자체 집계 각도", f"news_data_story 를 읽을 수 없음: {e}")
        return

    topic = news_data_story.build_topic([])
    if not topic:
        warn("자체 집계 각도", "build_topic 이 주제를 만들지 못했습니다 "
                              "(weekly_top20 10개 미만 또는 진료과 집계 없음)")
        return
    key = topic.get("angle_key")
    if not key:
        fail("자체 집계 각도", "build_topic 결과에 angle_key 가 없습니다")
        return
    fixed = getattr(news_data_story, "ANGLE_KEY", key)
    if key != fixed:
        fail("자체 집계 각도", f"각도가 고정 ANGLE_KEY({fixed}) 가 아닙니다: {key}")
        return

    interval = getattr(news_data_story, "MIN_INTERVAL_DAYS", 0)
    if interval < 28:
        fail("자체 집계 간격", f"MIN_INTERVAL_DAYS={interval} — 월 1회(28일) 이상이어야 합니다")
        return

    today = datetime.now(KST).date()
    sample = [{"date": today.isoformat(), "angle_key": key}]
    if news_data_story.data_story_due(sample, today):
        fail("자체 집계 간격", "오늘 자체 집계 기사를 쓴 직후인데도 data_story_due 가 True 입니다")
        return
    if not news_data_story.data_story_due(sample, today + timedelta(days=interval)):
        fail("자체 집계 간격", f"{interval}일 뒤인데도 data_story_due 가 False 입니다")
        return

    try:
        idx = json.loads((WEB / "assets" / "data" / "news-index.json").read_text(encoding="utf-8"))
        posts = idx.get("posts", [])
    except Exception:
        posts = []
    cutoff = date(2026, 12, 27)   # 2026-12-26 P0 정리 이후 발행분만 본다 (유산 기사는 예외)
    ds = sorted(date.fromisoformat(p["date"]) for p in posts
                if news_data_story.is_data_story_post(p) and p.get("date")
                and date.fromisoformat(p["date"]) >= cutoff)
    for a, b in zip(ds, ds[1:]):
        if (b - a).days < interval:
            fail("자체 집계 간격",
                 f"{a} · {b} 자체 집계 기사 간격이 {(b - a).days}일 — "
                 f"월 1회({interval}일) 정책 위반")
            return

SKIP_FRESHNESS = False


def check_statistics() -> None:
    """아직 게시 전인 날을 0건으로 노출하면 '심의 0건'으로 잘못 읽힌다."""
    path = WEB / "assets" / "data" / "statistics.json"
    if not path.exists():
        fail("통계", "statistics.json 없음")
        return

    data = json.loads(path.read_text(encoding="utf-8"))
    y = data.get("yesterday") or {}

    if y.get("count", 0) <= 0:
        fail("통계", f"최근 집계일({y.get('date')})이 0건 — 집계 전 데이터가 그대로 노출됨")

    chart = data.get("chart_30d") or []
    if not any(r.get("count", 0) > 0 for r in chart):
        fail("통계", "30일 그래프에 실측값이 하나도 없음")

    # 데이터가 며칠째 안 들어오면 수집이 멈춘 것.
    #
    # 2026-12-26부터 수집은 GitHub Actions(daily-pipeline.yml)에서 돈다.
    # 수집이 실패하거나 커밋·푸시가 막히면 조용히 멈추므로 여기서 잡아 알린다.
    # (옛 사이트의 데이터센터 IP 차단은 2026-12-23 개편 API 로 해소됨 — CLAUDE.md 참고)
    #
    # 의협은 심의 결과를 며칠 늦게 올린다. 금요일치가 마지막이면 월요일 아침에
    # 이미 3일 전이고, 게시가 하루이틀 더 밀리면 5일까지 간다.
    # 4일로 잡았더니 정상 상황에서도 경보가 울렸다. 6일로 둔다.
    try:
        last = max((r["date"] for r in chart if r.get("count", 0) > 0), default=None)
        if last:
            behind = (datetime.now(KST).date() - date.fromisoformat(last)).days
            if SKIP_FRESHNESS:
                if behind >= 3:
                    warn("통계", f"최신 데이터가 {behind}일 전({last})")
            elif behind >= 6:
                fail("통계", f"최신 데이터가 {behind}일 전({last}) — 수집이 멈춘 것으로 보입니다. "
                             f"맥북 전원과 daily_pipeline 로그를 확인하세요.")
            elif behind >= 3:
                warn("통계", f"최신 데이터가 {behind}일 전({last})")
    except Exception:
        pass


def check_adsense_and_robots() -> None:
    ads = WEB / "ads.txt"
    if not ads.exists() or "pub-" not in ads.read_text(encoding="utf-8"):
        fail("ads.txt", "게시자 ID 레코드가 없음")

    robots = WEB / "robots.txt"
    if not robots.exists():
        fail("robots.txt", "파일 없음")
    else:
        text = robots.read_text(encoding="utf-8")
        if "sitemap.xml" not in text.lower():
            fail("robots.txt", "Sitemap 라인 없음")

    missing = [rel(p) for p in public_pages()
               if "googlesyndication" not in p.read_text(encoding="utf-8")]
    if missing:
        fail("애드센스 스니펫", f"누락 {len(missing)}개 → {missing[:3]}")


# ==========================================================
# 라이브 검사
# ==========================================================

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _head(url: str) -> tuple[int, str]:
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": "admedical-validator/1.0"})
    try:
        r = opener.open(req, timeout=20)
        return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception as e:
        return 0, str(e)


def check_live() -> None:
    code, body = _head(f"{BASE_URL}/sitemap.xml")
    if code != 200:
        fail("라이브 사이트맵", f"HTTP {code}")
        return

    locs = re.findall(r"<loc>(.*?)</loc>", body)
    for url in locs:
        status, _ = _head(url)
        if status != 200:
            fail("라이브 URL", f"HTTP {status} (리다이렉트/오류) — {url}")

    for path in ("/rss.xml", "/robots.txt", "/ads.txt", "/llms.txt"):
        status, _ = _head(BASE_URL + path)
        if status != 200:
            fail("라이브 파일", f"HTTP {status} — {path}")

    # 네이버 회귀 방지: JS 없이 읽히는 본문·내부 링크가 충분한가
    status, home = _head(BASE_URL + "/")
    if status == 200:
        static = re.sub(r"<script.*?</script>", " ", home.split("<body")[1], flags=re.S)
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", static)).strip()
        links = set(re.findall(r'href="(/[^"#?]*)', static))
        if len(text) < 1000:
            fail("라이브 메인", f"JS 없이 읽히는 본문이 {len(text)}자 (1,000자 미만)")
        if len(links) < 10:
            fail("라이브 메인", f"정적 내부링크가 {len(links)}개 (10개 미만)")

    check_live_statistics()
    check_live_news_freshness()


def check_live_news_freshness() -> None:
    """기사가 며칠째 안 나오고 있지 않은지.

    "실패"가 아니라 "조용히 아무것도 안 함"은 알림이 오지 않는다.
    워크플로는 매일 success 인데 news_runs 는 "발행 조건을 만족한 기사 없음" 으로
    끝나고 있었고, 그렇게 17일간 신규 0편이었다 (2026-10-09 ~ 10-26).
    통계에는 신선도 검사가 있었지만 기사에는 없어서 아무도 몰랐다.
    """
    status, body = _head(f"{BASE_URL}/assets/data/news-index.json")
    if status != 200:
        fail("라이브 기사", f"news-index.json HTTP {status}")
        return
    try:
        posts = json.loads(body).get("posts") or []
    except json.JSONDecodeError as e:
        fail("라이브 기사", f"파싱 실패: {e}")
        return
    if not posts:
        fail("라이브 기사", "기사가 하나도 없습니다")
        return

    latest = max((p.get("date") or "") for p in posts)
    try:
        age = (datetime.now(KST).date() - date.fromisoformat(latest)).days
    except ValueError:
        fail("라이브 기사", f"최신 기사 날짜를 읽을 수 없음: {latest!r}")
        return

    # 기준을 3일에서 2일로 좁혔다. 하루 1편이 설계값이므로 이틀 공백은
    # 연속 두 번 반려됐다는 뜻이다. 2026-11-23·24 가 둘 다 "발행 조건을 만족한
    # 기사 없음" 으로 끝났는데 간격이 정확히 3일이어서 검사가 침묵했다.
    if age > 2 and NEWS_AUTOPUBLISH_PAUSED:
        warn("라이브 기사", f"신규 기사가 {age}일째 없음 (최신 {latest}) — "
                            f"2026-12-26 자동발행 중단 중이라 정상")
    elif age > 2:
        fail("라이브 기사",
             f"신규 기사가 {age}일째 없습니다 (최신 {latest}). "
             f"워크플로가 success 로 끝나도 발행이 0편일 수 있습니다 — "
             f"Supabase news_runs 의 detail 을 확인하세요")
    elif age > 2:
        warn("라이브 기사", f"최신 기사가 {latest} ({age}일 전)")


def check_live_statistics() -> None:
    """라이브가 서빙하는 통계가 멈춰 있지 않은지.

    로컬 파일만 보면 절대 못 잡는 종류의 사고가 있다. 맥북 파이프라인이 통계를
    제대로 만들어도 git push 가 rejected 되면 사이트에는 옛날 숫자가 그대로 남는다.
    뉴스 발행이 GitHub Actions 로 매일 돌기 시작한 뒤로 원격이 항상 앞서 있어서
    8/11~8/19 아흐레 동안 통계가 한 번도 반영되지 않았는데 아무도 몰랐다.
    """
    status, body = _head(f"{BASE_URL}/assets/data/statistics.json")
    if status != 200:
        fail("라이브 통계", f"statistics.json HTTP {status}")
        return
    try:
        data = json.loads(body)
    except json.JSONDecodeError as e:
        fail("라이브 통계", f"파싱 실패: {e}")
        return

    generated = (data.get("generated_at") or "")[:10]
    try:
        age = (datetime.now(KST).date() - date.fromisoformat(generated)).days
    except ValueError:
        fail("라이브 통계", f"generated_at 을 읽을 수 없음: {generated!r}")
        return

    if age > 2:
        fail("라이브 통계",
             f"사이트 통계가 {age}일째 그대로입니다 (생성 {generated}). "
             f"맥북 파이프라인의 git push 가 막혔을 가능성이 큽니다 — "
             f"'git pull --rebase origin main && git push origin main'")
    elif age > 1:
        warn("라이브 통계", f"생성 {generated} ({age}일 전)")


# ==========================================================

def main() -> int:
    ap = argparse.ArgumentParser(description="사이트 불변조건 검사")
    ap.add_argument("--live", action="store_true", help="배포된 사이트까지 검사")
    ap.add_argument("--live-only", action="store_true", help="라이브만 검사")
    ap.add_argument("--skip-freshness", action="store_true",
                    help="통계 신선도 검사 제외 (뉴스 발행 전 검사용). "
                         "수집이 밀린 것과 기사 품질은 별개 문제다.")
    args = ap.parse_args()

    global SKIP_FRESHNESS
    SKIP_FRESHNESS = args.skip_freshness

    if not args.live_only:
        for fn in (check_internal_links, check_retired_links, check_static_header, check_images_alt,
                   check_headings, check_title_tag, check_description_length,
                   check_social_meta, check_dataset_schema, check_prerender,
                   check_interactive_assets,
                   check_canonical, check_jsonld,
                   check_sitemap, check_rss, check_news_index, check_statistics,
                   check_adsense_and_robots):
            try:
                fn()
            except Exception as e:
                fail(fn.__name__, f"검사 자체가 실패: {type(e).__name__}: {e}")

    if args.live or args.live_only:
        try:
            check_live()
        except Exception as e:
            fail("check_live", f"검사 자체가 실패: {type(e).__name__}: {e}")

    for w in warnings:
        print(f"  [경고] {w}")

    if failures:
        print(f"\n실패 {len(failures)}건:")
        for f in failures:
            print(f"  ✗ {f}")
        return 1

    print(f"\n통과 — 문제 없음 (경고 {len(warnings)}건)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
