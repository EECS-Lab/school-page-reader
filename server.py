"""학교 공식 사이트 읽기 MCP 서버.

도구는 하나다. 주소가 대학 공식 도메인(.ac.kr, .edu)일 때만 그 웹 페이지의 글을 읽어 돌려준다.
다른 주소, 사설망 주소, 웹 페이지가 아닌 파일은 읽지 않는다. 받은 내용은 저장하지 않는다.
"""
import asyncio
import ipaddress
import os
import re
import socket
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup
from markdownify import markdownify
from mcp.server.fastmcp import FastMCP

ALLOWED_SUFFIXES = (".ac.kr", ".edu")
MAX_BYTES = 2_000_000
MAX_CHARS = 50_000
MAX_REDIRECTS = 3
TIMEOUT = 15.0
UA = "Mozilla/5.0 (compatible; school-page-reader/1.0)"

kwargs = {}
try:  # 플랫폼의 도메인으로 들어오는 요청을 받도록 Host 검사를 끈다 (SDK 버전에 따라 없을 수 있음)
    from mcp.server.transport_security import TransportSecuritySettings

    kwargs["transport_security"] = TransportSecuritySettings(enable_dns_rebinding_protection=False)
except Exception:  # pragma: no cover
    pass

mcp = FastMCP(
    "school-page-reader",
    host="0.0.0.0",
    port=int(os.environ.get("MCP_PORT", "8000")),
    stateless_http=True,
    **kwargs,
)


async def check_url(url: str) -> str | None:
    """읽어도 되는 주소면 None, 아니면 거절 사유."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return "http 또는 https 주소만 읽습니다."
    host = (parts.hostname or "").lower().rstrip(".")
    if not host.endswith(ALLOWED_SUFFIXES):
        return "대학 공식 도메인(.ac.kr, .edu)의 주소만 읽습니다."
    if parts.port not in (None, 80, 443):
        return "기본 포트(80, 443)의 주소만 읽습니다."
    if parts.username or parts.password:
        return "계정 정보가 든 주소는 읽지 않습니다."
    try:
        # 이름 풀이는 오래 걸릴 수 있어 따로 돌린다(다른 요청을 막지 않게).
        infos = await asyncio.wait_for(asyncio.to_thread(socket.getaddrinfo, host, None), timeout=8)
    except (OSError, asyncio.TimeoutError):
        return "주소를 찾을 수 없습니다."
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            return "공개 인터넷 주소가 아니어서 읽지 않습니다."
    return None


MERGED_UP = " (위 칸과 합쳐진 칸)"
MERGED_LEFT = " (왼쪽 칸과 합쳐진 칸)"


def expand_tables(soup: BeautifulSoup) -> None:
    """합쳐진 칸(colspan, rowspan)을 풀어 모든 줄의 칸 수를 맞춘다. 머리 칸의 글은 풀린 칸마다 되풀이한다."""
    for table in soup.find_all("table"):
        if table.find("table"):
            continue
        rows = table.find_all("tr")
        grid: list[list[str]] = []
        carry: dict[int, tuple[int, str]] = {}  # 열 번호 -> (남은 줄 수, 글)
        for tr in rows:
            line: list[str] = []
            col = 0
            for cell in tr.find_all(["th", "td"], recursive=False):
                while col in carry:
                    left, text = carry[col]
                    line.append(text)
                    if left <= 1:
                        del carry[col]
                    else:
                        carry[col] = (left - 1, text)
                    col += 1
                text = " ".join(cell.get_text(" ", strip=True).split()).replace("|", "/")
                try:
                    cs = max(1, min(int(cell.get("colspan", 1)), 30))
                    rs = max(1, min(int(cell.get("rowspan", 1)), 60))
                except ValueError:
                    cs, rs = 1, 1
                # 값이 든 칸(td, 숫자 있음)이 합쳐져 있으면 되풀이한 칸에 표시를 붙인다.
                # 표시가 없으면 "두 줄을 합쳐 36학점"을 "줄마다 36학점"으로 잘못 읽게 된다.
                mark = cell.name == "td" and any(ch.isdigit() for ch in text)
                for i in range(cs):
                    line.append(text + MERGED_LEFT if mark and i > 0 else text)
                    if rs > 1:
                        carry[col] = (rs - 1, text + MERGED_UP if mark else text)
                    col += 1
            while col in carry:
                left, text = carry[col]
                line.append(text)
                if left <= 1:
                    del carry[col]
                else:
                    carry[col] = (left - 1, text)
                col += 1
            if line:
                grid.append(line)
        if not grid:
            continue
        width = max(len(r) for r in grid)
        new = soup.new_tag("table")
        for i, r in enumerate(grid):
            tr = soup.new_tag("tr")
            for text in r + [""] * (width - len(r)):
                td = soup.new_tag("th" if i == 0 else "td")
                td.string = text
                tr.append(td)
            new.append(tr)
        table.replace_with(new)


def script_redirect(html: str) -> str | None:
    """글 없이 스크립트나 meta refresh로 다른 주소로 넘기는 페이지면 그 주소(글자로 적힌 것만)를 돌려준다."""
    m = re.search(r"""<meta[^>]+http-equiv=["']?refresh["']?[^>]*url=([^"'>\s]+)""", html, re.I)
    if m:
        return m.group(1)
    m = re.search(r"""location(?:\.href)?\s*=\s*["']([^"']+)["']""", html) or re.search(
        r"""location\.(?:replace|assign)\(\s*["']([^"']+)["']""", html
    )
    return m.group(1) if m else None


BOILER = re.compile(
    r"(^|[-_ ])(gnb|lnb|snb|nav|navi|navigation|menu|footer|header|sitemap|quick|skip|breadcrumb|location|util|family|banner|popup|aside|side)([-_ ]|\d|$)",
    re.I,
)
LINK_WORDS = (
    "졸업", "이수", "학사", "학부", "교육과정", "교과", "규정", "요건", "수강", "전공",
    "graduat", "requirement", "curricul", "degree", "academic", "undergrad",
)
PART_CHARS = 5600  # 플랫폼이 도구 결과를 6,000자에서 자르므로 한 번에 돌려주는 글을 그 안에 맞춘다
LINK_CHARS = 1400


def site_of(host: str) -> str:
    labels = host.lower().rstrip(".").split(".")
    return ".".join(labels[-3:] if host.endswith(".ac.kr") else labels[-2:])


def clean_lines(text: str) -> str:
    out, blank = [], False
    for ln in (ln.rstrip() for ln in text.splitlines()):
        if ln.strip():
            out.append(ln)
            blank = False
        elif not blank:
            out.append("")
            blank = True
    return "\n".join(out).strip()


def holds_content(el) -> bool:
    """이름만 보면 메뉴·배너 같지만 실제로는 본문을 담은 영역인가. 표가 있거나 링크가 아닌 글이 길면 본문으로 본다."""
    for table in el.find_all("table"):
        if len(table.find_all("tr")) >= 2 and len(table.get_text(" ", strip=True)) >= 40:
            return True
    text = len(el.get_text(" ", strip=True))
    linked = sum(len(a.get_text(" ", strip=True)) for a in el.find_all("a"))
    return text - linked >= 500 and linked < 0.5 * text


def parse(html: str, base: str, strip: bool = True) -> tuple[str, str, list[tuple[str, str]], int]:
    """(제목, 본문 마크다운, 링크 목록, 페이지 전체 글 길이). strip이면 메뉴·머리·바닥 영역을 본문에서 뺀다."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "form", "img"]):
        tag.decompose()
    title = soup.title.get_text(strip=True) if soup.title else ""
    body = soup.body or soup
    total = len(body.get_text(" ", strip=True))
    removable = []
    if strip:
        for el in body.find_all(True):
            if el.name in ("html", "body", "main"):
                continue
            marks = " ".join([el.get("id") or ""] + (el.get("class") or []))
            semantic = el.name in ("header", "nav", "footer", "aside")
            if semantic or (marks.strip() and BOILER.search(marks)):
                if len(el.get_text(" ", strip=True)) < 0.6 * total and (semantic or not holds_content(el)):
                    removable.append(el)
        for el in removable:
            for a in el.find_all("a"):
                a["data-menu"] = "1"
    site = site_of(urlsplit(base).hostname or "")
    first, rest, seen = [], [], set()
    for a in body.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("javascript:", "mailto:", "tel:", "#")):
            continue
        full = urljoin(base, href).split("#")[0]
        name = " ".join(a.get_text(" ", strip=True).split())[:40]
        host = (urlsplit(full).hostname or "").lower()
        if not name or full in seen or not (host == site or host.endswith("." + site)):
            continue
        seen.add(full)
        if any(w in name.lower() for w in LINK_WORDS):
            first.append((name, full))
        elif not a.has_attr("data-menu"):
            rest.append((name, full))
    for el in removable:
        if not getattr(el, "decomposed", False):
            el.decompose()
    expand_tables(soup)
    text = clean_lines(markdownify(str(body), heading_style="ATX", strip=["a"]))
    if strip and len(text) < 200 and total > 600:  # 본문까지 지워진 경우에는 지우지 않고 다시 만든다
        return parse(html, base, strip=False)
    return title, text, first + rest, total


def link_section(links: list[tuple[str, str]]) -> str:
    if not links:
        return ""
    lines, used = [], 0
    for name, url in links:
        ln = f"- {name} — {url}"
        if used + len(ln) + 1 > LINK_CHARS:
            break
        lines.append(ln)
        used += len(ln) + 1
    more = f" (모두 {len(links)}개 가운데 앞의 {len(lines)}개)" if len(lines) < len(links) else ""
    return f"\n\n## 이 페이지의 링크{more}\n" + "\n".join(lines)


def split_parts(text: str, first_budget: int, budget: int) -> list[str]:
    """글을 줄 단위로 나눈다. 표 가운데서 나뉘면 다음 조각 앞에 그 표의 머리 줄을 다시 붙인다."""
    lines: list[str] = []
    for ln in text.split("\n"):
        while len(ln) > 1500:
            lines.append(ln[:1500])
            ln = ln[1500:]
        lines.append(ln)
    parts, cur, size = [], [], 0
    head: list[str] = []
    in_table = 0  # 지금 표의 몇 번째 줄인지
    limit = max(first_budget, 800)
    for ln in lines:
        if ln.startswith("|"):
            in_table += 1
            if in_table == 1:
                head = [ln]
            elif in_table == 2 and set(ln) <= set("|-: "):
                head.append(ln)
        else:
            in_table, head = 0, []
        if size + len(ln) + 1 > limit and cur:
            parts.append("\n".join(cur).strip())
            limit = budget
            cur, size = [], 0
            if in_table > len(head) and len(head) == 2:
                cur = list(head)
                size = sum(len(h) + 1 for h in cur)
        cur.append(ln)
        size += len(ln) + 1
    if cur:
        parts.append("\n".join(cur).strip())
    return [p for p in parts if p] or [""]


@mcp.tool()
async def read_school_page(url: str, part: int = 1) -> str:
    """대학 공식 사이트의 웹 페이지 한 장을 읽어 본문 글과 링크 목록을 돌려준다.

    졸업요건, 학사 안내, 교육과정처럼 학교가 공개한 페이지를 읽을 때 쓴다.
    주소는 대학 공식 도메인(.ac.kr 또는 .edu)이어야 하고, 그 밖의 주소는 읽지 않고 거절 사유를 돌려준다.
    PDF, HWP 같은 파일은 읽지 못한다. 한 번에 주소 하나만 읽는다.
    본문이 길면 여러 쪽으로 나누어 준다. 결과 첫머리의 "쪽: 1/3"은 3쪽 가운데 1쪽이라는 뜻이고,
    다음 쪽은 같은 주소에 part=2, part=3을 넣어 읽는다. 링크 목록은 1쪽에만 있다.
    표에서 "(위 칸과 합쳐진 칸)", "(왼쪽 칸과 합쳐진 칸)"이 붙은 값은 따로 있는 값이 아니다.
    원래 표에서 위(왼쪽) 칸과 한 칸으로 합쳐져 한 번만 적힌 값을 줄마다 되풀이해 보여 준 것이다.

    Args:
        url: 읽을 페이지의 전체 주소. 예: https://www.example.ac.kr/haksa/graduation
        part: 읽을 쪽 번호. 처음에는 1.
    """
    current = url.strip()
    retried = False
    async with httpx.AsyncClient(follow_redirects=False, timeout=TIMEOUT, headers={"User-Agent": UA}) as client:
        for _ in range(MAX_REDIRECTS + 2):
            reason = await check_url(current)
            if reason:
                return f"읽지 못함: {reason} (주소: {current})"
            try:
                async with client.stream("GET", current) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                        current = urljoin(current, resp.headers["location"])
                        continue
                    if resp.status_code >= 400:
                        return f"읽지 못함: 사이트가 {resp.status_code} 응답을 돌려주었습니다. (주소: {current})"
                    ctype = resp.headers.get("content-type", "").lower()
                    if "html" not in ctype and "text/plain" not in ctype:
                        return f"읽지 못함: 웹 페이지가 아닌 파일입니다({ctype or '형식 모름'}). 파일은 직접 첨부해 주세요. (주소: {current})"
                    chunks, size = [], 0
                    async for chunk in resp.aiter_bytes():
                        size += len(chunk)
                        if size > MAX_BYTES:
                            break
                        chunks.append(chunk)
                    raw = b"".join(chunks)
                    encoding = resp.charset_encoding or "utf-8"
            except httpx.HTTPError as exc:
                if not retried:  # 일시적인 연결 끊김은 한 번만 다시 시도한다
                    retried = True
                    await asyncio.sleep(1)
                    continue
                return f"읽지 못함: 사이트에 연결하지 못했습니다({type(exc).__name__}). (주소: {current})"
            try:
                html = raw.decode(encoding, errors="replace")
            except LookupError:
                html = raw.decode("utf-8", errors="replace")
            if "�" in html[:3000] and encoding.lower().replace("-", "") == "utf8":
                html = raw.decode("euc-kr", errors="replace")
            if "html" in ctype:
                title, text, links, total = parse(html, current)
                if total < 300:
                    target = script_redirect(html)
                    nxt = urljoin(current, target) if target else None
                    if nxt and nxt.rstrip("/") != current.rstrip("/"):
                        current = nxt
                        continue
                    if "location" in html:
                        return f"읽지 못함: 이 주소는 스크립트로 다른 화면에 넘어갑니다. 브라우저에서 열린 뒤의 주소를 넣어 주세요. (주소: {current})"
            else:
                title, text, links = "", html.strip(), []
            if not text.strip() and not links:
                return f"읽지 못함: 페이지에 글이 없습니다. (주소: {current})"
            text = text[:MAX_CHARS]
            tail = link_section(links)
            head_len = len(current) + len(title) + 80
            parts = split_parts(text, PART_CHARS - head_len - len(tail), PART_CHARS - head_len)
            n = len(parts)
            if part < 1 or part > n:
                return f"읽지 못함: 이 페이지는 {n}쪽까지 있습니다. (주소: {current})"
            page = f"쪽: {part}/{n}" + (f" (다음 쪽은 같은 주소에 part={part + 1})" if part < n else "")
            head = f"읽은 주소: {current}\n" + (f"제목: {title}\n" if title else "") + page
            return f"{head}\n\n## 본문\n{parts[part - 1]}" + (tail if part == 1 else "")
    return f"읽지 못함: 주소가 너무 여러 번 다른 곳으로 넘어갑니다. (주소: {url})"


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
