// 공용 봇·기계 차단 도구 (2026-12-26 추가)
//
//   · originAllowed(req)  — 요청 Origin/Referer 가 이 사이트인지 확인 (교차 출처 남용 차단)
//   · verifyTurnstile()   — Cloudflare Turnstile 토큰을 서버에서 siteverify 로 필수 검증
//   · MIN_FILL_TIME_MS    — 폼이 열린 뒤 이 시간(ms) 미만 제출은 자동 제출로 간주
//
// 필요한 환경변수: TURNSTILE_SECRET_KEY (Vercel 프로젝트 환경변수 — 리포지토리에 커밋 금지)

import { clientIp } from "./guard.js";

export const MIN_FILL_TIME_MS = 3000;

const TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify";
const ALLOWED_HOSTS = new Set(["admedical.co.kr", "www.admedical.co.kr"]);
// Vercel 프리뷰 배포(admedical-website-*.vercel.app)도 허용
const ALLOWED_SUFFIXES = [".vercel.app"];

export function isAllowedHost(host) {
    const h = String(host || "").toLowerCase();
    if (!h) return false;
    if (ALLOWED_HOSTS.has(h)) return true;
    return ALLOWED_SUFFIXES.some((suffix) => h.endsWith(suffix));
}

/** 요청 Origin(없으면 Referer)이 이 사이트 출처인지 검사한다. */
export function originAllowed(req) {
    let source = req.headers["origin"];
    if (!source || source === "null") source = req.headers["referer"];
    if (!source) return false;
    const raw = Array.isArray(source) ? source[0] : source;
    try {
        const u = new URL(raw);
        if (u.protocol !== "https:" && u.protocol !== "http:") return false;
        return isAllowedHost(u.hostname);
    } catch (e) {
        return false;
    }
}

/**
 * Cloudflare Turnstile 서버 검증. 통과하면 { ok: true }, 아니면 { ok: false, reason }.
 * 시크릿이 없거나 검증 요청이 실패하면 통과시키지 않는다 (fail closed).
 */
export async function verifyTurnstile(req, token, expectedAction) {
    const secret = process.env.TURNSTILE_SECRET_KEY;
    if (!secret) {
        console.error("[botguard] TURNSTILE_SECRET_KEY 환경변수가 없습니다.");
        return { ok: false, reason: "server" };
    }
    if (!token || typeof token !== "string") return { ok: false, reason: "missing" };
    try {
        const body = new URLSearchParams();
        body.append("secret", secret);
        body.append("response", token);
        const ip = clientIp(req);
        if (ip && ip !== "unknown") body.append("remoteip", ip);
        const r = await fetch(TURNSTILE_VERIFY_URL, { method: "POST", body });
        const data = await r.json().catch(() => ({}));
        if (!data || data.success !== true) return { ok: false, reason: "invalid" };
        if (data.hostname && !isAllowedHost(data.hostname)) return { ok: false, reason: "host" };
        if (expectedAction && data.action && data.action !== expectedAction) {
            return { ok: false, reason: "action" };
        }
        return { ok: true };
    } catch (e) {
        console.error("[botguard] turnstile verify error:", e.message);
        return { ok: false, reason: "network" };
    }
}
