// 오류 제보 → 관리자 메일로 발송 (Vercel serverless function).
//
// 메일 발송 경로 (2026-12-26 SMTP → Apps Script 릴레이로 이전):
//   브라우저 → /api/report → Google Apps Script 웹 앱(doPost, site='admedical_report') → 운영자 메일함(gkfla2@gmail.com)
//   - 기존 nodemailer/Gmail SMTP는 535-5.7.8 BadCredentials(SMTP_PASS 만료)로 실패해 걷어냈다.
//   - APPS_SCRIPT_URL 은 서버 코드 상수에만 있고 브라우저(HTML/JS)에는 노출되지 않는다.
//   - PUBLIC_SITE_URL (선택) 메일 본문의 수정 링크용 도메인. 없으면 아래 기본값.
//
// 보안 (2026-11-02):
//   · 인증이 없는 엔드포인트다. 같은 IP 가 10분에 5번까지만 보낼 수 있다.
//     안 막아두면 누구나 이 주소를 반복 호출해 관리자 Gmail 로 메일을 쏟아부을 수
//     있고, 하루 발송 한도(약 500건)를 태우거나 계정이 제한된다.
//   · 수정 링크의 도메인을 **요청 헤더에서 뽑지 않는다**. 예전에는 Host 헤더를
//     그대로 썼는데, 그러면 공격자가 Host 를 바꿔 보내 관리자가 받는 메일에
//     공격자 사이트 링크를 박을 수 있다(피싱). 상수나 환경변수만 쓴다.
//
// 봇 방지 (2026-12-26 Cloudflare Turnstile 추가):
//   · Cloudflare Turnstile — 프론트 위젯 토큰을 서버에서 siteverify 로 필수 검증 (실패 시 403)
//   · Honeypot — `website` 필드가 채워져 있으면 성공처럼 응답하고 메일을 보내지 않는다.
//   · 작성 시간 — 모달이 열린 시각(loaded_at) 후 3초 미만 제출은 403.
//   · Origin/Referer 검사 + application/json Content-Type 만 허용.
//   · 기존 IP 횟수 제한(10분에 5번) 유지.

import { publicLimit, clamp } from "../lib/guard.js";
import { MIN_FILL_TIME_MS, originAllowed, verifyTurnstile } from "../lib/botguard.js";

// 공용 Apps Script 웹 앱 (Evidence Room·Medical Pulse·admedical 문의와 같은 배포 URL — 서버 상수, 브라우저 비노출)
const APPS_SCRIPT_URL =
    "https://script.google.com/macros/s/AKfycbzN12Ok4Skb9P7zAOCT__B2x8uxgAThNiFW2ekOx4wKcz0qaDD98o64RiT686Zp--zyoA/exec";
const APPS_SCRIPT_SITE = "admedical_report";

// 메일 본문 링크에 쓸 도메인. 요청 헤더는 신뢰하지 않는다.
const SITE_ORIGIN = process.env.PUBLIC_SITE_URL || "https://www.admedical.co.kr";

// 메일 한 통에 들어갈 수 있는 최대 길이
const MAX_REASON = 2000;
const MAX_OCR = 20000;
const MAX_DISPLAY = 100;

export default async function handler(req, res) {
    if (req.method !== "POST") {
        res.setHeader("Allow", "POST");
        return res.status(405).json({ error: "POST only" });
    }

    // ---------- 봇 방지 (2026-12-26) ----------
    const contentType = String(req.headers["content-type"] || "").toLowerCase();
    if (!contentType.includes("application/json")) {
        return res.status(415).json({ error: "Content-Type application/json 만 허용" });
    }
    if (!originAllowed(req)) {
        return res.status(403).json({ error: "허용되지 않은 출처의 요청입니다." });
    }

    if (!(await publicLimit(req, res, "report"))) return;

    const body = req.body || {};
    // Honeypot: 봇이 자동으로 채우는 필드. 채워져 있으면 성공처럼 응답하고 끝낸다.
    if (body.website && String(body.website).trim().length > 0) {
        return res.status(200).json({ ok: true });
    }
    // 작성 시간 — 모달이 열린 시각(loaded_at) 후 3초 미만 제출은 차단
    const loadedAtNum = Number(body.loaded_at);
    if (!Number.isFinite(loadedAtNum) || loadedAtNum <= 0) {
        return res.status(400).json({ error: "잘못된 요청입니다. 다시 시도해주세요." });
    }
    const elapsed = Date.now() - loadedAtNum;
    if (elapsed < MIN_FILL_TIME_MS || elapsed > 24 * 60 * 60 * 1000) {
        return res.status(403).json({ error: "너무 빠르게 제출되었습니다. 잠시 후 다시 시도해주세요." });
    }
    // Cloudflare Turnstile 토큰 필수 검증
    const turnstile = await verifyTurnstile(req, body.turnstile_token, "report");
    if (!turnstile.ok) {
        if (turnstile.reason === "server") {
            return res.status(500).json({ error: "보안 확인 설정이 완료되지 않았습니다." });
        }
        return res.status(403).json({ error: "보안 확인(Turnstile)에 실패했습니다. 다시 시도해주세요." });
    }

    const reviewNum = Number(body.review_num);
    const display = clamp(body.review_no_display, MAX_DISPLAY).trim();
    const reason = clamp(body.reason, MAX_REASON).trim();
    const ocrText = clamp(body.ocr_text, MAX_OCR);

    if (!display || !Number.isInteger(reviewNum)) {
        return res.status(400).json({ error: "review_no_display, review_num 필수" });
    }
    if (reason.length < 2) {
        return res.status(400).json({ error: "reason 필수 (2자 이상)" });
    }

    // 수정 링크 (관리자 페이지). 도메인은 상수/환경변수에서만 온다.
    const editLink = `${SITE_ORIGIN}/admin/edit?review_num=${encodeURIComponent(reviewNum)}`;
    const when = new Date().toLocaleString("ko-KR", { timeZone: "Asia/Seoul" });

    // Apps Script 릴레이 본문 — 메일 제목은 "[오류제보] {심의번호 표시}"
    const message = [
        `심의번호: ${display}`,
        `접수 시각: ${when}`,
        "",
        "[제보 사유]",
        reason,
        "",
        "[현재 광고 문구 (Supabase에 저장된 마스킹 결과)]",
        ocrText || "(없음)",
        "",
        "[광고 문구 수정 페이지]",
        editLink,
    ].join("\n");

    try {
        const upstream = await fetch(APPS_SCRIPT_URL, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                site: APPS_SCRIPT_SITE,
                name: "",
                email: "",
                topic: display,
                message,
                page: SITE_ORIGIN,
            }),
            redirect: "follow",
        });
        let result = null;
        try {
            result = await upstream.json();
        } catch (e) {
            result = null;
        }
        if (upstream.ok && result && result.success === true) {
            return res.status(200).json({ ok: true });
        }
        console.error("[report] apps script relay failed:", upstream.status, result);
        return res.status(500).json({ error: "메일 발송 실패" });
    } catch (err) {
        console.error("[report] apps script relay error:", err);
        return res.status(500).json({ error: "메일 발송 실패" });
    }
}
