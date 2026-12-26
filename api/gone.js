// 410 Gone — 2026-12-26 P0 정리에서 삭제한 중복 자체 집계(data story) 기사 안내.
//
// Vercel 정적 호스팅은 파일을 지우면 그냥 404 를 준다. 삭제 의도를 검색엔진에 분명히
// 알리려면 410 Gone 이 필요하므로, vercel.json 의 rewrites 가 삭제된 /news/<slug>
// 요청을 이 함수로 보낸다. (301 은 같은 주제의 유지 기사로만 — vercel.json redirects)
export default function handler(req, res) {
    res.setHeader("Content-Type", "text/html; charset=utf-8");
    res.setHeader("Cache-Control", "public, max-age=86400, s-maxage=86400");
    res.setHeader("X-Robots-Tag", "noindex");
    return res.status(410).send(`<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>410 — 삭제된 글입니다 | admedical</title>
<style>body{font-family:-apple-system,BlinkMacSystemFont,"Pretendard",sans-serif;max-width:640px;margin:80px auto;padding:0 20px;color:#0f172a;line-height:1.7}a{color:#2563eb}</style>
</head>
<body>
<h1 style="font-size:22px">삭제된 글입니다 (410 Gone)</h1>
<p>요청하신 기사는 2026년 12월 26일 사이트 정리 과정에서 내려갔습니다. 같은 주간 데이터를 여러 각도로 반복 발행하던 자체 집계 기사를 정리한 것입니다.</p>
<p>현재 남아 있는 인사이트는 <a href="https://www.admedical.co.kr/news">의료광고 인사이트</a>에서, 심의 통과 문구 통계는 <a href="https://www.admedical.co.kr/top20">심의통과 TOP 20 키워드</a>에서 확인하실 수 있습니다.</p>
<p style="font-size:13px;color:#64748b">문의: <a href="mailto:contact@admedical.co.kr">contact@admedical.co.kr</a></p>
</body>
</html>`);
}
