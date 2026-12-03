#!/usr/bin/env python3
"""GitHub Pages용 정적 스냅샷 빌더.
server.py의 수집 함수를 재사용해 모든 탭 데이터를 JSON으로 저장하고,
핫링크가 막힌 썸네일(인스타/틱톡/트위터 CDN)은 내려받아 로컬 파일로 바꿉니다.
GitHub Actions가 1시간마다 실행해 결과를 GitHub Pages로 배포합니다.
사용: python3 collect.py [출력폴더=_site]
"""
import datetime
import hashlib
import re
import json
import os
import shutil
import sys
import time
from urllib.parse import quote
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import server

OUT = sys.argv[1] if len(sys.argv) > 1 else "_site"
PERIODS = ("day", "week", "month")
IMG_LIMIT = 400  # 스냅샷당 내려받는 썸네일 최대 개수
# 수집이 실패(0개)한 소스는 이전 배포 스냅샷을 재사용합니다
PAGES_BASE = os.environ.get("PAGES_BASE", "https://lmorejh.github.io/daily-trend-viewer/")

# static_shim.js의 SLUG와 반드시 일치해야 합니다 (파일명에 쓸 영문 슬러그)
CATEGORY_SLUGS = {
    "전체": "all", "🔥 지금 뜨는": "hot", "랜덤박스": "randombox", "가챠": "gacha", "뽑기": "ppopgi",
    "언박싱": "unboxing", "명품하울": "luxhaul", "명품개봉": "luxopen", "명품추천": "luxpick",
}


# ---------------------------------------------------------------- 릴스 (Apify)
# imginn·인스타그램이 GitHub 서버와 일반 PC의 무인증 조회를 모두 막아(403/429),
# 릴스는 Apify 무료 크레딧(월 $5, 카드 미등록 시 초과 과금 없음)으로 수집합니다.
# 저장소 Settings → Secrets → Actions 에 APIFY_TOKEN 이 있을 때만 동작합니다.
#
# 계정별이 아니라 '분야 상관없이 최근 7일간 조회수가 터진 한국 릴스'를 모읍니다.
# 해외 릴스는 제외합니다(캡션에 한글이 3글자 이상 있는 릴스만).
# memo23/instagram-reels-search-scraper 를 검색어마다 조회수순(most_viewed)으로 1번씩 실행해
# 상위 3개를 받습니다(무료 플랜은 실행당 첫 검색어만, 상위 3개만 썸네일·캡션이 온전히 옵니다).
# 매일 아침(예약 실행)과 수동 실행 때만 수집하고, 이전 스냅샷과 합쳐 최근 7일치를 유지합니다.
# 비용: 검색어 1개당 약 $0.0046 → 16개 × 매일 ≈ 월 $2.2
TREND_ACTOR = "memo23~instagram-reels-search-scraper"
TREND_QUERIES = [
    "릴스", "챌린지", "밈", "웃긴영상", "일상", "커플", "먹방", "브이로그",
    "패션", "뷰티", "광고", "꿀팁", "공감", "인스타툰", "자취", "리뷰",
]
TREND_PER_QUERY = 3
TREND_WITHIN_DAYS = 7
TREND_MAX_CHARGE_PER_RUN = 0.01
REELS_KEEP_DAYS = 7
REELS_MAX = 120


def should_collect_reels():
    if not os.environ.get("APIFY_TOKEN"):
        print("릴스: APIFY_TOKEN 없음 — 이전 스냅샷 사용")
        return False
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    if event in ("schedule", "workflow_dispatch"):
        return True
    print("릴스: '%s' 실행이라 새로 수집하지 않음 — 이전 스냅샷 사용" % event)
    return False


def load_previous(name):
    """이전 배포 스냅샷(JSON)을 읽습니다. 없으면 None."""
    try:
        _, body = server.http_get(PAGES_BASE + "data/" + name, timeout=15)
        return json.loads(body.decode("utf-8"))
    except Exception:
        return None


def restore_local_images(items, field):
    """이전 스냅샷 항목의 img/... 썸네일을 이전 배포에서 다시 받아 새 사이트에 넣습니다."""
    for it in items:
        v = it.get(field) or ""
        if not v.startswith("img/"):
            continue
        dst = os.path.join(OUT, "img", v.split("/", 1)[1])
        if os.path.exists(dst):
            continue
        try:
            _, img = server.http_get(PAGES_BASE + v, timeout=15)
            with open(dst, "wb") as fh:
                fh.write(img)
        except Exception:
            it[field] = ""


def merge_reels(new, prev):
    """새로 받은 릴스 + 이전 스냅샷 (새 데이터 우선, 오래된 릴스 제외, 조회수순)."""
    cutoff = time.time() - REELS_KEEP_DAYS * 86400
    merged = {r["url"]: r for r in (prev or []) if not is_celeb_account(r.get("account"))}
    for r in new:
        merged[r["url"]] = r
    out = [r for r in merged.values()
           if r.get("thumbnail") and (not r.get("takenAt") or r["takenAt"] >= cutoff)]
    out.sort(key=lambda r: (r.get("views", 0), r.get("likes", 0)), reverse=True)
    return out[:REELS_MAX]


# 연예인·소속사 공식 계정 제외 (광고 소재 레퍼런스로 맞지 않음).
# 인스타 인증 배지(파란 체크) 계정은 대부분 연예인·방송·대형 브랜드라 모두 빼고,
# 인증이 없더라도 아이디에 아래 단어가 들어가면 소속사·방송·연예 계정으로 보고 뺍니다.
CELEB_ID_WORDS = [
    "_ent", "ent_", "entertainment", "label", "pledis", "smtown", "jype",
    "ygent", "hybe", "bighit", "starship", "cube", "fnc", "kpop", "idol",
    "mbc", "kbs", "sbs", "jtbc", "tvn", "mnet", "netflix", "drama", "_tv", "tv_",
]
# 제외에서 빼고 싶은(남겨 둘) 계정이 있으면 여기에 아이디를 넣으세요
ALLOW_ACCOUNTS = []


# 아이돌·가수 공식 계정 (계정 이름에 이 단어가 들어가면 제외). 짧은 이름은 계정 이름이 정확히 같을 때만 제외
CELEB_NAMES = ["enhypen", "blackpink", "bangtan", "newjeans", "aespa", "seventeen", "straykids",
               "twicetagram", "lesserafim", "illit", "babymonster", "riize", "zerobaseone", "redvelvet",
               "itzy", "nmixx", "kissoflife", "boynextdoor", "ateez", "theboyz", "kep1er",
               "fromis", "gidle", "i_dle", "plave", "qwer", "hearts2hearts", "meovv", "katseye",
               "cortis", "allday_project", "shinee", "superjunior", "monsta_x"]
CELEB_EXACT = ["bts", "bts.bighitofficial", "ive", "ive.official", "txt", "txt_bighit", "tws", "tws_pledis",
               "wayv", "izna", "kiiikiii", "nexz", "xikers", "ygtreasuremaker", "treasuremembers",
               "weareoneexo", "nct", "nct_dream", "nct127", "nctwish", "nct_wish", "nctzen"]


def is_celeb_account(username, verified=False):
    u = (username or "").lower()
    if u in ALLOW_ACCOUNTS:
        return False
    return (bool(verified) or any(w in u for w in CELEB_ID_WORDS)
            or any(n in u for n in CELEB_NAMES) or u in CELEB_EXACT)


def is_korean(text):
    """캡션에 한글이 3글자 이상 있으면 국내 릴스로 봅니다 (해외 릴스 제외용)."""
    return len(re.findall(r"[가-힣]", text or "")) >= 3


def _parse_time(v):
    if isinstance(v, (int, float)):
        return int(v)
    try:
        return int(datetime.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def fetch_trend_query(q):
    url = ("https://api.apify.com/v2/acts/%s/run-sync-get-dataset-items?clean=true"
           "&maxTotalChargeUsd=%s&timeout=240" % (TREND_ACTOR, TREND_MAX_CHARGE_PER_RUN))
    payload = {"queries": [q], "sortBy": "most_viewed", "postedWithinDays": TREND_WITHIN_DAYS,
               "maxResultsPerQuery": TREND_PER_QUERY, "compact": True}
    try:
        items = server.http_json(url, payload,
                                 headers={"Authorization": "Bearer " + os.environ["APIFY_TOKEN"]},
                                 timeout=260)
    except Exception as e:
        print("  릴스 '%s': Apify 호출 실패 — %r" % (q, e))
        return []
    out = []
    for it in items if isinstance(items, list) else []:
        if it.get("freePlanNote") or not it.get("url") or not it.get("thumbnailUrl"):
            continue  # 무료 플랜에서 일부가 가려진 행은 건너뜀
        if not is_korean(it.get("caption") or ""):
            continue  # 국내 릴스만: 캡션에 한글이 없으면 제외
        if is_celeb_account(it.get("username"), it.get("userIsVerified")):
            continue  # 연예인·소속사·방송 공식 계정 제외
        out.append({
            "account": it.get("username") or "",
            "title": ((it.get("caption") or "").strip().split("\n")[0][:120]) or "(설명 없음)",
            "views": int(it.get("playCount") or 0),
            "likes": max(int(it.get("likeCount") or 0), 0),
            "comments": int(it.get("commentCount") or 0),
            "thumbnail": it["thumbnailUrl"],
            "url": it["url"],
            "takenAt": _parse_time(it.get("takenAt")),
            "topic": q,
        })
    print("  릴스 '%s': %d개" % (q, len(out)))
    return out


def fetch_trending_reels():
    # 무료 플랜은 동시 실행 5개까지라 4개씩 나눠 실행합니다
    with ThreadPoolExecutor(max_workers=4) as pool:
        chunks = list(pool.map(fetch_trend_query, TREND_QUERIES))
    seen, reels = set(), []
    for r in (r for c in chunks for r in c):
        if r["url"] not in seen:
            seen.add(r["url"])
            reels.append(r)
    print("릴스: Apify로 %d개 수집" % len(reels))
    return reels


def write_json(name, obj):
    with open(os.path.join(OUT, "data", name), "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)


def collect_videos():
    def one(args):
        cat, period, shorts = args
        vids, fetched = server.get_videos(cat, period, shorts, force=False)
        return args, vids[:60], fetched

    jobs = [(c, p, s) for c in CATEGORY_SLUGS for p in PERIODS for s in (False, True)]
    with ThreadPoolExecutor(max_workers=3) as pool:
        for (cat, period, shorts), vids, fetched in pool.map(one, jobs):
            name = "videos_%s_%s_%s.json" % (CATEGORY_SLUGS[cat], period, "1" if shorts else "0")
            write_json(name, {"videos": vids, "fetchedAt": fetched})
    print("유튜브/쇼츠: %d개 조합 저장" % len(jobs))


def download_images(items, field):
    """items[*][field]의 CDN 이미지를 내려받고 값을 로컬 경로(img/...)로 바꿉니다."""
    urls = []
    for it in items:
        u = it.get(field) or ""
        if u.startswith("https://") and urlparse(u).netloc.lower().endswith(server.IMG_PROXY_ALLOW):
            urls.append(u)
    urls = list(dict.fromkeys(urls))[:IMG_LIMIT]

    def fetch(u):
        try:
            ctype, body = server.http_get(u, timeout=12)
        except Exception:
            return u, None
        ext = ".png" if "png" in ctype else ".webp" if "webp" in ctype else ".jpg"
        name = hashlib.sha1(u.encode()).hexdigest()[:16] + ext
        with open(os.path.join(OUT, "img", name), "wb") as f:
            f.write(body)
        return u, "img/" + name

    with ThreadPoolExecutor(max_workers=4) as pool:
        mapping = {u: local for u, local in pool.map(fetch, urls) if local}
    for it in items:
        u = it.get(field) or ""
        if u in mapping:
            it[field] = mapping[u]
    return len(mapping)


def carry_forward(name, items_key, current):
    """수집 결과가 비었으면 이전 배포 스냅샷과 커밋된 시드(seed/) 중 최신 것을 재사용합니다.
    (집 PC에서만 접근 가능한 소스(imginn 등)를 GitHub 서버가 못 가져올 때의 폴백)"""
    if current.get(items_key):
        return current
    prev = None
    try:
        _, body = server.http_get(PAGES_BASE + "data/" + name, timeout=15)
        prev = json.loads(body.decode("utf-8"))
    except Exception:
        pass
    seed = None
    try:
        with open(os.path.join(server.BASE_DIR, "seed", name), encoding="utf-8") as f:
            seed = json.load(f)
    except (OSError, json.JSONDecodeError):
        pass
    best, label = None, ""
    for cand, lab in ((prev, "이전 스냅샷"), (seed, "시드")):
        if cand and cand.get(items_key) and \
                (best is None or cand.get("fetchedAt", 0) > best.get("fetchedAt", 0)):
            best, label = cand, lab
    if not best:
        return current
    for it in best[items_key]:
        for fld in ("thumbnail", "media"):
            v = it.get(fld) or ""
            if not v.startswith("img/"):
                continue
            fname = v.split("/", 1)[1]
            dst = os.path.join(OUT, "img", fname)
            if os.path.exists(dst):
                continue
            seedfile = os.path.join(server.BASE_DIR, "seed", "img", fname)
            try:
                if os.path.exists(seedfile):
                    shutil.copy(seedfile, dst)
                else:
                    _, img = server.http_get(PAGES_BASE + v, timeout=15)
                    with open(dst, "wb") as fh:
                        fh.write(img)
            except Exception:
                it[fld] = ""
    print("  → %s: 이번 수집 실패, %s %d개 재사용" % (name, label, len(best[items_key])))
    return best


def build_site():
    base = server.BASE_DIR
    with open(os.path.join(base, "index.html"), encoding="utf-8") as f:
        html = f.read()
    # 메인 스크립트 앞에 정적 모드 심(shim)을 끼워 /api/* 호출을 JSON 파일로 돌립니다
    html = html.replace("<script>", '<script src="static_shim.js"></script>\n<script>', 1)
    with open(os.path.join(OUT, "index.html"), "w", encoding="utf-8") as f:
        f.write(html)
    shutil.copy(os.path.join(base, "static_shim.js"), os.path.join(OUT, "static_shim.js"))
    open(os.path.join(OUT, ".nojekyll"), "w").close()


def main():
    assert set(CATEGORY_SLUGS) == {"전체", server.HOT_CATEGORY, *server.CATEGORIES}, \
        "server.py 카테고리가 바뀌었습니다. CATEGORY_SLUGS를 갱신하세요."
    t0 = time.time()
    os.makedirs(os.path.join(OUT, "data"), exist_ok=True)
    os.makedirs(os.path.join(OUT, "img"), exist_ok=True)

    write_json("categories.json", {"categories": ["전체", server.HOT_CATEGORY] + list(server.CATEGORIES)})
    collect_videos()

    accounts = TREND_QUERIES  # 릴스 탭에는 검색 주제로 표시
    reels, fetched, n = [], time.time(), 0
    if should_collect_reels():
        new = fetch_trending_reels()
        if new:
            n = download_images(new, "thumbnail")
            new = [r for r in new if r["thumbnail"].startswith("img/")]
            prev = (load_previous("reels.json") or {}).get("reels") or []
            restore_local_images(prev, "thumbnail")
            reels = merge_reels(new, prev)
            print("릴스: 새로 %d개 + 이전 스냅샷 합쳐 %d개" % (len(new), len(reels)))
    data = carry_forward("reels.json", "reels",
                         {"reels": reels, "accounts": accounts, "fetchedAt": fetched})
    write_json("reels.json", data)
    print("릴스: %d개 (썸네일 %d개)" % (len(data["reels"]), n))

    posts, accounts, fetched = server.get_x_posts(False)
    n = download_images(posts, "media")
    data = carry_forward("x.json", "posts",
                         {"posts": posts, "accounts": accounts, "fetchedAt": fetched})
    write_json("x.json", data)
    print("X: %d개 (이미지 %d개)" % (len(data["posts"]), n))

    posts, accounts, fetched = server.get_threads_posts(False)
    n = download_images(posts, "media")
    data = carry_forward("threads.json", "posts",
                         {"posts": posts, "accounts": accounts, "fetchedAt": fetched})
    write_json("threads.json", data)
    print("스레드: %d개 (이미지 %d개)" % (len(data["posts"]), n))

    posts, accounts, fetched = server.get_tiktok(False)
    posts = posts[:100]
    n = download_images(posts, "thumbnail")
    data = carry_forward("tiktok.json", "posts",
                         {"posts": posts, "accounts": accounts, "fetchedAt": fetched})
    write_json("tiktok.json", data)
    print("틱톡: %d개 (썸네일 %d개)" % (len(data["posts"]), n))

    data, fetched = server.get_ai_data(False)
    write_json("ai.json", {**data, "fetchedAt": fetched})
    print("AI: 뉴스 %d건, 모델 %d개" % (len(data["news"]),
          len(data["models"]["latest"]) + len(data["models"]["trending"])))

    build_site()
    print("완료: %.0f초, 출력=%s" % (time.time() - t0, OUT))


if __name__ == "__main__":
    main()
