#!/bin/bash
# 전체 파이프라인 — 로컬 노트북에서 매일 새벽 5시 KST launchd 자동 실행.
# 관리자 대시보드 "지금 실행" 버튼도 같은 스크립트 트리거.
#
# 왜 로컬? admedical.org 가 해외 IP(GitHub Actions Azure) 를 종종 timeout 처리 —
# 한국 IP 인 사장님 노트북에서만 안정적으로 통과.
#
# 실행 순서:
#   1. collector.py             — 신규 시안 다운로드
#   2. batch_vision_ocr.py      — 새 이미지 OCR → index.sqlite (OpenAI Vision)
#   3. compute_statistics.py    — 일일 통계 갱신
#   4. sync_to_supabase.py      — 신규 분 Supabase 업로드 (마스킹 포함)
#   5. compute_this_week_top20  — 이번주 TOP 20 (매일 갱신, 누적)
#   6. compute_this_month_top20 — 이번달 TOP 20 (매일 갱신, 누적)
#   7. (월요일만) compute_weekly_top20  — 지난주 TOP 20 (확정)
#   8. (매월 1일만) compute_monthly_top20 — 지난달 TOP 20 (확정)
#   9. SQLite 백업 (7일치 보관)
#  10. git push  — 데이터 JSON만 자동 커밋·푸시 → Vercel 자동 배포
#
# 로그: logs/daily_YYYYMMDD.log

set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

LOG_DIR="$ROOT/logs"
mkdir -p "$LOG_DIR"
TS="$(date +%Y%m%d_%H%M%S)"
LOG_FILE="$LOG_DIR/daily_${TS}.log"

# 모든 출력을 로그 파일로 함께 보냄
exec > >(tee -a "$LOG_FILE") 2>&1

echo "================================================================"
echo "[$(date '+%Y-%m-%d %H:%M:%S')] 일일 파이프라인 시작"
echo "================================================================"

# 네트워크를 타는 git 은 반드시 이걸로 부른다 (git_net push / pull / fetch).
#
# 2026-11-14 에 `git push origin main` 이 **55분을 매달렸다**. 에러도 안 내고
# 그냥 멈춘다 — 소켓이 반쯤 끊긴 상태라 git 이 영원히 기다린다.
# push 구간은 run_step 밖이라 하드 타임아웃도 없어서 파이프라인이 8시간째
# 안 끝났고, launchd 는 앞 실행이 살아 있으면 다음 실행을 띄우지 않으므로
# 그대로 두면 **다음날 05시 실행이 통째로 사라진다**.
#
# lowSpeedLimit/Time = 60초 동안 1KB/s 도 안 나오면 git 이 스스로 포기한다.
# 이게 "네트워크가 붙어 있는데 전송만 멈추는" 오늘의 실패 모드를 잡는다
# (wait_for_network 는 통과한다 — google 은 응답했으니까).
git_net() {
    git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=60 "$@"
}

# 최신 코드를 먼저 당겨온다.
#
# 맥북의 체크아웃은 /admin 버튼으로만 돌아서 아무도 git pull 을 하지 않는다.
# 2026-09-22 에 파이프라인에 새 단계를 넣고 머지했는데, 맥북은 옛날 스크립트를
# 그대로 돌고 있어서 몇 번을 눌러도 화면이 안 바뀌었다. 원인 찾는 데 한참 걸렸다.
# --autostash 라 로컬에 손댄 게 있어도 멈추지 않고, 실패해도 파이프라인은 계속 간다.
echo "--- [git pull] $(date '+%H:%M:%S') ---"
git_net pull --rebase --autostash origin main || echo "[git] pull 실패 — 현재 체크아웃으로 계속 진행"

source "$ROOT/venv/bin/activate"

# 네트워크가 붙을 때까지 기다린다 (최대 3분).
#
# 맥북이 자다 깬 직후에 파이프라인이 시작되면 와이파이가 아직 안 올라와 있다.
# 그 상태로 Supabase 를 부르면 DNS 부터 실패한다
# (ConnectError: nodename nor servname provided). 2026-08-22 에 그래서 통계가
# 통째로 날아갔고, 다음날 자동 점검이 "통계가 3일째 그대로" 로 잡아냈다.
# git 이 살아 있는지 먼저 본다.
#
# macOS 의 git 은 Xcode Command Line Tools 껍데기다. Xcode 가 업데이트되면
# 라이선스에 다시 동의할 때까지 **모든 git 명령이 실패**한다.
# 2026-10-15~21 에 이것 때문에 커밋·푸시가 일주일 내내 조용히 실패했고,
# 로그에는 "[git] commit 실패" 한 줄만 찍혀 아무도 몰랐다.
if ! git --version >/dev/null 2>&1; then
    echo ""
    echo "================================================================"
    echo "❌ git 을 실행할 수 없습니다. 통계가 사이트에 반영되지 않습니다."
    echo ""
    git --version 2>&1 | head -2
    echo ""
    echo "   터미널에서 아래 명령을 실행하고 비밀번호를 입력하세요:"
    echo "       sudo xcodebuild -license accept"
    echo "================================================================"
    GIT_BROKEN=1
else
    GIT_BROKEN=0
fi

# 네트워크가 붙을 때까지 기다린다. 이미 붙어 있으면 즉시 돌아온다.
#   wait_for_network [최대_대기_초] [로그_라벨]
#
# 시작할 때 한 번만 보는 것으로는 부족하다. 2026-11-03·04 런은 05:01 에 네트워크가
# 붙어 있었는데 07:30 쯤 끊겼고, 그 뒤로 전부 무너졌다:
#   · collector 가 요청 하나에 10분씩 걸려 2시간 제한에 걸려 죽음 (신규 0건)
#   · TOP20 의 AI 정제 실패 → 빈도수 fallback
#   · 진료과 집계·페이지·이미지 정리 전부 ConnectError
#   · git push 가 'Could not resolve host: github.com' 으로 3번 즉시 실패
# 결과: 사이트 통계가 사흘 멈췄다. 그래서 단계마다 확인한다.
#
# 경과시간은 벽시계로 잰다 — sleep 횟수로 세면 절전 시간이 빠진다(위 run_step 과 같은 이유).
wait_for_network() {
    local max="${1:-180}" label="${2:-네트워크}" started elapsed=0
    started=$(date +%s)
    while true; do
        if curl -sS -o /dev/null -m 5 https://www.google.com/generate_204 2>/dev/null \
           || ping -c1 -t2 supabase.co >/dev/null 2>&1; then
            [ "$elapsed" -gt 0 ] && echo "[$label] 네트워크 연결됨 (${elapsed}초 기다림)"
            return 0
        fi
        elapsed=$(( $(date +%s) - started ))
        if [ "$elapsed" -ge "$max" ]; then
            echo "[$label] ⚠ 네트워크가 ${elapsed}초째 안 붙음 — 그대로 진행합니다"
            return 1
        fi
        sleep 10
    done
}

echo ""
echo "--- [네트워크 대기] $(date '+%H:%M:%S') ---"
wait_for_network 180 "네트워크"

# 어제 push 가 실패해 밀려 있으면 지금 올린다.
#
# 다음 런의 push 단계까지 기다리면 그때 또 네트워크가 죽을 수 있다. 실제로
# 11-03 분 통계가 11-04 런에서도 못 올라가 사흘치가 한꺼번에 밀렸다.
# 지금은 네트워크가 막 확인된 직후라 성공 확률이 가장 높은 시점이다.
if [ "$GIT_BROKEN" = "0" ]; then
    git_net fetch -q origin 2>/dev/null
    AHEAD=$(git rev-list --count origin/main..HEAD 2>/dev/null || echo 0)
    if [ "${AHEAD:-0}" -gt 0 ]; then
        echo "[git] 밀려 있는 커밋 ${AHEAD}개 — 먼저 올립니다"
        git_net pull --rebase --autostash origin main >/dev/null 2>&1
        if git_net push origin main; then
            echo "[git] 밀린 커밋 push 성공"
        else
            echo "[git] 밀린 커밋 push 실패 — 아래 통계 단계에서 다시 시도합니다"
        fi
    fi
fi

# 단계별 제한 시간(초). 넘으면 죽이고 다음 단계로 간다.
#
# 2026-10-09 에 OCR 호출 하나가 응답 없이 매달려 파이프라인이 5일 넘게 안 끝났다.
# launchd 는 같은 작업이 돌고 있으면 다음 실행을 띄우지 않으므로, 그동안 수집·통계가
# 통째로 멈췄고 사이트 숫자가 6일째 그대로였다. 한 단계가 전체를 볼모로 잡으면 안 된다.
STEP_TIMEOUT_DEFAULT=${STEP_TIMEOUT_DEFAULT:-3600}     # 기본 1시간

run_step() {
    local name="$1"
    shift
    local limit="${STEP_TIMEOUT:-$STEP_TIMEOUT_DEFAULT}"
    # bash 는 `VAR=값 함수명` 의 할당을 함수 호출 뒤에도 남긴다(외부 명령과 다름).
    # 비워주지 않으면 앞 단계에 준 값이 그 뒤 모든 단계에 계속 적용된다.
    # 실제로 OCR 에 준 7200 이 새어나가 진료과 페이지가 2시간을 기다렸다.
    unset STEP_TIMEOUT

    echo ""
    echo "--- [$name] $(date '+%H:%M:%S') ---"

    # 단계를 시작하기 전에 네트워크를 확인한다 (붙어 있으면 즉시 통과).
    wait_for_network 300 "$name"

    # macOS 에는 GNU timeout 이 없다. 직접 감시한다.
    #
    # 경과시간은 반드시 벽시계(date +%s)로 재야 한다. 예전에는 `sleep 5` 를
    # 돌면서 waited 에 5 를 더했는데, 맥북이 절전(DarkWake)에 들어가면 그 사이
    # 흐른 시간이 통째로 빠진다. 2026-10-31 런은 collector 가 벽시계로 28시간
    # (제한 2시간), sync 가 10시간(제한 1시간) 돌았는데 감시가 한 번도 발동하지
    # 않았다. 그래서 파이프라인이 이틀에 걸쳐 끝나고, launchd 는 앞 실행이
    # 아직 돌고 있으면 새 실행을 띄우지 않으므로 11/01 자동 실행이 통째로 빠졌다.
    local started elapsed
    started=$(date +%s)
    "$@" &
    local pid=$!
    while kill -0 "$pid" 2>/dev/null; do
        elapsed=$(( $(date +%s) - started ))
        if [ "$elapsed" -ge "$limit" ]; then
            echo "[$name] ⏱ ${limit}초 초과 (실제 ${elapsed}초) — 강제 종료하고 다음 단계로 넘어갑니다"
            pkill -9 -P "$pid" 2>/dev/null
            kill -9 "$pid" 2>/dev/null
            wait "$pid" 2>/dev/null
            return 1
        fi
        sleep 5
    done

    if wait "$pid"; then
        echo "[$name] OK"
    else
        echo "[$name] 실패 (계속 진행)"
    fi
}

# 1. 수집 — admedical.org에서 신규 시안 다운로드 → ~/Desktop/admedical_ads/
# max-attempts 를 크게 잡아 놓아 백로그(며칠 밀린 것) 도 한 번에 따라잡음.
# miss_limit=15 안전장치는 그대로 → admedical 이 실제 발행한 만큼만 받음.
STEP_TIMEOUT=7200 run_step "1/4 collector"  python "$ROOT/scripts/collector.py" --max-attempts 2000

# 2. Vision OCR — ~/Desktop/admedical_ads/ 의 신규 이미지 OCR → index.sqlite
#    (OpenAI gpt-4o-mini Vision HIGH detail. EasyOCR보다 한국어 정확)
# --src 를 주지 않는다. collector.py 와 batch_vision_ocr.py 가 같은 기본값
# (기존데이터/수집)을 쓰도록 통일했다. 예전엔 양쪽 다 ~/Desktop/admedical_ads 를
# 봤는데, 바탕화면에 데이터가 쌓이는 구조라 위치만 옮겼다.
STEP_TIMEOUT=7200 run_step "2/4 vision ocr" python "$ROOT/scripts/batch_vision_ocr.py" --workers 5

# 3. 일일 통계
# 3·4 순서 주의: compute_statistics 는 Supabase 를 조회하므로, sync 가 먼저 끝나야
# 신규분이 통계에 반영됨. 예전엔 stats 가 로컬 sqlite 를 봐서 순서 무관했지만,
# 클라우드 이전 이후로 stats 도 Supabase 를 소스로 씀.
run_step "3/4 sync"       python "$ROOT/scripts/sync_to_supabase.py"
run_step "4/4 statistics" python "$ROOT/scripts/compute_statistics.py"

# 5. 이번주 TOP 20 — 매일 갱신 (월요일~오늘 누적)
run_step "이번주 TOP20" python "$ROOT/scripts/compute_this_week_top20.py"

# 6. 이번달 TOP 20 — 매일 갱신 (1일~오늘 누적)
run_step "이번달 TOP20" python "$ROOT/scripts/compute_this_month_top20.py"

# 7. 지난주 TOP 20 (월요일만 — 새 주 시작 시 직전 주 확정)
DOW=$(date +%u)  # 1=월요일, 7=일요일
if [ "$DOW" = "1" ]; then
    run_step "지난주 TOP20" python "$ROOT/scripts/compute_weekly_top20.py"
fi

# 8. 지난달 TOP 20 (매월 1일만 — 새 달 시작 시 직전 달 확정)
DOM=$(date +%d)
if [ "$DOM" = "01" ]; then
    run_step "지난달 TOP20" python "$ROOT/scripts/compute_monthly_top20.py"
fi

# 8-1. 통계·TOP20 을 정적 HTML 로 박아 넣는다.
#      JSON 을 갱신한 다음에 반드시 돌아야 한다. 크롤러는 JS 를 안 돌리므로
#      이걸 빼먹으면 /top20 이 "로딩 중...", 메인 통계가 "- 건" 으로만 보인다.
run_step "정적 렌더" python "$ROOT/scripts/prerender_static.py"

# 8-2. 진료과별 통과 표현 페이지 (/expressions/*)
#      여기 없으면 수동으로 돌려야 하는데, 결국 아무도 안 돌려서
#      2026-09-22 까지 8월 집계가 그대로 걸려 있었다. 표현 추출 로직을
#      고쳐도 이 두 줄을 안 돌리면 화면은 옛날 표 그대로다.
run_step "진료과 집계" python "$ROOT/scripts/compute_dept_expressions.py"
run_step "진료과 페이지" python "$ROOT/scripts/render_dept_pages.py"

# 9. OCR·동기화가 끝난 시안 이미지 삭제 (디스크 회수)
#    텍스트는 sqlite + Supabase 양쪽에 남으므로 원본 이미지는 더 쓰지 않는다.
#    최근 7일치와 OCR 실패분은 재시도 여지를 위해 남긴다.
run_step "이미지 정리" python "$ROOT/scripts/prune_images.py" --apply

# 7. SQLite 백업 (매일 1부, 7일치 보관)
echo ""
echo "--- [백업] $(date '+%H:%M:%S') ---"
TODAY=$(date +%Y%m%d)
cp "$ROOT/index.sqlite" "$ROOT/_backups/index.sqlite.${TODAY}.bak" 2>/dev/null || echo "백업 실패"
# 7일 지난 백업 정리
find "$ROOT/_backups" -name "index.sqlite.*.bak" -type f -mtime +7 -delete 2>/dev/null

# 8. 데이터 JSON git push — 사이트 자동 갱신
echo ""
echo "--- [git push] $(date '+%H:%M:%S') ---"
cd "$ROOT"

# 데이터 JSON만 골라서 stage (다른 변경분은 건드리지 않음)
DATA_FILES=(
    "website/assets/data/statistics.json"
    "website/assets/data/this_week_top20.json"
    "website/assets/data/this_month_top20.json"
    "website/assets/data/weekly_top20.json"
    "website/assets/data/monthly_top20.json"
    # prerender_static.py 가 같은 수치를 HTML 에도 박아 넣는다. 함께 올려야
    # 크롤러가 보는 페이지와 JSON 이 어긋나지 않는다.
    "website/top20.html"
    "website/index.html"
    # 진료과별 표현 집계와 그 페이지
    "website/assets/data/dept"
    "website/expressions"
)
git add "${DATA_FILES[@]}" 2>/dev/null

# 실제 stage 된 변경이 있을 때만 커밋
if git diff --cached --quiet; then
    echo "[git] 변경 사항 없음 — 커밋 생략"
else
    DATE_LABEL=$(date '+%Y-%m-%d %a')
    if git commit -m "일일 통계 자동 갱신 (${DATE_LABEL})"; then
        # 반드시 pull 먼저.
        #
        # 뉴스 발행이 GitHub Actions 에서 매일 05:30 KST 에 돌면서 main 에
        # 커밋을 얹는다. 맥북 파이프라인은 07:00 쯤 끝나므로 항상 원격이 앞서
        # 있고, 그냥 push 하면 매번 rejected 된다. 실제로 8/11~8/19 아흐레 동안
        # 통계가 한 번도 사이트에 반영되지 않았다 (주간 발행일 때는 월요일만
        # 겹쳐서 눈에 안 띄었다).
        # 재시도 간격을 실제로 벌린다.
        #
        # 예전에는 5초 간격 3번이었다. DNS 가 죽은 상황에서 15초 안에 돌아올
        # 일은 없으니 사실상 재시도가 아니었다 (11-03·04 모두 3번 다 즉시 실패).
        # 30초 → 8분까지 늘려가며 총 15분 기다리고, 매번 네트워크부터 확인한다.
        PUSHED=0
        PUSH_BACKOFF=(30 60 120 240 480)
        # 이 구간은 run_step 밖이라 하드 타임아웃이 없다. 벽시계로 직접 끊는다.
        PUSH_DEADLINE=$(( $(date +%s) + 1800 ))
        for attempt in 1 2 3 4 5 6; do
            if [ "$(date +%s)" -ge "$PUSH_DEADLINE" ]; then
                echo "[git] push 구간이 30분을 넘었습니다 — 포기하고 파이프라인을 끝냅니다"
                break
            fi
            wait_for_network 120 "git push"
            git_net pull --rebase --autostash origin main >/dev/null 2>&1
            if git_net push origin main; then
                echo "[git] push 성공 — Vercel 자동 배포 트리거됨"
                PUSHED=1
                break
            fi
            WAIT_SEC="${PUSH_BACKOFF[$((attempt - 1))]:-}"
            [ -z "$WAIT_SEC" ] && break
            echo "[git] push 실패 — ${WAIT_SEC}초 후 재시도 (${attempt}/6)"
            sleep "$WAIT_SEC"
        done
        if [ "$PUSHED" = "0" ]; then
            echo "[git] ❌ push 실패 — 통계가 사이트에 반영되지 않았습니다."
            echo "[git]    수동 조치: git pull --rebase origin main && git push origin main"
        fi
    else
        if [ "$GIT_BROKEN" = "1" ]; then
            echo "[git] ❌ git 이 죽어 있어 커밋할 수 없습니다 — sudo xcodebuild -license accept"
        else
            echo "[git] commit 실패"
        fi
    fi
fi

# ── 기사 발행을 맥북이 직접 깨운다 (2026-12-04) ──────────────────────────────
# GitHub 예약 실행이 **밀린 게 아니라 아예 안 띄워졌다.** 12-02 20:30 UTC
# 이후 세 슬롯이 연속으로 건너뛰어졌고(12-02 분, 12-03 20:47, 12-04 02:47),
# API 로 확인하니 run 이 **생성조차 되지 않았다** — 지연 목록에도 없었다.
# 같은 저장소의 validate.yml 예약은 같은 기간에 13분 지연으로 정상 동작했으므로
# Actions 전체 장애도, 할당량 문제도 아니다. 하루 세 번 cron 을 걸어둔 것도
# 띄워지지 않으면 아무 의미가 없다 (12-03 은 그래서 0편이 될 뻔했다).
#
# 그래서 2차 경로를 둔다 — 파이프라인 끝에서 workflow_dispatch 로 깨운다.
# **발행은 그대로 클라우드에서 돈다.** 맥북은 POST 한 번만 보낸다.
# 맥북에서 직접 돌리지 않는 이유: 기사용 한글 폰트·이미지 모델·환경변수가
# 전부 러너에 맞춰져 있고, 로컬에서 돌리면 오전 push 충돌 문제가 되살아난다.
# 그날(KST) 기사가 이미 있으면 news_pipeline.py 가 즉시 끝내므로 중복은 없다.
# 토큰은 git push 가 쓰는 것과 같은 키체인 자격증명을 그대로 꺼내 쓴다
# (별도 토큰을 파일에 적어두지 않는다).
if [ "$GIT_BROKEN" = "0" ]; then
    echo ""
    echo "--- [기사 발행 트리거] $(date '+%H:%M:%S') ---"
    NEWS_REPO=$(git config --get remote.origin.url 2>/dev/null \
                | sed -E 's#.*github\.com[:/]##; s#\.git$##')
    NEWS_TOKEN=$(printf 'protocol=https\nhost=github.com\n\n' \
                 | git credential fill 2>/dev/null | sed -n 's/^password=//p')
    if [ -z "$NEWS_REPO" ] || [ -z "$NEWS_TOKEN" ]; then
        echo "[news] ⚠ 저장소명 또는 GitHub 토큰을 못 찾아 건너뜁니다 — 예약 실행에만 의존하게 됩니다"
    else
        wait_for_network 120 "news"
        DISPATCH_CODE=$(curl -s -o /dev/null -w '%{http_code}' --max-time 60 -X POST \
            -H 'Accept: application/vnd.github+json' \
            -H "Authorization: Bearer $NEWS_TOKEN" \
            "https://api.github.com/repos/${NEWS_REPO}/actions/workflows/news-daily.yml/dispatches" \
            -d '{"ref":"main"}' 2>/dev/null)
        if [ "$DISPATCH_CODE" = "204" ]; then
            echo "[news] 발행 워크플로를 깨웠습니다 (workflow_dispatch) — 클라우드에서 작성·커밋됩니다"
        else
            echo "[news] ❌ 발행 트리거 실패 (HTTP ${DISPATCH_CODE:-없음})"
            echo "[news]    토큰에 workflow 권한이 없거나 네트워크가 죽은 것입니다."
            echo "[news]    이 상태로 예약 실행까지 안 띄워지면 그날 기사가 빕니다 — /admin 에서 확인할 것."
        fi
    fi
    unset NEWS_TOKEN
fi

echo ""
echo "================================================================"
echo "[$(date '+%Y-%m-%d %H:%M:%S')] 일일 파이프라인 종료"
echo "================================================================"
