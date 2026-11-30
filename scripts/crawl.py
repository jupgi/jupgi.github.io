"""딜줍기 크롤러: 뽐뿌게시판 목록에서 딜 정보를 모아 deals.json으로 저장해요.

- robots.txt에서 허용된 /zboard/ 목록 페이지만 읽어요.
- 제목·쇼핑몰·가격·댓글/추천 수·원문 링크만 저장하고 본문은 가져오지 않아요.
- 페이지 사이에 몇 초씩 쉬어서 사이트에 부담을 주지 않아요.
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
PAGES = 3                 # 1~3페이지 (약 60개 딜)
DELAY_SECONDS = 3         # 페이지 사이 대기 시간
KEEP_HOURS = 168          # 7일(168시간)보다 오래된 딜은 목록에서 빼요
OUT = Path(__file__).resolve().parent.parent / "deals.json"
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

PRICE_PAREN = re.compile(r"\(([^()]*\d[^()]*)\)?\s*$")


def split_price(title: str):
    """'상품명 (16,900원/무료)' → ('상품명', '16,900원', '무료')"""
    m = PRICE_PAREN.search(title)
    if not m:
        return title.strip(), "", ""
    inside = m.group(1)
    name = title[: m.start()].strip() or title.strip()
    parts = [p.strip() for p in inside.split("/") if p.strip()]
    price = parts[0] if parts else ""
    ship = " / ".join(parts[1:]) if len(parts) > 1 else ""
    if not re.search(r"\d", price):
        return title.strip(), "", ""
    if re.fullmatch(r"[\d,]+", price):
        price += "원"
    return name, price, ship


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
            "title": (f"[{shop}] " if shop else "") + full_title,
            "name": name,
            "shop": shop or "기타",
            "price": price,
            "ship": ship,
            "category": CATEGORY_MAP.get(raw_cat, "기타"),
            "rawCategory": raw_cat,
            "comments": to_int(comments.get_text() if comments else ""),
            "likes": to_int(rec.get_text() if rec else ""),
            "ended": "end" in classes or "종료" in full_title,
            "source": "뽐뿌",
            "url": f"{BASE}view.php?id=ppomppu&no={no.group(1)}",
            "postedAt": posted.isoformat(),
        })
    return deals


def fetch(page: int) -> str:
    res = requests.get(LIST_URL.format(page=page), headers=HEADERS, timeout=20)
    res.raise_for_status()
    res.encoding = "cp949"  # 뽐뿌는 EUC-KR 인코딩이에요
    return res.text


def main():
    found = {}
    errors = []
    for page in range(1, PAGES + 1):
        try:
            for d in parse(fetch(page)):
                found.setdefault(d["id"], d)
        except Exception as e:  # 한 페이지가 실패해도 나머지는 계속해요
            errors.append(f"page {page}: {e}")
        if page < PAGES:
            time.sleep(DELAY_SECONDS)

    # 이전 결과와 합쳐서, 이번에 못 본 최근 딜도 KEEP_HOURS 동안 유지해요
    old = []
    if OUT.exists():
        try:
            old = json.loads(OUT.read_text(encoding="utf-8")).get("deals", [])
        except Exception:
            old = []
    cutoff = datetime.now(KST) - timedelta(hours=KEEP_HOURS)
    for d in old:
        if d.get("id") not in found and datetime.fromisoformat(d["postedAt"]) >= cutoff:
            found[d["id"]] = d

    if not found:
        print("가져온 딜이 없어요:", errors, file=sys.stderr)
        sys.exit(1)  # 빈 파일로 덮어쓰지 않아요

    deals = sorted(found.values(), key=lambda d: d["postedAt"], reverse=True)
    OUT.write_text(json.dumps({
        "updatedAt": datetime.now(KST).isoformat(timespec="seconds"),
        "count": len(deals),
        "deals": deals,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"딜 {len(deals)}개 저장", "(일부 실패: " + "; ".join(errors) + ")" if errors else "")


if __name__ == "__main__":
    main()
