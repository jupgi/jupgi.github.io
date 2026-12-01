"""딜줍기 크롤러: 핫딜 게시판 목록에서 딜 정보를 모아요.

모으는 곳 (모두 robots.txt에서 허용된 목록 페이지만 읽어요)
- 뽐뿌   뽐뿌게시판      /zboard/zboard.php?id=ppomppu
- 클리앙 알뜰구매        /service/board/jirum        (첫 페이지만, ?가 붙은 주소는 금지라서)
- 루리웹 핫딜/예판       /market/board/1020

- 제목·쇼핑몰·가격·댓글/추천 수·글 번호만 저장하고 본문은 가져오지 않아요.
- 페이지 사이에 몇 초씩 쉬어서 사이트에 부담을 주지 않아요.

저장 위치
- archive/YYYY-MM.json : 월별로 모든 딜을 계속 쌓아 둬요 (가격 비교용)
- deals.json           : 최근 7일 딜만 담아요 (첫 화면용)

사용법
- python scripts/crawl.py              → 사이트별 최신 페이지 (30분마다 자동 실행)
- python scripts/crawl.py backfill 31  → 뽐뿌 최근 31일치를 거슬러 올라가며 채우기 (한 번만)
"""
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

DELAY_SECONDS = 3         # 같은 사이트 페이지 사이 대기 시간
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

PAREN = re.compile(r"\(([^()]*)\)?")
NUM = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(만)?\s*원?")
TAIL_PRICE = re.compile(r"(\d[\d,]*\s*원)\s*(?:/\s*([^\s/()]+))?\s*$")


# ---------- 공통 도우미 ----------

def guess_category(raw: str, name: str = "") -> str:
    """사이트마다 다른 분류 이름을 딜줍기 분류(식품·생활·디지털·패션·기타)로 맞춰요."""
    r = raw or ""
    if re.search(r"식품|먹거리|음식|건강", r):
        return "식품"
    if re.search(r"컴퓨터|디지털|PC|가전|게임|모바일|SW|소프트|하드", r, re.I):
        return "디지털"
    if re.search(r"의류|패션|잡화|화장품|뷰티|신발", r):
        return "패션"
    if re.search(r"생활|가구|육아|서적|도서|등산|캠핑|스포츠|주방", r):
        return "생활"
    # 사이트 분류로 알 수 없으면 상품 이름으로 짐작해요
    n = (name or "").lower()
    if re.search(r"콜라|사이다|생수|삼다수|커피|우유|라면|햇반|쌀|김치|만두|고기|돼지|한우|소고기|닭|치킨|피자|과자|과일|귤|사과|딸기|참치|계란|두유|음료|맥주|견과|도시락|밀키트|간식|밥|면|어묵|곰탕|갈비|삼겹", n):
        return "식품"
    if re.search(r"모니터|노트북|ssd|hdd|이어폰|헤드폰|에어팟|버즈|아이폰|아이패드|갤럭시|충전|배터리|파워뱅크|키보드|마우스|tv|ps5|스위치|xbox|게임|그래픽|cpu|램|공유기|카메라|스피커|태블릿|워치|앱|\bios\b", n):
        return "디지털"
    if re.search(r"티셔츠|셔츠|바지|팬츠|청바지|패딩|자켓|재킷|코트|후리스|니트|신발|운동화|스니커즈|부츠|양말|가방|백팩|모자|속옷|레깅스|원피스", n):
        return "패션"
    if re.search(r"휴지|화장지|키친타월|물티슈|세제|섬유유연제|샴푸|린스|바디워시|치약|칫솔|기저귀|청소기|수건|이불|베개|냄비|프라이팬|텀블러|건전지|전구|매트|선풍기|가습기|제습기", n):
        return "생활"
    return "기타"


def split_price(title: str):
    """'상품명 (16,900원/무료)' → ('상품명', '16,900원', '무료')
    '상품명 (14,610원) (무료)', '상품명 43,610원/무배' 도 처리해요."""
    t = re.sub(r"(\.\.\.|…)\s*$", "", title.strip())
    groups = list(PAREN.finditer(t))
    for i in range(len(groups) - 1, -1, -1):
        inside = groups[i].group(1)
        if not re.search(r"\d", inside) or not re.search(r"원|\$|\d{1,3},\d{3}", inside):
            continue
        parts = [p.strip() for p in inside.split("/") if p.strip()]
        price = re.sub(r"(\.\.\.|…)$", "", parts[0]) if parts else ""
        ship = " / ".join(parts[1:])
        if not ship and i + 1 < len(groups):
            ship = groups[i + 1].group(1).strip()
        if re.fullmatch(r"[\d,]+", price):
            price += "원"
        name = t[: groups[i].start()].strip() or t
        return name, price, ship
    m = TAIL_PRICE.search(t)
    if m:
        return t[: m.start()].strip(), m.group(1).replace(" ", ""), m.group(2) or ""
    return t, "", ""


def price_value(price: str) -> int:
    """'카카오페이 370,140원' → 370140, '122만원' → 1220000 (못 읽으면 0, 달러는 0)"""
    if "$" in (price or ""):
        return 0
    m = NUM.search(price or "")
    if not m:
        return 0
    value = float(m.group(1).replace(",", ""))
    if m.group(2):
        value *= 10000
    value = int(value)
    return value if value >= 100 else 0


def to_int(text) -> int:
    m = re.search(r"\d+", (text or "").replace(",", ""))
    return int(m.group()) if m else 0


def make_deal(source, no, shop, title, posted, raw_cat, comments, likes, ended):
    name, price, ship = split_price(title)
    if re.fullmatch(r"[\d,]+원?", ship or ""):
        ship = f"배송비 {ship.rstrip('원')}원"
    return {
        "id": f"{source}:{no}",
        "source": source,
        "no": int(no),
        "name": name,
        "shop": shop or "기타",
        "price": price,
        "priceValue": price_value(price),
        "ship": ship,
        "category": guess_category(raw_cat, name),
        "comments": comments,
        "likes": likes,
        "ended": bool(ended),
        "postedAt": posted.isoformat(),
    }


def get(url: str, encoding: str | None = None) -> str:
    res = requests.get(url, headers=HEADERS, timeout=20)
    res.raise_for_status()
    if encoding:
        res.encoding = encoding
    return res.text


# ---------- 뽐뿌 ----------

def parse_ppomppu(html: str):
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
        title = link.get_text(" ", strip=True)
        time_td = row.select_one("time.baseList-time")
        stamp = time_td.find_parent("td").get("title", "") if time_td else ""
        try:
            posted = datetime.strptime(stamp, "%y.%m.%d %H:%M:%S").replace(tzinfo=KST)
        except ValueError:
            continue
        cat_el = row.select_one("small.baseList-small")
        rec = row.select_one("td.baseList-rec")
        comments = row.select_one("span.baseList-c")
        classes = " ".join(link.get("class", []))
        deals.append(make_deal(
            "ppomppu", no.group(1), shop, title, posted,
            cat_el.get_text(strip=True).strip("[]") if cat_el else "",
            to_int(comments.get_text() if comments else ""),
            to_int(rec.get_text() if rec else ""),
            "end" in classes or "종료" in title,
        ))
    return deals


# ---------- 클리앙 ----------

def parse_clien(html: str):
    soup = BeautifulSoup(html, "html.parser")
    deals = []
    for row in soup.select("div.list_item.jirum"):
        no = row.get("data-board-sn", "")
        subj = row.select_one(".list_subject")
        stamp = row.select_one(".list_time .timestamp")
        if not no.isdigit() or not subj or not stamp:
            continue
        title = (subj.get("title") or subj.get_text(" ", strip=True)).strip()
        m = re.match(r"\s*\[([^\]]{1,20})\]\s*(.*)", title)
        shop, title = (m.group(1), m.group(2)) if m else ("", title)
        try:
            posted = datetime.strptime(stamp.get_text(strip=True), "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
        except ValueError:
            continue
        cat = row.select_one(".keyword .icon_keyword")
        like = row.select_one(".list_symph em") or row.select_one(".list_votes")
        deals.append(make_deal(
            "clien", no, shop, title, posted,
            cat.get_text(strip=True) if cat else "",
            to_int(row.get("data-comment-count", "")),
            to_int(like.get_text() if like else ""),
            "sold_out" in row.get("class", []) or "종료" in title[:6],
        ))
    return deals


# ---------- 루리웹 ----------

def ruliweb_time(text: str, now: datetime) -> datetime | None:
    """목록에는 오늘 글은 '20:45', 지난 글은 '2026.11.26'처럼만 나와요."""
    text = text.strip()
    try:
        if re.fullmatch(r"\d{1,2}:\d{2}", text):
            h, mi = map(int, text.split(":"))
            t = now.replace(hour=h, minute=mi, second=0, microsecond=0)
            return t - timedelta(days=1) if t > now + timedelta(minutes=5) else t
        if re.fullmatch(r"\d{4}\.\d{2}\.\d{2}", text):
            return datetime.strptime(text, "%Y.%m.%d").replace(hour=12, tzinfo=KST)
        if re.fullmatch(r"\d{2}\.\d{2}\.\d{2}", text):
            return datetime.strptime(text, "%y.%m.%d").replace(hour=12, tzinfo=KST)
    except ValueError:
        pass
    return None


def parse_ruliweb(html: str):
    soup = BeautifulSoup(html, "html.parser")
    now = datetime.now(KST)
    deals = []
    for row in soup.select("tr.table_body"):
        classes = row.get("class", [])
        if "notice" in classes or "best" in classes or any("_ad" in c for c in classes):
            continue
        no_td = row.select_one("td.id")
        link = row.select_one("a.subject_link")
        if not no_td or not link or not no_td.get_text(strip=True).isdigit():
            continue
        no = no_td.get_text(strip=True)
        reply = link.select_one(".num_reply")
        comments = to_int(reply.get_text()) if reply else 0
        if reply:
            reply.extract()
        tag = link.select_one(".subject_tag")
        shop = tag.get_text(strip=True).strip("[]") if tag else ""
        if tag:
            tag.extract()
        title = link.get_text(" ", strip=True)
        subj_td = row.select_one("td.subject")
        ended = "[종료]" in (subj_td.get_text() if subj_td else "")  # 종료 표시는 링크 밖에 붙어 있어요
        m = re.match(r"\s*\[종료\]\s*(.*)", title)
        if m:
            ended, title = True, m.group(1)
        if not shop:
            m = re.match(r"\s*\[([^\]]{1,20})\]\s*(.*)", title)
            if m:
                shop, title = m.group(1), m.group(2)
        if shop == "종료":
            ended, shop = True, ""
        posted = ruliweb_time(row.select_one("td.time").get_text() if row.select_one("td.time") else "", now)
        if not posted:
            continue
        cat = row.select_one("td.divsn")
        rec = row.select_one("td.recomd")
        deals.append(make_deal(
            "ruliweb", no, shop, title, posted,
            cat.get_text(strip=True) if cat else "",
            comments, to_int(rec.get_text() if rec else ""), ended,
        ))
    return deals


SOURCES = {
    "ppomppu": {
        "pages": [f"https://www.ppomppu.co.kr/zboard/zboard.php?id=ppomppu&page={p}" for p in (1, 2, 3)],
        "encoding": "cp949",  # 뽐뿌는 EUC-KR 인코딩이에요
        "parse": parse_ppomppu,
    },
    "clien": {
        "pages": ["https://www.clien.net/service/board/jirum"],
        "encoding": None,
        "parse": parse_clien,
    },
    "ruliweb": {
        "pages": ["https://bbs.ruliweb.com/market/board/1020"],
        "encoding": None,
        "parse": parse_ruliweb,
    },
}


# ---------- 저장 ----------

def upgrade(d: dict) -> dict:
    """예전 형식(뽐뿌만 있던 시절, 숫자 id) 딜을 새 형식으로 바꿔요."""
    if isinstance(d.get("id"), int):
        d = {**d, "source": "ppomppu", "no": d["id"], "id": f"ppomppu:{d['id']}"}
    d.setdefault("source", d["id"].split(":")[0])
    d.setdefault("no", int(d["id"].split(":")[1]))
    for k in ("title", "url", "rawCategory"):
        d.pop(k, None)
    return d


def load_month(month: str) -> dict:
    path = ARCHIVE / f"{month}.json"
    if not path.exists():
        return {}
    try:
        return {x["id"]: x for x in map(upgrade, json.loads(path.read_text(encoding="utf-8"))["deals"])}
    except Exception:
        return {}


def save_archive(new_deals):
    """새로 본 딜을 월별 파일에 합쳐 넣어요. 같은 글이면 댓글·추천·종료만 최신으로 바꾸고 올린 시간은 처음 값을 지켜요."""
    ARCHIVE.mkdir(exist_ok=True)
    by_month = {}
    for d in new_deals:
        by_month.setdefault(d["postedAt"][:7], []).append(d)
    for month, items in by_month.items():
        merged = load_month(month)
        for d in items:
            old = merged.get(d["id"])
            if old:
                d = {**d, "postedAt": old["postedAt"]}
                if not d["price"] and old.get("price"):
                    d.update(price=old["price"], priceValue=old.get("priceValue", 0), ship=old.get("ship", ""))
            merged[d["id"]] = d
        deals = sorted(merged.values(), key=lambda d: d["postedAt"], reverse=True)
        (ARCHIVE / f"{month}.json").write_text(
            json.dumps({"month": month, "count": len(deals), "deals": deals},
                       ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8")
    # 예전 형식 파일도 한 번씩 새 형식으로 저장해요
    for path in ARCHIVE.glob("????-??.json"):
        if path.stem not in by_month:
            deals = sorted(load_month(path.stem).values(), key=lambda d: d["postedAt"], reverse=True)
            path.write_text(json.dumps({"month": path.stem, "count": len(deals), "deals": deals},
                                       ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    months = sorted(p.stem for p in ARCHIVE.glob("????-??.json"))
    (ARCHIVE / "index.json").write_text(json.dumps({"months": months}), encoding="utf-8")


def save_recent():
    """월별 보관함에서 최근 7일 딜만 골라 deals.json(첫 화면)을 만들어요."""
    now = datetime.now(KST)
    cutoff = now - timedelta(days=RECENT_DAYS)
    months = {now.strftime("%Y-%m"), cutoff.strftime("%Y-%m")}
    deals = []
    for m in months:
        deals += [d for d in load_month(m).values() if datetime.fromisoformat(d["postedAt"]) >= cutoff]
    deals.sort(key=lambda d: d["postedAt"], reverse=True)
    OUT.write_text(json.dumps({
        "updatedAt": now.isoformat(timespec="seconds"),
        "count": len(deals),
        "sources": sorted({d["source"] for d in deals}),
        "deals": deals,
    }, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    update_snapshot(deals)
    return len(deals)


# ---------- 검색엔진용 정적 스냅샷 ----------
INDEX_HTML = ROOT / "index.html"
SNAPSHOT_START = "<!-- SEO_SNAPSHOT_START -->"
SNAPSHOT_END = "<!-- SEO_SNAPSHOT_END -->"
SNAPSHOT_MAX = 80
DEAL_URL = {
    "ppomppu": lambda no: f"https://www.ppomppu.co.kr/zboard/view.php?id=ppomppu&no={no}",
    "clien": lambda no: f"https://www.clien.net/service/board/jirum/{no}",
    "ruliweb": lambda no: f"https://bbs.ruliweb.com/market/board/1020/read/{no}",
}


def esc_html(s) -> str:
    return (str(s or "")
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


def update_snapshot(deals):
    """자바스크립트를 실행하지 않는 검색엔진(특히 네이버)도 딜 내용을 읽을 수 있도록,
    index.html의 <noscript> 안에 최근 딜 목록을 정적 HTML로 심어요.
    화면에 보이는 검색·필터·상세보기 같은 기능은 그대로 자바스크립트가 맡고,
    이 스냅샷은 크롤러가 raw HTML을 읽을 때만 의미가 있어요."""
    if not INDEX_HTML.exists():
        return
    html = INDEX_HTML.read_text(encoding="utf-8")
    if SNAPSHOT_START not in html or SNAPSHOT_END not in html:
        return  # 자리 표시 주석이 없으면 (아직 준비 전이면) 건드리지 않아요
    items = []
    for d in deals[:SNAPSHOT_MAX]:
        url = DEAL_URL.get(d.get("source"), DEAL_URL["ppomppu"])(d.get("no"))
        label = f'{d.get("name", "")} · {d.get("price") or "가격 확인"} · {d.get("shop", "")}'
        items.append(f'<li><a href="{esc_html(url)}">{esc_html(label)}</a></li>')
    block = (SNAPSHOT_START + "\n<h2>최근 핫딜</h2>\n<ul>\n"
             + "\n".join(items) + "\n</ul>\n" + SNAPSHOT_END)
    pattern = re.compile(re.escape(SNAPSHOT_START) + r".*?" + re.escape(SNAPSHOT_END), re.S)
    new_html, n = pattern.subn(lambda m: block, html, count=1)
    if n and new_html != html:
        INDEX_HTML.write_text(new_html, encoding="utf-8")


# ---------- 실행 ----------

def crawl_latest():
    found, errors = [], []
    for name, src in SOURCES.items():
        for i, url in enumerate(src["pages"]):
            try:
                got = src["parse"](get(url, src["encoding"]))
                found += got
                print(f"{name} {i + 1}페이지: 딜 {len(got)}개", flush=True)
            except Exception as e:  # 한 사이트가 실패해도 나머지는 계속해요
                errors.append(f"{name} {i + 1}: {e}")
            if i < len(src["pages"]) - 1:
                time.sleep(DELAY_SECONDS)
    return found, errors


def crawl_backfill(days: int):
    cutoff = datetime.now(KST) - timedelta(days=days)
    found, errors, fails = [], [], 0
    for page in range(1, BACKFILL_MAX_PAGES + 1):
        try:
            deals = parse_ppomppu(get(f"https://www.ppomppu.co.kr/zboard/zboard.php?id=ppomppu&page={page}", "cp949"))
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
        found, errors = crawl_backfill(int(args[1]) if len(args) > 1 else 31)
    else:
        found, errors = crawl_latest()

    if not found:
        print("가져온 딜이 없어요:", errors, file=sys.stderr)
        sys.exit(1)  # 기존 파일은 그대로 둬요

    save_archive(found)
    recent = save_recent()
    print(f"새로 읽은 딜 {len(found)}개 · 첫 화면 딜 {recent}개",
          "(일부 실패: " + "; ".join(errors[:5]) + ")" if errors else "")


if __name__ == "__main__":
    main()
