/* eslint-env browser */
/* global Chart, SUPABASE_CONFIG, ADMEDICAL_LINK, PAGE_SIZE */

const cfg = window.SUPABASE_CONFIG;
const headers = {
    "apikey": cfg.anonKey,
    "Authorization": `Bearer ${cfg.anonKey}`,
};

// ---------- 통계 대시보드 ----------
// KST(UTC+9) 기준 'YYYY-MM-DD' 반환
function kstDateStr(offsetDays = 0) {
    const now = new Date(Date.now() + 9 * 3600 * 1000 + offsetDays * 86400 * 1000);
    return now.toISOString().slice(0, 10);
}

async function loadStatistics() {
    try {
        const r = await fetch("/assets/data/statistics.json", { cache: "no-store" });
        if (!r.ok) return;
        const data = await r.json();

        // "어제 통과" = 브라우저 기준 실제 어제 (KST). statistics.json 의 yesterday 필드는
        // 파이프라인 실행 시점에 고정 박혀 있어서 며칠 묵으면 날짜가 안 넘어감 — chart_30d 에서
        // 실제 어제 날짜를 lookup 해서 그 값을 보여주면 자동으로 매일 갱신됨.
        const todayKst = kstDateStr(0);
        const yesterdayKst = kstDateStr(-1);
        const chartByDate = new Map((data.chart_30d || []).map(r => [r.date, r.count]));

        // 실제 어제 값이 0이면 "심의 0건"이 아니라 **아직 게시 전**인 경우가 대부분이다.
        // (의협 사이트가 결과를 하루 이상 늦게 올린다) 그래서 0은 집계 전으로 보고,
        // chart 에서 실측이 있는 가장 최근 날짜로 내려간다.
        let ydDate, ydCount;
        const ydChart = chartByDate.get(yesterdayKst);
        if (ydChart > 0) {
            ydDate = yesterdayKst;
            ydCount = ydChart;
        } else {
            const withData = (data.chart_30d || []).filter(r => r.count > 0);
            const latest = withData[withData.length - 1];
            if (latest) {
                ydDate = latest.date;
                ydCount = latest.count;
            } else if (data.yesterday) {
                ydDate = data.yesterday.date;
                ydCount = data.yesterday.count;
            }
        }

        if (ydDate != null) {
            document.getElementById("stat-yesterday").textContent = ydCount.toLocaleString();
            const d = new Date(ydDate + "T00:00:00+09:00");
            const dow = ["일","월","화","수","목","금","토"][d.getDay()];
            const label = `${d.getMonth() + 1}월 ${d.getDate()}일 (${dow})`;
            document.getElementById("stat-yesterday-date").textContent =
                ydDate === yesterdayKst ? label : `${label} 기준`;
        }

        document.getElementById("stat-week").textContent = data.this_week.count.toLocaleString();

        if (data.last_week) {
            document.getElementById("stat-last-week").textContent = data.last_week.count.toLocaleString();
            document.getElementById("stat-last-week-delta").innerHTML = formatDelta(data.last_week.delta, "지지난주");
        }
        if (data.last_month) {
            document.getElementById("stat-last-month").textContent = data.last_month.count.toLocaleString();
            document.getElementById("stat-last-month-delta").innerHTML = formatDelta(data.last_month.delta, "지지난달");
        }

        const ts = new Date(data.generated_at).toLocaleString("ko-KR");
        const lastDate = data.total.last_date || ydDate;
        // 데이터 신선도 표시: 마지막 데이터 날짜가 오늘 또는 어제 이전이면 "N일 전" 배지
        let staleLine = "";
        if (lastDate) {
            const lastTs = new Date(lastDate + "T00:00:00+09:00").getTime();
            const todayTs = new Date(todayKst + "T00:00:00+09:00").getTime();
            const daysBehind = Math.round((todayTs - lastTs) / 86400000);
            if (daysBehind >= 2) {
                staleLine = ` · <span class="text-amber-600 font-semibold">⚠ 데이터 ${daysBehind}일 전까지 (자동 트리거 대기 중)</span>`;
            }
        }
        document.getElementById("last-update").innerHTML = `마지막 업데이트: ${ts} • 총 누적 ${data.total.count.toLocaleString()}건${staleLine}`;

        renderChart(data.chart_30d);
    } catch (e) {
        console.warn("statistics.json 로드 실패:", e);
    }
}

function formatDelta(delta, refLabel) {
    if (delta === 0) {
        return `<span class="text-slate-400">${refLabel} 대비 동일</span>`;
    }
    const sign = delta > 0 ? "▲" : "▼";
    const color = delta > 0 ? "text-rose-500" : "text-blue-500";
    const abs = Math.abs(delta).toLocaleString();
    return `<span class="${color} font-semibold">${sign} ${abs}</span> <span class="text-slate-400">vs ${refLabel}</span>`;
}

function renderChart(rows) {
    const ctx = document.getElementById("chart-30d");
    if (!ctx || !rows) return;

    // 그래프 끝의 0건은 '심의가 0건'이 아니라 '아직 집계 전'이다.
    // 의협이 심의 결과를 하루 이상 늦게 올리기 때문에 최근 며칠은 비어 있는 게 정상인데,
    // 막대 0으로 그리면 통과 건수가 급감한 것처럼 잘못 읽힌다. 뒤쪽 0은 잘라낸다.
    // (중간의 0은 주말·공휴일이라 실제 0건이 맞으므로 그대로 둔다)
    let end = rows.length;
    while (end > 0 && !(rows[end - 1].count > 0)) end--;
    rows = rows.slice(0, end);
    if (!rows.length) return;
    const DOW = ["일","월","화","수","목","금","토"];
    const labels = rows.map(r => {
        const d = new Date(r.date + "T00:00:00+09:00");
        return `${r.date.slice(5)}(${DOW[d.getDay()]})`;  // MM-DD(요일)
    });
    const counts = rows.map(r => r.count);

    // 그래프가 어디까지 집계된 것인지 명시
    const chartNote = document.getElementById("chart-note");
    if (chartNote) {
        const last = rows[rows.length - 1].date;
        const d = new Date(last + "T00:00:00+09:00");
        chartNote.textContent =
            `${d.getMonth() + 1}월 ${d.getDate()}일까지 집계 · ` +
            `이후 분은 심의 결과가 공개되는 대로 반영됩니다`;
    }
    // 툴팁 첫 줄에 그날의 마지막 심의번호를 띄운다.
    // 그 날짜에 어디까지 발급됐는지, 우리 수집이 어디까지 왔는지 함께 보인다.
    const lastNos = rows.map(r => r.last_review_no || "");

    new Chart(ctx, {
        type: "bar",
        data: {
            labels,
            datasets: [{
                label: "통과 건수",
                data: counts,
                backgroundColor: "#3b82f6",
                borderRadius: 4,
            }],
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            plugins: {
                legend: { display: false },
                tooltip: {
                    displayColors: false,
                    padding: 10,
                    callbacks: {
                        // 제목 아래에 심의번호를 먼저 보여주고 건수를 잇는다
                        beforeBody: (items) => {
                            const no = lastNos[items[0].dataIndex];
                            return no ? `마지막 심의번호  ${no}` : "";
                        },
                        label: (item) => `통과 건수  ${item.parsed.y.toLocaleString()}건`,
                    },
                },
            },
            scales: {
                x: { ticks: { font: { size: 10 }, maxRotation: 0 } },
                y: { beginAtZero: true, ticks: { precision: 0 } },
            },
        },
    });
}

// ---------- 검색 ----------
let currentQuery = "";
let currentOffset = 0;

async function search(q, offset = 0) {
    if (!q.trim()) return { rows: [], total: 0 };
    const escaped = q.trim().replace(/[%]/g, "\\%");
    const url = `${cfg.url}/rest/v1/${cfg.table}`
        + `?select=review_no_display,review_date,ocr_text,review_num`
        + `&ocr_text=ilike.*${encodeURIComponent(escaped)}*`
        + `&order=review_date.desc,review_num.desc`
        + `&offset=${offset}&limit=${PAGE_SIZE}`;
    const r = await fetch(url, {
        headers: { ...headers, "Prefer": "count=exact" },
    });
    if (!r.ok) {
        console.error("Supabase search failed:", r.status, await r.text());
        return { rows: [], total: 0 };
    }
    const rows = await r.json();
    const range = r.headers.get("content-range") || "";
    const total = parseInt(range.split("/")[1] || "0", 10);
    return { rows, total };
}

function highlight(text, query) {
    if (!query) return escapeHtml(text);
    const safe = escapeHtml(text);
    const safeQ = escapeHtml(query).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    return safe.replace(new RegExp(safeQ, "gi"), m => `<mark class="bg-yellow-200">${m}</mark>`);
}

function escapeHtml(s) {
    return String(s ?? "")
        .replaceAll("&", "&amp;").replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;").replaceAll('"', "&quot;");
}

function renderRow(row, q) {
    const text = row.ocr_text || "(텍스트 없음)";
    const display = row.review_no_display || `중-${row.review_num}`;
    // -중- 뒤 숫자만 추출 (예: "260424-중-211923" → "211923")
    const numberOnly = String(row.review_num ?? display.split("-중-").pop() ?? "");
    const safeDisplay = escapeHtml(display);
    const safeText = escapeHtml(text);
    const adminBtn = isAdmin() ? `
            <button onclick="editAd('${escapeHtml(numberOnly)}')"
                    title="이 광고 문구를 수정합니다 (관리자 전용)"
                    class="shrink-0 text-xs px-3 py-1.5 bg-emerald-50 text-emerald-700 border border-emerald-200 rounded-lg hover:bg-emerald-100 hover:border-emerald-400 font-semibold transition">
                ✎ 수정
            </button>` : '';
    return `
    <article data-review-num="${escapeHtml(numberOnly)}" data-original-text="${safeText}"
             class="bg-white rounded-2xl p-5 border border-slate-200 hover:border-brand-500 hover:shadow-soft transition">
        <div class="flex items-start justify-between gap-3 mb-3">
            <div class="flex items-center gap-2 flex-wrap">
                <span class="text-xs px-2.5 py-1 bg-brand-50 text-brand-700 rounded-lg font-mono font-medium">${safeDisplay}</span>
                <span class="text-xs text-slate-500 tabular-nums">${escapeHtml(row.review_date || "")}</span>
            </div>
            <div class="flex gap-2 shrink-0">
                ${adminBtn}
                <button onclick="reportError('${safeDisplay}', \`${safeText.replace(/`/g, "\\`")}\`, '${escapeHtml(numberOnly)}')"
                        title="내용 오류 및 병원명 노출 시 제보해 주세요"
                        class="text-xs px-3 py-1.5 bg-rose-50 text-rose-700 border border-rose-200 rounded-lg hover:bg-rose-100 hover:border-rose-400 font-semibold transition">
                    오류 제보
                </button>
            </div>
        </div>
        <div data-ad-body class="text-[15px] leading-relaxed text-slate-800 whitespace-pre-wrap">${highlight(text, q)}</div>
        <div class="mt-4 pt-3 border-t border-slate-100 flex flex-wrap items-center gap-3 text-xs">
            <button onclick="copyText('${escapeHtml(numberOnly)}')"
                    class="px-3 py-1.5 border border-slate-300 rounded-lg hover:bg-slate-50 hover:border-brand-500 text-slate-700 font-medium transition">
                심의번호 복사
            </button>
            <a href="${ADMEDICAL_LINK}" target="_blank" class="text-brand-600 hover:text-brand-700 hover:underline font-medium">
                원본 시안은 의료광고심의위원회에서 확인하세요 →
            </a>
        </div>
    </article>`;
}

// ---------- 관리자 인라인 편집 ----------
const ADMIN_PWD_KEY = "adminPwd";
function getAdminPwd() { return sessionStorage.getItem(ADMIN_PWD_KEY); }
function isAdmin() { return !!getAdminPwd(); }

async function verifyAdminPwd(pwd) {
    try {
        // 존재하지 않을 review_num=0 으로 호출 → 401이면 비번 틀림, 404면 비번 통과
        const r = await fetch("/api/admin-load?review_num=0", {
            headers: { "X-Admin-Password": pwd },
        });
        return r.status !== 401;
    } catch {
        return false;
    }
}

window.adminLogin = async function () {
    const pwd = prompt("관리자 비밀번호");
    if (!pwd) return;
    const ok = await verifyAdminPwd(pwd);
    if (!ok) { alert("비밀번호가 틀렸습니다."); return; }
    sessionStorage.setItem(ADMIN_PWD_KEY, pwd);
    showAdminBanner();
    if (currentQuery) runSearch(currentQuery);  // 결과 카드에 수정 버튼 표시되도록 재렌더
};

window.adminLogout = function () {
    sessionStorage.removeItem(ADMIN_PWD_KEY);
    hideAdminBanner();
    if (currentQuery) runSearch(currentQuery);
};

function showAdminBanner() {
    let bar = document.getElementById("admin-bar");
    if (!bar) {
        bar = document.createElement("div");
        bar.id = "admin-bar";
        bar.className = "fixed top-0 left-0 right-0 z-50 bg-emerald-600 text-white text-xs py-1.5 px-4 text-center";
        bar.innerHTML = `🔓 관리자 모드 — 검색 결과 카드의 <strong>✎ 수정</strong> 버튼으로 직접 편집 가능 · <button onclick="adminLogout()" class="underline font-semibold ml-2">종료</button>`;
        document.body.appendChild(bar);
    }
    bar.style.display = "block";
    document.body.style.paddingTop = "30px";
}
function hideAdminBanner() {
    const bar = document.getElementById("admin-bar");
    if (bar) bar.style.display = "none";
    document.body.style.paddingTop = "";
}

window.editAd = function (reviewNum) {
    const article = document.querySelector(`article[data-review-num="${reviewNum}"]`);
    if (!article) return;
    const body = article.querySelector("[data-ad-body]");
    const original = article.dataset.originalText || body.textContent;
    body.outerHTML = `
        <div data-ad-edit-block>
            <textarea id="edit-${reviewNum}" rows="6"
                class="w-full p-3 border border-emerald-400 rounded-lg text-[15px] leading-relaxed focus:outline-none focus:ring-2 focus:ring-emerald-500 font-sans bg-white"></textarea>
            <div class="mt-2 flex flex-wrap gap-2 items-center">
                <button onclick="saveAd('${reviewNum}')"
                    class="px-3 py-1.5 bg-emerald-600 text-white text-xs font-semibold rounded-lg hover:bg-emerald-700">
                    💾 저장
                </button>
                <button onclick="cancelEdit('${reviewNum}')"
                    class="px-3 py-1.5 border border-slate-300 text-xs rounded-lg hover:bg-slate-50">
                    취소
                </button>
                <span data-edit-status class="text-xs"></span>
            </div>
        </div>`;
    const ta = document.getElementById(`edit-${reviewNum}`);
    ta.value = original;
    ta.focus();
};

window.saveAd = async function (reviewNum) {
    const pwd = getAdminPwd();
    if (!pwd) { alert("관리자 로그인이 필요합니다."); return; }
    const article = document.querySelector(`article[data-review-num="${reviewNum}"]`);
    const ta = document.getElementById(`edit-${reviewNum}`);
    const status = article.querySelector("[data-edit-status]");
    const newText = ta.value;
    status.textContent = "저장 중...";
    status.className = "text-xs text-slate-500";
    try {
        const r = await fetch("/api/admin-save", {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-Admin-Password": pwd },
            body: JSON.stringify({ review_num: parseInt(reviewNum, 10), ocr_text: newText }),
        });
        if (r.status === 401) {
            sessionStorage.removeItem(ADMIN_PWD_KEY);
            status.textContent = "비밀번호 만료. 다시 로그인하세요.";
            status.className = "text-xs text-rose-600 font-semibold";
            return;
        }
        if (!r.ok) {
            const data = await r.json().catch(() => ({}));
            status.textContent = "저장 실패: " + (data.error || r.status);
            status.className = "text-xs text-rose-600 font-semibold";
            return;
        }
        const editBlock = article.querySelector("[data-ad-edit-block]");
        editBlock.outerHTML = `<div data-ad-body class="text-[15px] leading-relaxed text-slate-800 whitespace-pre-wrap">${highlight(newText, currentQuery)}</div>`;
        article.dataset.originalText = escapeHtml(newText);
        flashSaved(article);
    } catch (e) {
        status.textContent = "오류: " + e.message;
        status.className = "text-xs text-rose-600 font-semibold";
    }
};

window.cancelEdit = function (reviewNum) {
    const article = document.querySelector(`article[data-review-num="${reviewNum}"]`);
    const editBlock = article.querySelector("[data-ad-edit-block]");
    // data-original-text 는 이미 escapeHtml 처리된 형태라 디코드 필요
    const tmp = document.createElement("textarea");
    tmp.innerHTML = article.dataset.originalText || "";
    const original = tmp.value;
    editBlock.outerHTML = `<div data-ad-body class="text-[15px] leading-relaxed text-slate-800 whitespace-pre-wrap">${highlight(original, currentQuery)}</div>`;
};

function flashSaved(article) {
    article.style.transition = "background-color 0.6s ease";
    article.style.backgroundColor = "#dcfce7";
    setTimeout(() => { article.style.backgroundColor = ""; }, 1200);
}

window.reportError = function (display, text, reviewNum) {
    openReportModal({ display, text, reviewNum });
};

function openReportModal({ display, text, reviewNum }) {
    const modal = document.getElementById("report-modal");
    document.getElementById("report-display").textContent = display;
    document.getElementById("report-text-preview").textContent = text || "(없음)";
    document.getElementById("report-reason").value = "";
    document.getElementById("report-status").textContent = "";
    document.getElementById("report-status").className = "text-sm";
    modal.dataset.reviewNum = reviewNum;
    modal.dataset.display = display;
    modal.dataset.text = text;
    // 봇 방지: 모달이 열린 시각 (서버에서 3초 미만 제출은 차단)
    modal.dataset.loadedAt = String(Date.now());
    modal.classList.remove("hidden");
    // 모달이 화면에 그려진 뒤(레이아웃 완료 후) Turnstile 을 렌더/리셋한다.
    // 숨김(display:none) 상태나 같은 틱에서 render 하면 위젯이 "확인 중"에 멈춘다.
    requestAnimationFrame(() => requestAnimationFrame(() => ensureReportTurnstile()));
    setTimeout(() => document.getElementById("report-reason").focus(), 50);
}

// 오류 제보 모달의 Turnstile 은 모달을 열 때 명시적으로 렌더한다.
// (숨겨진 컨테이너에서 자동 렌더된 위젯은 reset() 후 다시 풀리지 않는다)
let reportTurnstileWidgetId = null;
let reportTurnstileRetry = null;

function ensureReportTurnstile() {
    const el = document.getElementById("report-turnstile");
    if (!el) return;
    if (!window.turnstile || typeof window.turnstile.render !== "function") {
        if (!reportTurnstileRetry) {
            reportTurnstileRetry = setTimeout(() => { reportTurnstileRetry = null; ensureReportTurnstile(); }, 300);
        }
        return;
    }
    if (reportTurnstileWidgetId === null) {
        try {
            reportTurnstileWidgetId = window.turnstile.render(el, {
                sitekey: el.dataset.sitekey,
                action: "report",
                theme: el.dataset.theme || "light",
                language: el.dataset.language || "ko",
            });
        } catch (e) {}
    } else {
        try { window.turnstile.reset(reportTurnstileWidgetId); } catch (e) {}
    }
}

function resetReportTurnstile() {
    if (window.turnstile && typeof window.turnstile.reset === "function") {
        try {
            if (reportTurnstileWidgetId !== null) window.turnstile.reset(reportTurnstileWidgetId);
        } catch (e) {}
    }
}

function closeReportModal() {
    document.getElementById("report-modal").classList.add("hidden");
}

document.addEventListener("click", e => {
    if (e.target.id === "report-modal-close" || e.target.id === "report-modal-cancel"
        || e.target.dataset?.modalBackdrop === "true") {
        closeReportModal();
    }
});

document.getElementById("report-submit").addEventListener("click", async () => {
    const modal = document.getElementById("report-modal");
    const reason = document.getElementById("report-reason").value.trim();
    const statusEl = document.getElementById("report-status");

    if (reason.length < 2) {
        statusEl.textContent = "오류 사유를 2자 이상 입력해주세요.";
        statusEl.className = "text-sm text-red-700";
        return;
    }

    statusEl.textContent = "전송 중...";
    statusEl.className = "text-sm text-gray-600";

    try {
        const websiteEl = document.getElementById("report-website");
        const turnstileEl = document.querySelector('#report-modal [name="cf-turnstile-response"]');
        const r = await fetch("/api/report", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                review_no_display: modal.dataset.display,
                review_num: parseInt(modal.dataset.reviewNum, 10),
                ocr_text: modal.dataset.text,
                reason,
                /* 봇 방지 필드 */
                website: websiteEl ? websiteEl.value : "",
                loaded_at: modal.dataset.loadedAt || "",
                turnstile_token: turnstileEl ? turnstileEl.value : "",
            }),
        });
        if (r.ok) {
            statusEl.textContent = "✓ 제보 완료. 빠르게 검토하겠습니다.";
            statusEl.className = "text-sm text-green-700 font-semibold";
            setTimeout(closeReportModal, 1800);
        } else {
            const data = await r.json().catch(() => ({}));
            statusEl.textContent = "전송 실패: " + (data.error || r.status);
            statusEl.className = "text-sm text-red-700";
        }
    } catch (e) {
        statusEl.textContent = "네트워크 오류: " + e.message;
        statusEl.className = "text-sm text-red-700";
    } finally {
        // Turnstile 토큰은 1회용 — 다음 제출을 위해 초기화하고 열린 시각을 갱신한다.
        modal.dataset.loadedAt = String(Date.now());
        resetReportTurnstile();
    }
});

window.copyText = async function (text) {
    try {
        await navigator.clipboard.writeText(text);
        // 토스트로 무음 복사 피드백
        const old = document.activeElement;
        const toast = document.createElement("div");
        toast.textContent = `복사됨: ${text}`;
        toast.className = "fixed bottom-6 left-1/2 -translate-x-1/2 bg-gray-900 text-white text-sm px-4 py-2 rounded-lg shadow-lg z-50";
        document.body.appendChild(toast);
        setTimeout(() => toast.remove(), 1600);
    } catch {
        prompt("복사하세요:", text);
    }
};

async function runSearch(q) {
    const resultsEl = document.getElementById("results");
    const sectionEl = document.getElementById("results-section");
    const countEl = document.getElementById("result-count");
    const shownEl = document.getElementById("result-shown");
    const noteEl = document.getElementById("results-note");

    currentQuery = q;
    currentOffset = 0;
    resultsEl.innerHTML = `<p class="text-center text-gray-500 py-6">검색 중...</p>`;
    sectionEl.classList.remove("hidden");

    const { rows, total } = await search(q, 0);
    resultsEl.innerHTML = "";

    // GA4 검색 이벤트 트래킹 (사장님이 어떤 키워드가 인기인지 분석 가능)
    if (window.gtag) {
        window.gtag("event", "search", {
            search_term: q,
            results_count: total,
        });
    }

    if (rows.length === 0) {
        resultsEl.innerHTML = `<p class="text-center text-gray-500 py-6">검색 결과가 없습니다. 다른 키워드로 시도해보세요.</p>`;
        countEl.textContent = "0";
        shownEl.textContent = "0";
        noteEl.classList.add("hidden");
        return;
    }

    countEl.textContent = total.toLocaleString();
    shownEl.textContent = rows.length.toLocaleString();
    resultsEl.insertAdjacentHTML("beforeend", rows.map(r => renderRow(r, q)).join(""));

    // 5건 다 채워졌고 전체가 5건보다 많으면 안내 표시
    noteEl.classList.toggle("hidden", !(rows.length >= 5 && total > 5));
}

document.getElementById("search-form").addEventListener("submit", e => {
    e.preventDefault();
    const q = document.getElementById("q").value.trim();
    if (q) runSearch(q);
});

document.getElementById("clear-search").addEventListener("click", () => {
    document.getElementById("q").value = "";
    document.getElementById("results-section").classList.add("hidden");
    currentQuery = "";
    currentOffset = 0;
});

// ---------- 시작 ----------
loadStatistics();
if (isAdmin()) showAdminBanner();  // 같은 탭에서 새로고침해도 관리자 모드 유지
