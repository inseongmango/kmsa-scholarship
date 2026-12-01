#!/usr/bin/env python3
"""의대협 장학 공고 수집기.

sources.yaml에 적힌 곳에서 장학 공고를 모아 docs/index.html(관리자용 한눈에 보기 페이지)과
docs/scholarships.csv를 만든다. 이전 실행 결과는 data/state.json에 쌓여서
처음 발견한 날짜(NEW 표시)와 이미 읽은 상세 정보가 유지된다.

사용법:  python crawler.py            # 수집 + 페이지 생성
         python crawler.py --report   # 수집 없이 페이지만 다시 생성
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from urllib import robotparser
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import requests
import yaml
from bs4 import BeautifulSoup

import extract as ex
from report import write_csv, write_html

ROOT = Path(__file__).resolve().parent
KST = dt.timezone(dt.timedelta(hours=9))
log = logging.getLogger("kmsa")


def today_kst() -> dt.date:
    return dt.datetime.now(KST).date()


# ====================================================================== 네트워크
class RobotsBlocked(Exception):
    pass


class Fetcher:
    """robots.txt를 지키고, 같은 사이트에는 간격을 두고 요청한다."""

    def __init__(self, user_agent: str, delay: float = 2.0, timeout: int = 25):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": user_agent, "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.5"})
        self.ua = user_agent
        self.delay = delay
        self.timeout = timeout
        self._robots: dict[str, robotparser.RobotFileParser] = {}
        self._last: dict[str, float] = {}
        self._cache: dict[str, requests.Response] = {}

    def _wait(self, host: str):
        gap = time.time() - self._last.get(host, 0)
        if gap < self.delay:
            time.sleep(self.delay - gap)
        self._last[host] = time.time()

    def allowed(self, url: str) -> bool:
        p = urlparse(url)
        base = f"{p.scheme}://{p.netloc}"
        rp = self._robots.get(base)
        if rp is None:
            rp = robotparser.RobotFileParser()
            try:
                self._wait(p.netloc)
                r = self.s.get(base + "/robots.txt", timeout=self.timeout)
                if r.status_code in (401, 403):
                    rp.disallow_all = True
                elif r.status_code >= 400:
                    rp.parse([])
                else:
                    rp.parse(r.text.splitlines())
            except requests.RequestException:
                rp.parse([])
            self._robots[base] = rp
        return rp.can_fetch(self.ua, url)

    def get(self, url: str, *, robots: bool = True, **kw) -> requests.Response:
        cacheable = not kw
        if cacheable and url in self._cache:
            return self._cache[url]
        r = self._get(url, robots=robots, **kw)
        if cacheable:
            self._cache[url] = r
        return r

    def _get(self, url: str, *, robots: bool = True, **kw) -> requests.Response:
        if robots and not self.allowed(url):
            raise RobotsBlocked(url)
        self._wait(urlparse(url).netloc)
        r = self.s.get(url, timeout=self.timeout, **kw)
        r.raise_for_status()
        if r.encoding is None or r.encoding.lower() in ("iso-8859-1", "ascii"):
            r.encoding = r.apparent_encoding
        return r


# ====================================================================== 유틸
def clean(s: str | None) -> str:
    return re.sub(r"\s+", " ", html.unescape(s or "").replace("\ufeff", "").replace("\u200b", "")).strip()


def canonical_url(url: str) -> str:
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query) if k.lower() not in ("layout", "page", "sca", "sfl", "stx", "sop", "spt", "search", "f_page", "pageindex")]
    return urlunparse((p.scheme, p.netloc.lower(), p.path, "", urlencode(q), ""))


def item_id(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


def title_ok(title: str, inc: list[str], exc: list[str]) -> bool:
    return any(k in title for k in inc) and not any(k in title for k in exc)


def page_text(html_text: str) -> str:
    soup = BeautifulSoup(html_text, "lxml")
    for t in soup(["script", "style", "noscript", "nav", "header", "footer", "form", "iframe"]):
        t.decompose()
    for sel in ("#gnb", "#lnb", ".gnb", ".lnb", "#header", "#footer", ".sitemap", ".quick"):
        for t in soup.select(sel):
            t.decompose()
    text = soup.get_text("\n")
    lines = [re.sub(r"[ \t ]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)[:20000]


# ====================================================================== 소스별 수집
def parse_rss(content: bytes, base_url: str) -> list[dict]:
    soup = BeautifulSoup(content, "xml")
    out = []
    for it in soup.find_all(["item", "entry"]):
        title = clean(it.title.get_text() if it.title else "")
        if title.endswith("}") and "{" not in title:  # K2Web RSS 제목 끝에 붙는 '}' 제거
            title = title[:-1].strip()
        link = ""
        if it.link:
            link = it.link.get("href") or it.link.get_text()
        link = urljoin(base_url, clean(link))
        date_tag = it.find(["pubDate", "published", "updated", "date"])
        desc_tag = it.find(["description", "summary", "content"])
        desc = page_text(desc_tag.get_text()) if desc_tag else ""
        if title and link:
            out.append({"title": title, "url": link, "posted": ex.parse_any_date(date_tag.get_text() if date_tag else ""), "desc": desc})
    return out


POSTED_RE = re.compile(r"(?<!\d)((?:20)?\d{2}[.\-/]\d{1,2}[.\-/]\d{1,2})(?!\d)")


HEADING_TAGS = ["h1", "h2", "h3", "h4", "h5", "strong", "b", "dt"]
TITLE_CLASS = re.compile(r"tit|subj|head", re.I)


def anchor_title(a) -> str:
    """링크 글자에서 제목만. 뉴스 목록처럼 링크 안에 제목·요약·날짜·분류가 함께 들어 있으면 제목 부분만 고른다."""
    if a.get("title") and len(clean(a["title"])) >= 4:
        return clean(a["title"])
    full = clean(a.get_text(" "))
    parts = [clean(x) for x in a.stripped_strings if clean(x)]
    if len(parts) <= 1:
        return full
    for h in [a.find(HEADING_TAGS), a.find(class_=TITLE_CLASS)]:
        if h is not None and len(clean(h.get_text(" "))) >= 4:
            return clean(h.get_text(" "))
    return parts[0] if len(parts[0]) >= 8 else full


def parse_html_list(text: str, base_url: str, link_pattern: str | None = None, keywords: list[str] | None = None) -> list[dict]:
    """게시판 목록에서 글 제목·링크·게시일을 뽑는다.

    link_pattern 이 주어지면 그 패턴에 맞는 링크를 글로 본다. 링크가 자바스크립트로 처리돼
    하나도 찾지 못하면(또는 패턴이 없으면) 표의 각 줄(tr/li) 글자에서 제목을 읽고,
    링크는 그 줄 안의 실제 주소나 게시판 목록 주소로 대신한다.
    """
    soup = BeautifulSoup(text, "lxml")
    for t in soup(["nav", "header", "footer", "script", "style"]):
        t.decompose()
    for t in soup.select("#gnb, #lnb, .gnb, .lnb, #header, #footer, .sitemap, .quick, .menu, #menu"):
        t.decompose()
    out, seen = [], set()
    if link_pattern:
        pat = re.compile(link_pattern)
        found = []
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if not pat.search(href):
                continue
            url = urljoin(base_url, href)
            title = anchor_title(a)
            title = re.sub(r"(\s+(새글|NEW|new|N|첨부파일|파일|댓글\s*\d+)|\s*\[\d+\])+\s*$", "", title)
            if len(title) < 4 or (title, url) in seen:
                continue
            seen.add((title, url))
            row = a.find_parent(["tr", "li", "dl"]) or a.parent
            m = POSTED_RE.search(row.get_text(" ") if row else "")
            posted = ex.parse_any_date(m.group(1)) if m else None
            found.append({"title": title, "url": url, "posted": posted, "desc": ""})
        # 글 번호 없이 여러 글이 같은 주소를 쓰면(자바스크립트로 여는 게시판) 제목으로 구분하고 목록 주소로 연결
        titles_per_url: dict[str, set] = {}
        for x in found:
            titles_per_url.setdefault(x["url"], set()).add(x["title"])
        for x in found:
            if len(titles_per_url[x["url"]]) > 1:
                x["url"], x["list_only"] = base_url, True
        if found:
            return found
        seen = set()

    # 줄 단위 읽기 (링크를 찾지 못한 경우). 날짜가 있는 줄만 게시글로 본다.
    def add_row(raw: str, node) -> None:
        if not (6 <= len(raw) <= 200):
            return
        m = POSTED_RE.search(raw)
        posted = ex.parse_any_date(m.group(1)) if m else None
        if not posted:  # 날짜가 없는 줄은 메뉴일 가능성이 커서 건너뛴다
            return
        title = POSTED_RE.sub(" ", raw)
        title = re.sub(r"^\s*(?:(?!(?:19|20)\d{2}\b)\d{1,5}|공지|NEW|N)\s+", "", title)  # 글 번호는 지우고 연도는 남긴다
        title = re.sub(r"\s+(조회수?\s*)?\d+\s*$", "", clean(title))
        if len(title) < 4 or title in seen:
            return
        seen.add(title)
        url = base_url
        links = [node] if node.name == "a" else node.find_all("a", href=True)
        for a in links:
            h = (a.get("href") or "").strip()
            if h and not h.startswith(("#", "javascript", "mailto")):
                url = urljoin(base_url, h)
                break
        out.append({"title": title, "url": url, "posted": posted, "desc": "", "list_only": url == base_url})

    for row in soup.find_all(["tr", "li"]):
        if not row.find(["tr", "li"]):  # 바깥 껍데기 줄은 건너뛴다
            add_row(clean(row.get_text(" ")), row)
    if not out:  # 표·목록이 아닌 카드형 게시판: 링크 글자(또는 바로 위 상자)에서 날짜를 찾는다
        for a in soup.find_all("a"):
            raw = clean(a.get_text(" "))
            if not POSTED_RE.search(raw) and a.parent is not None:
                raw = clean(a.parent.get_text(" "))
            add_row(raw, a)
    return out


def fetch_kosaf(f: Fetcher, src: dict, key: str, today: dt.date) -> list[dict]:
    """공공데이터포털 '한국장학재단_학자금지원정보(대학생)'. 매달 새 파일로 바뀌므로 가장 최신 경로를 찾아 쓴다."""
    oas = f.get("https://infuser.odcloud.kr/oas/docs?namespace=15028252/v1", robots=False).json()
    best, best_date = None, ""
    for path, spec in oas.get("paths", {}).items():
        summary = json.dumps(spec, ensure_ascii=False)
        dates = re.findall(r"20\d{6}", summary)
        d = max(dates) if dates else ""
        if d >= best_date:
            best, best_date = path, d
    if not best:
        raise RuntimeError("API 경로를 찾지 못함")
    rows, page = [], 1
    while True:
        r = f.get(
            "https://api.odcloud.kr/api" + best,
            robots=False,
            params={"page": page, "perPage": 500, "returnType": "JSON", "serviceKey": key},
        ).json()
        data = r.get("data") or []
        rows += data
        if not data or len(rows) >= int(r.get("totalCount") or 0) or page > 20:
            break
        page += 1

    out = []
    for row in rows:
        item = kosaf_row(row, today)
        if item:
            out.append(item)
    return out


# 장학금이 아닌 지원사업(대출·근로·멘토링 활동비 등)
KOSAF_SKIP_RE = re.compile(r"대출|대부|연체|신용회복|근로|멘토링|캠프|워킹\s*홀리데이|생계\s*지원|연구\s*지원금|연구비|활동\s*(시급|지원금|비)")
FIELDS_RE = re.compile(r"(공학|교육|사회|예체능|의약|인문|자연)계열")
REGION_DETAIL_RE = re.compile(r"거주|출신|소재|연고|주민|전입|관내|도내|시내|군내|구내")
GOV_ORG_RE = re.compile(r"(시청|군청|구청|도청|교육청)$")


def kosaf_row(row: dict, today: dt.date) -> dict | None:
    """공공데이터 한 줄을 공고 하나로 바꾼다. 게시판에 올릴 대상이 아니면 None."""
    def g(*keys):
        for k in keys:
            v = clean(str(row.get(k) or "")).replace("○", " · ").strip(" ·")  # 원본의 ○ 구분자를 읽기 쉽게
            if v and v not in ("-", "해당없음", "없음"):
                return v
        return ""

    start, end = ex.parse_any_date(g("모집시작일")), ex.parse_any_date(g("모집종료일"))
    if end and end < today:
        return None
    if not end and (not start or start < today - dt.timedelta(days=90)):
        return None
    name, org = g("상품명"), g("운영기관명")
    kind = " ".join((g("상품구분"), g("학자금유형구분", "학자금 지원 유형", "학자금지원유형")))
    amount_raw = g("지원내역 상세내용")
    # 교내 장학금, 장학금이 아닌 지원사업은 제외
    if re.search(r"대학|학교", g("운영기관구분")) or ex.UNIV_RE.search(name):
        return None
    if KOSAF_SKIP_RE.search(f"{name} {kind}") or re.search(r"시급|활동\s*지원금", amount_raw):
        return None

    dept, quals = g("학과구분"), " ".join((g("특정자격 상세내용"), g("자격제한 상세내용")))
    fields = set(FIELDS_RE.findall(dept))
    if ex.is_med_related(name, quals) or fields == {"의약"}:
        scope = "med"
    elif re.search(r"간호", f"{name} {org}"):
        scope = "other"
    elif re.search(r"전문대", g("대학구분")) and not re.search(r"4년|일반|제한|전체|무관", g("대학구분")):
        scope = "other"
    elif fields and "의약" not in fields:
        scope = "other"
    elif "특정" in dept and not fields:
        scope = "other"
    else:
        scope = "open"

    region_txt = g("지역거주여부 상세내용")
    region = bool(
        (region_txt and REGION_DETAIL_RE.search(region_txt))
        or "지역" in kind
        or GOV_ORG_RE.search(org)
    )
    dept_txt = "의약계열" if scope == "med" and fields == {"의약"} else ("전공 무관" if scope == "open" else "")
    target = " / ".join(x for x in (
        dept_txt,
        ex._short(region_txt, 40) if region and region_txt else ("지역 제한" if region else ""),
        ex._short(g("특정자격 상세내용"), 50),
    ) if x)

    url = g("홈페이지 주소")
    if url and not url.startswith("http"):
        url = "http://" + url
    url = re.sub(r"\.do(?=[A-Za-z]\w*=)", ".do?", url)  # 원본 데이터의 '?' 빠진 주소 보정
    return {
        "id": item_id("kosaf", org, name, g("모집시작일")),
        "title": name,
        "url": url or "https://www.data.go.kr/data/15028252/fileData.do",
        "posted": start,
        "org": org,
        "apply_start": start.isoformat() if start else "",
        "apply_end": end.isoformat() if end else "",
        "target": ex._short(target, 90),
        "amount": ex._short(amount_raw, 70),
        "scope": scope,
        "med": scope == "med",
        "region": region,
        "special": bool(ex.SPECIAL_RE.search(f"{name} {g('특정자격 상세내용')}")),
        "detail_done": True,
    }


# 네이버 검색 API는 2026년 7월부터 새 키를 네이버 클라우드 플랫폼의 NAVER API HUB에서만 발급한다.
# 기본은 HUB 방식이고, 예전 개발자센터 키(2027년 6월까지 사용 가능)를 쓰면 NAVER_API=developers 로 바꾼다.
NAVER_ENDPOINTS = {
    "hub": ("https://naverapihub.apigw.ntruss.com/search/v1/news", "X-NCP-APIGW-API-KEY-ID", "X-NCP-APIGW-API-KEY"),
    "developers": ("https://openapi.naver.com/v1/search/news.json", "X-Naver-Client-Id", "X-Naver-Client-Secret"),
}


def fetch_naver(f: Fetcher, src: dict, cid: str, secret: str) -> list[dict]:
    url_, id_h, key_h = NAVER_ENDPOINTS.get(os.environ.get("NAVER_API", "hub").strip().lower() or "hub", NAVER_ENDPOINTS["hub"])
    out, seen = [], set()
    for q in src.get("queries", []):
        r = f.get(
            url_,
            robots=False,
            params={"query": q, "display": min(int(src.get("display", 50)), 100), "sort": "date", "start": 1},
            headers={id_h: cid, key_h: secret},
        ).json()
        for it in r.get("items", []):
            url = it.get("originallink") or it.get("link")
            if not url or url in seen:
                continue
            seen.add(url)
            strip = lambda s: clean(re.sub(r"<[^>]+>", "", s or ""))  # noqa: E731
            out.append({"title": strip(it.get("title")), "url": url, "posted": ex.parse_any_date(it.get("pubDate")), "desc": strip(it.get("description"))})
    return out


# ====================================================================== 메인
STATE_VERSION = 2  # 분류 규칙이 바뀌면 올려서 이전 수집 결과를 한 번 비운다


def load_state(path: Path) -> dict:
    if path.exists():
        st = json.loads(path.read_text(encoding="utf-8"))
        if st.get("version") == STATE_VERSION:
            return st
    return {"version": STATE_VERSION, "items": {}, "sources": {}}


BOARD_KINDS = ("scholarship", "academic", "career")


def match_tags(text: str, tags: dict) -> list[str]:
    return [name for name, kws in (tags or {}).items() if any(k.lower() in text.lower() for k in kws)]


def run(cfg: dict, state: dict, today: dt.date, board: str = "scholarship", fetcher: "Fetcher | None" = None) -> None:
    """한 게시판(장학/학술/진로)의 수집을 실행한다. cfg 는 그 게시판의 settings 와 sources."""
    st = cfg.get("settings", {})
    scholarship = board == "scholarship"
    inc, exc = st.get("include_keywords", ["장학"]), st.get("exclude_keywords", [])
    tags_cfg = st.get("tags", {})
    max_age = dt.timedelta(days=int(st.get("max_post_age_days", 120)))
    detail_budget = int(st.get("max_detail_fetch_per_run", 80))
    llm_key, llm_model = os.environ.get("ANTHROPIC_API_KEY"), os.environ.get("LLM_MODEL", "claude-haiku-5-5")
    llm_budget = int(st.get("max_llm_calls_per_run", 40)) if (llm_key and scholarship) else 0

    f = fetcher or Fetcher(st.get("user_agent", "KMSA-ScholarshipBot/1.0"), float(st.get("request_delay_seconds", 2)))
    items: dict = state["items"]
    now = dt.datetime.now(KST).strftime("%Y-%m-%d %H:%M")

    for src in cfg.get("sources", []):
        if not src.get("enabled", True):
            continue
        name, typ = src["name"], src["type"]
        src_inc = src.get("include_keywords", inc)
        src_exc = list(exc) + list(src.get("exclude_keywords", []))
        also = src.get("also_require", [])  # 제목에 이 단어 중 하나도 있어야 함 (뉴스처럼 범위가 넓은 출처용)
        health = state["sources"].setdefault(name, {})
        health.update({"type": typ, "last_run": now})
        try:
            if typ == "kosaf_api":
                key = os.environ.get("DATA_GO_KR_KEY")
                if not key:
                    raise RuntimeError("DATA_GO_KR_KEY가 설정되지 않아 건너뜀")
                raw = fetch_kosaf(f, src, key, today)
            elif typ == "naver_news":
                cid, sec = os.environ.get("NAVER_CLIENT_ID"), os.environ.get("NAVER_CLIENT_SECRET")
                if not (cid and sec):
                    raise RuntimeError("NAVER_CLIENT_ID / NAVER_CLIENT_SECRET이 없어 건너뜀")
                raw = fetch_naver(f, src, cid, sec)
            elif typ == "rss":
                raw = parse_rss(f.get(src["url"]).content, src["url"])
            elif typ == "html_list":
                raw = parse_html_list(f.get(src["url"]).text, src["url"], src.get("link_pattern"), src_inc)
            else:
                raise RuntimeError(f"알 수 없는 type: {typ}")
        except RobotsBlocked:
            health.update({"status": "robots 차단", "error": "사이트가 수집을 허용하지 않음(robots.txt)", "count": 0})
            log.warning("[%s/%s] robots.txt 차단", board, name)
            continue
        except Exception as e:  # noqa: BLE001 - 한 곳이 실패해도 나머지는 계속
            health.update({"status": "실패", "error": str(e)[:200], "count": 0})
            log.warning("[%s/%s] 실패: %s", board, name, e)
            continue

        if typ == "kosaf_api":
            # 공공데이터는 매번 전체 목록을 주므로, 이번에 빠진 항목(필터에 걸렸거나 삭제된 것)은 지운다
            current = {r["id"] for r in raw}
            for iid in [k for k, v in items.items() if v.get("source") == name and k not in current]:
                del items[iid]

        kept = 0
        for r in raw:
            if typ != "kosaf_api" and not title_ok(r["title"], src_inc, src_exc):
                continue
            if also and not any(k in r["title"] for k in also):
                continue
            posted = r.get("posted")
            if posted and typ != "kosaf_api" and posted < today - max_age:
                continue
            iid = r.get("id") or (item_id(name, r["title"]) if r.get("list_only") else item_id(canonical_url(r["url"])))
            it = items.get(iid)
            if it is None:
                it = items[iid] = {
                    "id": iid, "title": r["title"], "url": r["url"], "source": name, "source_type": typ,
                    "posted": posted.isoformat() if posted else "", "first_seen": today.isoformat(),
                    "org": "", "apply_start": "", "apply_end": "", "target": "", "amount": "", "med": False, "scope": "", "region": False, "special": False,
                    "detail_done": False, "llm_done": False,
                }
                if not scholarship:
                    it.update({"event_start": "", "event_end": "", "tags": []})
            it["last_seen"] = today.isoformat()
            it["title"] = r["title"]
            if scholarship and typ != "kosaf_api":
                # 제목에 마감일이 있으면 매번 다시 본다 (마감 연장으로 제목이 바뀌는 경우가 많다)
                te = ex.title_deadline(r["title"], posted or today)
                if te:
                    it["apply_end"] = te.isoformat()
                    if it.get("apply_start") and it["apply_start"] > it["apply_end"]:
                        it["apply_start"] = ""
            for k in ("org", "apply_start", "apply_end", "target", "amount", "med", "scope", "region", "special", "detail_done"):
                if k in r:
                    it[k] = r[k]
            if not scholarship:
                it["tags"] = match_tags(r["title"], tags_cfg)  # 분류는 제목만 보고 붙인다 (요약문의 단어는 엉뚱한 분류를 만든다)
                it["news"] = bool(src.get("news"))
            kept += 1

            # 상세 페이지에서 날짜·대상 등을 뽑기 (처음 한 번만)
            if not it.get("detail_done"):
                ref = posted or today
                text = r.get("desc", "")
                if typ in ("rss", "html_list") and src.get("fetch_detail", True) and not r.get("list_only") and detail_budget > 0:
                    detail_budget -= 1
                    try:
                        text = page_text(f.get(r["url"]).text) or text
                        it["detail_done"] = True
                    except RobotsBlocked:
                        it["detail_done"] = True
                    except Exception as e:  # noqa: BLE001
                        log.info("상세 페이지 실패 %s: %s", r["url"], e)
                else:
                    it["detail_done"] = True
                if scholarship:
                    found = ex.extract_all(r["title"], text, ref)
                elif board == "academic":
                    es, ee = ex.extract_event(r["title"], text, ref)
                    a_s, a_e = ex.extract_period(text, ref, "") if text else (None, None)
                    found = {"event_start": es.isoformat() if es else "", "event_end": ee.isoformat() if ee else "",
                             "apply_start": a_s.isoformat() if a_s else "", "apply_end": a_e.isoformat() if a_e else "",
                             "target": ex.extract_line(text, ex.TARGET_KEY, 90), "org": ex.extract_org(r["title"], text)}
                    # 신청 마감이 행사일과 같거나 늦으면 행사 기간을 잘못 읽은 것으로 보고 버린다
                    if found["apply_end"] and found["event_start"] and found["apply_end"] >= found["event_start"] and found["apply_start"] == found["event_start"]:
                        found["apply_start"] = found["apply_end"] = ""
                else:
                    found = {}
                for k, v in found.items():
                    if v and not it.get(k):
                        it[k] = v
                if typ in ("html_list", "rss") and not it.get("org"):
                    it["org"] = re.sub(r"^\(재\)|\(.*?\)$", "", name).strip()
                if llm_budget > 0 and text and not it.get("llm_done"):
                    llm_budget -= 1
                    res = ex.llm_extract(r["title"], text, ref, llm_key, llm_model)
                    if res:
                        it["llm_done"] = True
                        for k, v in res.items():
                            if v or k == "med":
                                it[k] = v  # LLM 판단(scope)이 규칙보다 우선
        if typ in ("rss", "html_list") and not raw:
            health.update({"status": "확인 필요", "error": "게시글을 하나도 읽지 못함. 사이트 구조가 바뀌었거나 자바스크립트로만 열리는 게시판일 수 있음", "count": 0})
            log.warning("[%s/%s] 게시글 0건 - 구조 확인 필요", board, name)
            continue
        health.update({"status": "정상" if kept else "새 공고 없음", "error": "", "count": kept, "read": len(raw), "last_ok": now})
        log.info("[%s/%s] %d건", board, name, kept)

    # 오래된 항목 정리
    keep_closed = dt.timedelta(days=int(st.get("keep_closed_days", 60)))
    for iid in list(items):
        it = items[iid]
        last = ex.parse_any_date(it.get("last_seen")) or today
        if board == "career":
            seen = ex.parse_any_date(it.get("posted")) or ex.parse_any_date(it.get("first_seen")) or today
            if seen < today - max_age:
                del items[iid]
            continue
        end = ex.parse_any_date(it.get("event_end") or it.get("event_start") or it.get("apply_end")) if board == "academic" \
            else ex.parse_any_date(it.get("apply_end"))
        if (end and end < today - keep_closed) or (not end and last < today - max_age):
            del items[iid]
    state["generated"] = now


def board_configs(cfg: dict) -> dict:
    """sources.yaml 을 게시판별 설정으로 나눈다. 맨 위 settings/sources 는 장학금 게시판."""
    base = dict(cfg.get("settings", {}))
    out = {"scholarship": {"settings": base, "sources": cfg.get("sources", []), "meta": cfg.get("scholarship", {})}}
    for key, b in (cfg.get("boards") or {}).items():
        if key not in BOARD_KINDS or not b.get("enabled", True):
            continue
        st = {k: v for k, v in base.items() if k not in ("include_keywords", "exclude_keywords")}
        st.update({k: v for k, v in b.items() if k not in ("sources", "title", "description", "enabled")})
        out[key] = {"settings": st, "sources": b.get("sources", []), "meta": {"title": b.get("title"), "description": b.get("description")}}
    return out


BOARD_SCHEMA = 2
OUTPUT_NAMES = {"scholarship": ("index.html", "scholarships.csv", "state.json"),
                "academic": ("academic.html", "academic.csv", "state_academic.json"),
                "career": ("career.html", "career.csv", "state_career.json")}


def main():
    ap = argparse.ArgumentParser(description="의대협 공고 수집기 (장학금·학술활동·진로교육)")
    ap.add_argument("--config", default=str(ROOT / "sources.yaml"))
    ap.add_argument("--data", default=str(ROOT / "data"))
    ap.add_argument("--out", default=str(ROOT / "docs"))
    ap.add_argument("--report", action="store_true", help="수집 없이 페이지만 다시 만들기")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    cfg = yaml.safe_load(Path(a.config).read_text(encoding="utf-8"))
    boards = board_configs(cfg)
    st = cfg.get("settings", {})
    fetcher = Fetcher(st.get("user_agent", "KMSA-ScholarshipBot/1.0"), float(st.get("request_delay_seconds", 2)))
    data_dir, out = Path(a.data), Path(a.out)
    data_dir.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    nav = [(k, (boards[k]["meta"].get("title") or DEFAULT_TITLES[k]), OUTPUT_NAMES[k][0]) for k in BOARD_KINDS if k in boards]
    today = today_kst()
    for key, bcfg in boards.items():
        html_name, csv_name, state_name = OUTPUT_NAMES[key]
        state_path = data_dir / state_name
        state = load_state(state_path)
        if key != "scholarship" and state.get("schema") != BOARD_SCHEMA:
            state = {"version": STATE_VERSION, "items": {}, "sources": {}, "schema": BOARD_SCHEMA}  # 수집 규칙이 크게 바뀌면 한 번 새로 모은다
        if not a.report:
            run(bcfg, state, today, board=key, fetcher=fetcher)
            state_path.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        meta = {"key": key, "title": bcfg["meta"].get("title") or DEFAULT_TITLES[key],
                "description": bcfg["meta"].get("description") or DEFAULT_DESCRIPTIONS[key], "nav": nav}
        write_html(state, out / html_name, meta)
        write_csv(state, out / csv_name, key)
        log.info("완료: [%s] %d건 → %s", key, len(state["items"]), out / html_name)


DEFAULT_TITLES = {"scholarship": "장학금 안내", "academic": "학술활동", "career": "진로·교육정보"}
DEFAULT_DESCRIPTIONS = {
    "scholarship": "대학과 상관없이 의대생이 지원할 수 있는 장학금",
    "academic": "의대생이 참가할 수 있는 학회·학술대회·세미나·워크숍",
    "career": "의사 국가시험, 수련·전공의, 의학교육 제도, 진로·전공 선택 소식",
}


if __name__ == "__main__":
    sys.exit(main())
