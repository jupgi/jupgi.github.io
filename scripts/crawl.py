"""딜줍기 크롤러: 뽐뿌게시판 목록에서 딜 정보를 모아요.

- robots.txt에서 허용된 /zboard/ 목록 페이지만 읽어요.
- 제목·쇼핑몰·가격·댓글/추천 수·글 번호만 저장하고 본문은 가져오지 않아요.
- 페이지 사이에 몇 초씩 쉬어서 사이트에 부담을 주지 않아요.

저장 위치
- archive/YYYY-MM.json : 월별로 모든 딜을 계속 쌓아 둬요 (가격 비교용)
- deals.json           : 최근 7일 딜만 담아요 (첫 화면용)

사용법
- python scripts/crawl.py              → 최신 1~3페이지 (30분마다 자동 실행)
- python scripts/crawl.py backfill 31  → 최근 31일치를 거슬러 올라가며 채우기 (한 번만)
"""
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE = "https://www.ppomppu.co.kr/zboard/"
LIST_URL = BASE + "zboard.php?id=ppomppu&page={page}"
PAGES = 3                 # 평소에는 1~3페이지 (약 60개 딜)
DELAY_SECONDS = 3         # 페이지 사이 대기 시간
BACKFILL_MAX_PAGES = 450  # 과거 채우기 때 최대 페이지 (안전장치)
RECENT_DAYS = 7           # deals.json(첫 화면)에 담을 기간
ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "deals.json"
ARCHIVE = ROOT / "archive"
KST = timezone(timedelta(hours=9))
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; jupgi-bot/1.0; +https://jupgi.github.io)",
    "Accept-Language": "ko-KR,ko;q=0.9",
}

# 뽐뿌 분류 → 딜줍기 분류
CATEGORY_MAP = {
    "식품/건강": "식품",
    "컴퓨터": "디지털", "디지털": "디지털",
    "가전/가구": "생활", "육아": "생활", "서적": "생활", "등산/캠핑": "생활",
    "의류/잡화": "패션", "화장품": "패션",
}

PAREN = re.compile(r"\(([^()]*)\)?")
NUM = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(만)?\s*원?")


def split_price(title: str):
    """'상품명 (16,900원/무료)' → ('상품명', '16,900원', '무료')
    '상품명 (14,610원) (무료)' 처럼 괄호가 나뉜 경우도 처리해요."""
    groups = list(PAREN.finditer(title))
    for i in range(len(groups) - 1, -1, -1):
        inside = groups[i].group(1)
        if not re.search(r"\d", inside):
            continue
        parts = [p.strip() for p in inside.split("/") if p.strip()]
        price = parts[0] if parts else ""
        ship = " / ".join(parts[1:])
        if not ship and i + 1 < len(groups):
            ship = groups[i + 1].group(1).strip()
        if re.fullmatch(r"[\d,]+", price):
            price += "원"
        name = title[: groups[i].start()].strip() or title.strip()
        return name, price, ship
    return title.strip(), "", ""


def price_value(price: str) -> int:
    """'카카오페이 370,140원' → 370140, '122만원' → 1220000 (못 읽으면 0)"""
    m = NUM.search(price or "")
    if not m:
        return 0
    value = float(m.group(1).replace(",", ""))
    if m.group(2):
        value *= 10000
    value = int(value)
    return value if value >= 100 else 0


def to_int(text) -> int:
    m = re.search(r"\d+", text or "")
    return int(m.group()) if m else 0


def parse(html: str):
    soup = BeautifulSoup(html, "html.parser")
    deals = []
    for row in soup.select("tr.baseList"):
        link = row.select_one("a.baseList-title")
        numb = row.select_one("td.baseList-numb")
        if not link or not numb or not numb.get_text(strip=True).isdigit():
            continue  # 공지·공동구매·다른 게시판 광고 줄은 건너뛰어요
        href = link.get("href", "")
        no = re.search(r"[?&]no=(\d+)", href)
        if "id=ppomppu" not in href or not no:
            continue

        shop_el = link.select_one("em.subject_preface")
        shop = shop_el.get_text(strip=True).strip("[]") if shop_el else ""
        if shop_el:
            shop_el.extract()
        full_title = link.get_text(" ", strip=True)
        name, price, ship = split_price(full_title)

        time_td = row.select_one("time.baseList-time")
        stamp = time_td.find_parent("td").get("title", "") if time_td else ""
        try:
            posted = datetime.strptime(stamp, "%y.%m.%d %H:%M:%S").replace(tzinfo=KST)
        except ValueError:
            continue

        cat_el = row.select_one("small.baseList-small")
        raw_cat = cat_el.get_text(strip=True).strip("[]") if cat_el else ""
        rec = row.select_one("td.baseList-rec")
        comments = row.select_one("span.baseList-c")
        classes = " ".join(link.get("class", []))

        deals.append({
            "id": int(no.group(1)),
            "name": name,
            "shop": shop or "기타",
            "price": price,
            "priceValue": price_value(price),
            "ship": ship,
            "category": CATEGORY_MAP.get(raw_cat, "기타"),
            "comments": to_int(comments.get_text() if comments else ""),
            "likes": to_int(rec.get_text() if rec else ""),
            "ended": "end" in classes or "종료" in full_title,
            "postedAt": posted.isoformat(),
        })
    return deals


def fetch(page: int) -> str:
    res = requests.get(LIST_URL.format(page=page), headers=HEADERS, timeout=20)
    res.raise_for_status()
    res.encoding = "cp949"  # 뽐뿌는 EUC-KR 인코딩이에요
    return res.text


# ---------- 저장 ----------

def load_month(month: str) -> dict:
    path = ARCHIVE / f"{month}.json"
    if not path.exists():
        return {}
    try:
        return {d["id"]: d for d in json.loads(path.read_text(encoding="utf-8"))["deals"]}
    except Exception:
        return {}


def save_archive(new_deals):
    """새로 본 딜을 월별 파일에 합쳐 넣어요. 같은 글이면 최신 정보(댓글·추천·종료)로 바꿔요."""
    ARCHIVE.mkdir(exist_ok=True)
    by_month = {}
    for d in new_deals:
        by_month.setdefault(d["postedAt"][:7], []).append(d)
    for month, items in by_month.items():
        merged = load_month(month)
        for d in items:
            merged[d["id"]] = d
        deals = sorted(merged.values(), key=lambda d: d["postedAt"], reverse=True)
        (ARCHIVE / f"{month}.json").write_text(
            json.dumps({"month": month, "count": len(deals), "deals": deals},
                       ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8")
    months = sorted(p.stem for p in ARCHIVE.glob("????-??.json"))
    (ARCHIVE / "index.json").write_text(json.dumps({"months": months}), encoding="utf-8")


def save_recent():
    """월별 보관함에서 최근 7일 딜만 골라 deals.json(첫 화면)을 만들어요."""
    now = datetime.now(KST)
    cutoff = now - timedelta(days=RECENT_DAYS)
    months = {now.strftime("%Y-%m"), cutoff.strftime("%Y-%m")}
    deals = []
    for m in months:
        deals += [d for d in load_month(m).values()
                  if datetime.fromisoformat(d["postedAt"]) >= cutoff]
    deals.sort(key=lambda d: d["postedAt"], reverse=True)
    OUT.write_text(json.dumps({
        "updatedAt": now.isoformat(timespec="seconds"),
        "count": len(deals),
        "deals": deals,
    }, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return len(deals)


def migrate_old_deals_json():
    """예전 형식 deals.json(아카이브가 생기기 전)에 있던 딜도 보관함으로 옮겨요."""
    if ARCHIVE.exists() or not OUT.exists():
        return []
    try:
        old = json.loads(OUT.read_text(encoding="utf-8")).get("deals", [])
    except Exception:
        return []
    keep = ("id", "name", "shop", "price", "ship", "category", "comments", "likes", "ended", "postedAt")
    out = []
    for d in old:
        if "id" in d and "postedAt" in d:
            item = {k: d.get(k) for k in keep}
            item["name"] = item["name"] or d.get("title", "")
            item["priceValue"] = price_value(item["price"] or "")
            out.append(item)
    return out


# ---------- 실행 ----------

def crawl_latest():
    found, errors = [], []
    for page in range(1, PAGES + 1):
        try:
            found += parse(fetch(page))
        except Exception as e:  # 한 페이지가 실패해도 나머지는 계속해요
            errors.append(f"page {page}: {e}")
        if page < PAGES:
            time.sleep(DELAY_SECONDS)
    return found, errors


def crawl_backfill(days: int):
    cutoff = datetime.now(KST) - timedelta(days=days)
    found, errors, fails = [], [], 0
    for page in range(1, BACKFILL_MAX_PAGES + 1):
        try:
            deals = parse(fetch(page))
            fails = 0
        except Exception as e:
            errors.append(f"page {page}: {e}")
            fails += 1
            if fails >= 5:
                print("연속 5번 실패해서 멈춰요", file=sys.stderr)
                break
            time.sleep(DELAY_SECONDS * 3)
            continue
        found += deals
        newest = max((d["postedAt"] for d in deals), default=None)
        if page % 20 == 0:
            print(f"{page}페이지까지 읽음 · 딜 {len(found)}개 · 마지막 {newest}", flush=True)
        if newest and datetime.fromisoformat(newest) < cutoff:
            print(f"{page}페이지에서 {days}일 전까지 도달", flush=True)
            break
        time.sleep(DELAY_SECONDS)
    return found, errors


def main():
    args = sys.argv[1:]
    if args and args[0] == "backfill":
        days = int(args[1]) if len(args) > 1 else 31
        found, errors = crawl_backfill(days)
    else:
        found, errors = crawl_latest()

    found = migrate_old_deals_json() + found
    if not found:
        print("가져온 딜이 없어요:", errors, file=sys.stderr)
        sys.exit(1)  # 기존 파일은 그대로 둬요

    save_archive(found)
    recent = save_recent()
    print(f"새로 읽은 딜 {len(found)}개 · 첫 화면 딜 {recent}개",
          "(일부 실패: " + "; ".join(errors[:5]) + ")" if errors else "")


if __name__ == "__main__":
    main()
