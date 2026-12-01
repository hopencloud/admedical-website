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
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from news_sources import NewsItem

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).parent.parent
DATA = ROOT / "website" / "assets" / "data"
BASE_URL = "https://www.admedical.co.kr"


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

    lead_expr = top5[0]["expression"] if top5 else ""
    riser_expr = risers[0][0] if risers else ""

    # 각도를 돌려가며 쓴다.
    #
    # 예전에는 늘 "'X' 표현이 늘었다" 한 가지 틀이었다. 그래서 제목이 매번
    # 비슷하게 나왔고, 최종 제목 중복 검사(바이그램 유사도 0.28)에 매일 걸려
    # 17일 내리 0편이 나갔다 (2026-10-09 ~ 10-26). 기사 내용도 똑같아 보인다.
    #
    # 날짜로 각도를 고르되, 그 각도에 쓸 데이터가 없으면 다음 것으로 넘어간다.
    # 같은 각도가 다시 돌아올 때쯤이면 주간 집계가 갱신돼 있다.
    angles = []

    if riser_expr:
        angles.append((
            f"{weekly.get('label', '지난주')} 대비 이번 주 '{riser_expr}' 표현이 더 자주 통과됐다",
            f"'{riser_expr}' 가 어떤 맥락에서 쓰였는지, 비슷한 문구를 준비하는 마케터가 "
            f"무엇을 확인해야 하는지 짚는다.",
            "riser",
        ))

    if dept5:
        d0 = dept5[0]
        angles.append((
            f"{d0['dept']} 광고 {d0['ads_analyzed']}건에서 반복되는 문구 — "
            f"통과 시안은 무엇을 강조하나",
            f"{d0['dept']} 통과 시안이 공통으로 내세우는 것과, 그것을 그대로 베껴 쓸 때의 "
            f"위험을 짚는다.",
            "dept-focus",
        ))

    if last_week.get("count"):
        d = last_week.get("delta", 0)
        move = "늘었다" if d > 0 else ("줄었다" if d < 0 else "지난주와 같았다")
        angles.append((
            f"{weekly.get('label', '지난주')} 심의 통과 {last_week['count']}건 — "
            f"지지난주보다 {abs(d)}건 {move}",
            "통과 건수의 움직임이 심의 처리 속도와 광고 집행 일정에 어떤 뜻인지 짚는다.",
            "weekly-count",
        ))

    if top5:
        angles.append((
            f"심의를 통과한 광고가 가장 많이 쓴 말 — '{lead_expr}' 외 {len(top5) - 1}개",
            "상위 표현들이 공통으로 피해 간 것(효과 단정·최상급)이 무엇인지 짚는다.",
            "top-expressions",
        ))

    if len(dept5) >= 3:
        names = ", ".join(x["dept"] for x in dept5[:3])
        angles.append((
            f"진료과마다 다른 광고 문구 — {names} 비교",
            "같은 의료광고라도 진료과별로 무엇을 내세우는지 대비해 보여준다.",
            "dept-compare",
        ))

    if not angles:
        return None

    # 최근에 안 쓴 각도를 고른다.
    #
    # 예전에는 `ordinal % len(angles)` 만 썼다. 각도 개수가 날마다 변하면
    # (집계 데이터가 모자라 어떤 각도가 빠지는 날이 있다) 주기가 무너져서
    # **격일로 같은 각도가 돌아온다.** 2026-11-28~12-01 에 각도 4종이 살아
    # 있었는데도 top-expressions / dept-compare 둘만 번갈아 나왔고,
    # 11-29 와 12-01 기사 제목이 거의 같아졌다
    # ("의료광고 심의 통과 문구, 진료과별 차이점" / "진료과별 의료광고 문구 차이 분석").
    #
    # 날짜 회전은 동순위 때의 섞기용으로만 남긴다.
    recent = [k for k in (recent_angles or []) if k]

    def staleness(key: str) -> int:
        """작을수록 먼저 쓴다. 0 = 최근 목록에 아예 없음."""
        if key not in recent:
            return 0
        return len(recent) - recent.index(key)

    start = (datetime.now(KST).date().toordinal()) % len(angles)
    ordered = angles[start:] + angles[:start]
    topic, angle, angle_key = min(ordered, key=lambda a: staleness(a[2]))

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
    }
