// 문의 폼 → 관리자 메일 발송 (Vercel serverless function).
//
// 메일 발송 경로 (2026-12-26 SMTP → Apps Script 릴레이로 이전):
//   브라우저 → /api/contact → Google Apps Script 웹 앱(doPost) → 운영자 메일함(gkfla2@gmail.com)
//   공용 Apps Script 프로젝트 「프리스카 무료신청 자동발송」 > contact_form.gs (site='admedical')
//   - 기존 nodemailer/Gmail SMTP는 535-5.7.8 BadCredentials(SMTP_PASS 만료)로 실패해 걷어냈다.
//   - APPS_SCRIPT_URL 은 서버 코드 상수에만 있고 브라우저(HTML/JS)에는 노출되지 않는다.
//
// 봇 방지 (2026-12-26 Cloudflare Turnstile·Origin 검사 추가):
//   1. Cloudflare Turnstile — 프론트 위젯 토큰을 서버에서 siteverify 로 필수 검증 (실패 시 403).
//   2. Honeypot — `website` 필드가 채워져 있으면 차단 (사람에게는 안 보이는 함정 필드).
//   3. 작성 시간 — 페이지 로드(form_loaded_at) 후 3초 이내 제출은 차단.
//   4. 요청 횟수 — 같은 IP 가 10분에 5번까지 (2026-11-02 추가).
//      메일 발송 한도를 태우는 공격은 횟수 제한으로 막는다.
//   5. Origin/Referer 검사 — admedical.co.kr 에서 보낸 요청만 허용.
//   6. Content-Type 검사 — application/json 만 허용.
//
// 시크릿: 환경변수 TURNSTILE_SECRET_KEY (Vercel 프로젝트 환경변수 — 리포지토리에 커밋 금지)

import { publicLimit } from "../lib/guard.js";
import { MIN_FILL_TIME_MS, originAllowed, verifyTurnstile } from "../lib/botguard.js";

// 공용 Apps Script 웹 앱 (Evidence Room·Medical Pulse와 같은 배포 URL — 서버 상수, 브라우저 비노출)
const APPS_SCRIPT_URL =
    "https://script.google.com/macros/s/AKfycbzN12Ok4Skb9P7zAOCT__B2x8uxgAThNiFW2ekOx4wKcz0qaDD98o64RiT686Zp--zyoA/exec";
const APPS_SCRIPT_SITE = "admedical";
// 문의 폼에는 유형 선택이 없어 고정 유형으로 보낸다 → 메일 제목 "[AD Medical] 웹사이트 문의 — {이름}"
const CONTACT_TOPIC = "웹사이트 문의";
const CONTACT_PAGE = "https://www.admedical.co.kr/contact";

export default async function handler(req, res) {
    if (req.method !== "POST") {
        res.setHeader("Allow", "POST");
        return res.status(405).json({ error: "POST only" });
    }

    // ---------- 봇 방지 (2026-12-26) ----------
    // 0) Content-Type — JSON 요청만 받는다.
    const contentType = String(req.headers["content-type"] || "").toLowerCase();
    if (!contentType.includes("application/json")) {
        return res.status(415).json({ error: "Content-Type application/json 만 허용" });
    }
    // 0-1) Origin/Referer — 우리 사이트에서 보낸 요청만.
    if (!originAllowed(req)) {
        return res.status(403).json({ error: "허용되지 않은 출처의 요청입니다." });
    }

    if (!(await publicLimit(req, res, "contact"))) return;

    const { name, email, phone, message, website, loaded_at, turnstile_token } = req.body || {};

    // 1) Honeypot: 사람은 못 보는 필드. 봇이 모든 필드를 자동 채우면 여기서 걸림.
    if (website && String(website).trim().length > 0) {
        // 봇으로 판정 — 사용자에게는 성공처럼 응답 (봇이 재시도 못 하도록)
        return res.status(200).json({ ok: true });
    }
    // 2) 작성 시간 — form_loaded_at 이 없거나 3초 미만이면 차단
    const loadedAtNum = Number(loaded_at);
    if (!Number.isFinite(loadedAtNum) || loadedAtNum <= 0) {
        return res.status(400).json({ error: "잘못된 요청입니다. 페이지를 새로고침한 뒤 다시 시도해주세요." });
    }
    const elapsed = Date.now() - loadedAtNum;
    if (elapsed < MIN_FILL_TIME_MS || elapsed > 24 * 60 * 60 * 1000) {
        return res.status(403).json({ error: "너무 빠르게 제출되었습니다. 잠시 후 다시 시도해주세요." });
    }
    // 3) Cloudflare Turnstile 토큰 필수 검증
    const turnstile = await verifyTurnstile(req, turnstile_token, "contact");
    if (!turnstile.ok) {
        if (turnstile.reason === "server") {
            return res.status(500).json({ error: "보안 확인 설정이 완료되지 않았습니다." });
        }
        return res.status(403).json({ error: "보안 확인(Turnstile)에 실패했습니다. 다시 시도해주세요." });
    }

    // ---------- 입력 검증 ----------
    if (!name || String(name).trim().length < 1) {
        return res.status(400).json({ error: "이름을 입력해주세요." });
    }
    if (!phone || String(phone).replace(/\D/g, "").length < 8) {
        return res.status(400).json({ error: "연락처를 정확히 입력해주세요." });
    }
    if (!email || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(String(email))) {
        return res.status(400).json({ error: "올바른 이메일 주소를 입력해주세요." });
    }
    if (!message || String(message).trim().length < 5) {
        return res.status(400).json({ error: "문의 내용을 5자 이상 입력해주세요." });
    }
    if (String(message).length > 5000) {
        return res.status(400).json({ error: "문의 내용이 너무 깁니다 (5000자 이하)." });
    }

    // ---------- Apps Script 메일 릴레이 ----------
    try {
        const upstream = await fetch(APPS_SCRIPT_URL, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                site: APPS_SCRIPT_SITE,
                name: String(name).trim().slice(0, 80),
                email: String(email).trim().slice(0, 120),
                phone: String(phone).trim().slice(0, 40),
                topic: CONTACT_TOPIC,
                message: String(message).trim().slice(0, 5000),
                page: CONTACT_PAGE,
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
        console.error("[contact] apps script relay failed:", upstream.status, result);
        return res.status(500).json({ error: "메일 발송 실패" });
    } catch (err) {
        console.error("[contact] apps script relay error:", err);
        return res.status(500).json({ error: "메일 발송 실패" });
    }
}
