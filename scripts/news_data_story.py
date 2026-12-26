"""뉴스가 없는 날 쓰는 기사 — 우리 심의 데이터가 근거다.

왜 있는가:
    주제를 의료광고·마케팅으로 좁히고 나니 발행이 0편인 날이 생겼다.
    2026-09-01 에 후보 178건 중 광고 관련이 하나도 없었다. 당연하다.
    의료광고 규제 뉴스가 매일 나오지는 않는다.

    그렇다고 임상·예산 기사를 억지로 쓰면 사이트 정체성이 무너지고, 안 쓰면
    발행이 끊겨 검색엔진과 애드센스 양쪽에 불리하다.

    답은 우리 데이터다. 심의 통과 시안 15,000건은 다른 곳에 없다.
    이번 주에 어떤 표현이 늘었는지, 어느 진료과가 몰렸는지는 우리만 쓸 수 있고
    독자(병의원 마케터)에게 그대로 쓸모가 있다.

원칙:
    · 숫자는 전부 우리 집계 파일에서만 온다. AI 가 만들지 않는다.
    · 근거로 넘기는 텍스트에 그 숫자가 그대로 들어가므로, 기존 수치 검증
      (unsupported_numbers) 이 그대로 작동한다.
    · 매번 같은 글이 되지 않도록 데이터에서 실제로 달라진 것을 골라 쓴다.

2026-12-26 P0 개편 — 월 1회(28일 간격) 고정 각도 1종:
    · 2026-09-22~12-26 에는 이 데이터로 매일 1편을 썼고, 같은 주간 숫자를 5개 각도
      (riser / dept-focus / weekly-count / top-expressions / dept-compare)로 5일마다
      돌려쓰는 바람에 최근 60편 중 58편이 서로 닮은 템플릿 기사가 됐다.
      애드센스 '가치가 별로 없는 콘텐츠' 반려의 주된 원인이었다.
    · 이제 자체 집계 기사는 news_pipeline.data_story_due() 가 허용할 때만 쓴다 —
      외부 뉴스 주제가 하나도 없는 날 + 직전 자체 집계 기사로부터 MIN_INTERVAL_DAYS(28)일 경과.
    · 각도는 '주간 변화표 + 해석' 1종(ANGLE_KEY) 고정. 같은 주간 데이터를 여러 각도로
      재발행하지 않는다.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from news_sources import NewsItem

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).parent.parent
DATA = ROOT / "website" / "assets" / "data"
BASE_URL = "https://www.admedical.co.kr"

# 자체 집계 기사 최소 간격(일) — 월 1회.
MIN_INTERVAL_DAYS = 28
# 고정 각도 식별자.
ANGLE_KEY = "monthly-trend"


def is_data_story_post(post: dict) -> bool:
    """색인 항목이 자체 집계 기사인가. angle_key 가 있거나 출처가 전부 자체 데이터."""
    if post.get("angle_key"):
        return True
    srcs = post.get("sources") or []
    return bool(srcs) and all(
        (s.get("source") or "").startswith("admedical 자체")
        or str(s.get("link") or "").rstrip("/") == f"{BASE_URL}/top20"
        for s in srcs)


def last_data_story_date(posts: list[dict]) -> str | None:
    """가장 최근 자체 집계 기사의 발행일(YYYY-MM-DD). 없으면 None."""
    ordered = sorted(posts, key=lambda p: p.get("published_at") or f'{p.get("date", "")}T00:00:00+09:00',
                     reverse=True)
    for p in ordered:
        if is_data_story_post(p) and p.get("date"):
            return p["date"]
    return None


def data_story_due(posts: list[dict], today=None) -> bool:
    """오늘 자체 집계 기사를 써도 되는가 — 월 1회(28일) 간격 + 환경변수 스위치.

    NEWS_ALLOW_DATA_STORY=false 면 아예 쓰지 않는다.
    """
    if os.getenv("NEWS_ALLOW_DATA_STORY", "true").strip().lower() in ("0", "false", "no", "off"):
        return False
    last = last_data_story_date(posts)
    if not last:
        return True
    try:
        last_d = datetime.strptime(last, "%Y-%m-%d").date()
    except ValueError:
        return True
    today = today or datetime.now(KST).date()
    return (today - last_d).days >= MIN_INTERVAL_DAYS


def _load(name: str) -> dict:
    p = DATA / name
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _dept_rows() -> list[dict]:
    out = []
    for f in sorted((DATA / "dept").glob("*.json")):
        try:
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except Exception:
            continue
    return sorted(out, key=lambda d: -d.get("ads_analyzed", 0))


def _delta(this: list[dict], last: list[dict]) -> list[tuple[str, int, int]]:
    """양쪽 목록에 **모두 있는** 표현의 증감 (표현, 이번, 지난).

    한쪽에만 있는 표현을 "지난주 0건" 으로 쓰면 거짓말이 된다. TOP20 목록에
    없었을 뿐 실제로는 여러 번 나왔을 수 있다. 우리가 가진 건 상위 20개뿐이므로
    교집합에서만 증감을 말할 수 있다.
    """
    prev = {x["expression"]: x["count"] for x in last}
    out = [(x["expression"], x["count"], prev[x["expression"]])
           for x in this if x["expression"] in prev and x["count"] > prev[x["expression"]]]
    out.sort(key=lambda t: -(t[1] - t[2]))
    return out


def build_topic(recent_angles: list[str] | None = None) -> dict | None:
    """우리 데이터로 오늘 쓸 주제를 만든다. 데이터가 모자라면 None.

    recent_angles — 최근에 쓴 각도 식별자, **최신이 앞**. 여기 없는 각도를
    먼저 쓰고, 전부 썼으면 가장 오래전에 쓴 것을 쓴다.
    """
    stats = _load("statistics.json")
    weekly = _load("weekly_top20.json")
    this_week = _load("this_week_top20.json")
    depts = _dept_rows()

    top = weekly.get("top20") or []
    if not stats or len(top) < 10 or not depts:
        return None

    total = stats.get("total", {})
    last_week = stats.get("last_week", {})
    this_month = stats.get("this_month", {})

    risers = _delta(this_week.get("top20") or [], top)[:6]
    # weekly_top20.json 은 AI 가 '마케팅 가치' 기준으로 고른 순서라 빈도순이 아니다.
    # (1위 16건, 2위 19건 같은 일이 생긴다) "가장 자주" 라고 쓰려면 다시 정렬해야 한다.
    top5 = sorted(top, key=lambda x: -x.get("count", 0))[:5]
    dept5 = depts[:5]

    # 근거 텍스트. 여기 있는 숫자만 기사에 쓸 수 있다.
    lines = [
        f"집계 기간: {weekly.get('label', '지난주')}",
        f"지난주 심의 통과: {last_week.get('count', 0)}건 "
        f"(지지난주 대비 {last_week.get('delta', 0):+d}건)",
        f"전체 인덱싱: {total.get('count', 0)}건 "
        f"({total.get('first_date', '')} ~ {total.get('last_date', '')})",
        f"지난주 분석 대상 광고: {weekly.get('ads_analyzed', 0)}건",
    ]
    # 월초에는 이번 달 누적이 0이라 "0건" 이 오해를 부른다. 값이 있을 때만 넣는다.
    if this_month.get("count"):
        lines.append(f"이번 달 누적: {this_month['count']}건")
    lines += ["", "지난주 가장 자주 통과된 표현:"]
    lines += [f"  {i}. {x['expression']} — {x['count']}건 (예: {', '.join(x['examples'][:2])})"
              for i, x in enumerate(top5, 1)]

    if risers:
        lines += ["", "지난주보다 이번 주에 더 자주 나온 표현 "
                      "(양쪽 상위 20개에 모두 든 것만):"]
        lines += [f"  {e} — 이번 주 {now}건 (지난주 {before}건)"
                  for e, now, before in risers]

    lines += ["", "진료과별 누적 통과 시안:"]
    lines += [f"  {d['dept']} — {d['ads_analyzed']}건 "
              f"(자주 쓰인 표현: {', '.join(x['expression'] for x in d['expressions'][:3])})"
              for d in dept5]

    evidence = "\n".join(lines)

    # 고정 각도 1종 — '주간 변화표 + 해석'.
    #
    # 2026-12-26 P0 개편: 5개 각도 순환(riser / dept-focus / weekly-count /
    # top-expressions / dept-compare)을 폐지했다. 같은 주간 데이터를 각도만 바꿔
    # 5일마다 다시 쓰는 것이 '가치가 별로 없는 콘텐츠' 판정의 핵심 원인이었다.
    # 재발행 간격(월 1회)은 news_pipeline.data_story_due() 가 강제한다.
    label = weekly.get("label", "지난주")
    d = last_week.get("delta", 0)
    move = "늘었다" if d > 0 else ("줄었다" if d < 0 else "지난주와 같았다")
    topic = (f"{label} 심의 통과 {last_week.get('count', 0)}건, "
             f"지지난주보다 {abs(d)}건 {move} — 주간 변화표와 해석")
    angle = ("지난주 통과 건수·상위 표현·진료과별 누적 집계를 표로 정리하고, "
             "증감이 심의 처리 속도와 광고 집행 일정에 어떤 뜻인지 해석한다.")
    angle_key = ANGLE_KEY
    recent_angles = recent_angles or []  # (시그니처 하위호환 — 이제 회전에 쓰지 않는다)

    src = NewsItem(
        title=f"admedical 자체 집계 — {weekly.get('label', '지난주')} 심의 통과 시안 분석",
        link=f"{BASE_URL}/top20",
        summary=evidence,
        published=datetime.now(KST),
        source="admedical 자체 데이터",
        kind="data",
    )

    return {
        "selected": True,
        "topic": topic,
        "angle": angle,
        "sources": [src],
        "reason": "수집된 뉴스에 의료광고 주제가 없어 자체 집계로 대체",
        "is_data_story": True,
        "angle_key": angle_key,
        "cadence": "monthly",
    }
