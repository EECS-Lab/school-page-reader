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


def check_url(url: str) -> str | None:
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
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return "주소를 찾을 수 없습니다."
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            return "공개 인터넷 주소가 아니어서 읽지 않습니다."
    return None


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
                for _ in range(cs):
                    line.append(text)
                    if rs > 1:
                        carry[col] = (rs - 1, text)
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


def to_markdown(html: str, base: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "form", "img"]):
        tag.decompose()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("javascript:", "mailto:", "tel:", "#")):
            a.unwrap()
        else:
            a["href"] = urljoin(base, href)
            if a.has_attr("title"):
                del a["title"]
    expand_tables(soup)
    title = soup.title.get_text(strip=True) if soup.title else ""
    body = soup.body or soup
    text = markdownify(str(body), heading_style="ATX")
    lines = [ln.rstrip() for ln in text.splitlines()]
    out, blank = [], False
    for ln in lines:
        if ln.strip():
            out.append(ln)
            blank = False
        elif not blank:
            out.append("")
            blank = True
    text = "\n".join(out).strip()
    return (f"# {title}\n\n" if title else "") + text


@mcp.tool()
async def read_school_page(url: str) -> str:
    """대학 공식 사이트의 웹 페이지 한 장을 읽어 글과 링크를 마크다운으로 돌려준다.

    졸업요건, 학사 안내, 교육과정처럼 학교가 공개한 페이지를 읽을 때 쓴다.
    주소는 대학 공식 도메인(.ac.kr 또는 .edu)이어야 하고, 그 밖의 주소는 읽지 않고 거절 사유를 돌려준다.
    PDF, HWP 같은 파일은 읽지 못한다. 한 번에 주소 하나만 읽는다.

    Args:
        url: 읽을 페이지의 전체 주소. 예: https://www.example.ac.kr/haksa/graduation
    """
    current = url.strip()
    retried = False
    async with httpx.AsyncClient(follow_redirects=False, timeout=TIMEOUT, headers={"User-Agent": UA}) as client:
        for _ in range(MAX_REDIRECTS + 2):
            reason = check_url(current)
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
            text = to_markdown(html, current) if "html" in ctype else html
            if "html" in ctype and len(text) < 300:
                target = script_redirect(html)
                nxt = urljoin(current, target) if target else None
                if nxt and nxt.rstrip("/") != current.rstrip("/"):
                    current = nxt
                    continue
                if "location" in html:
                    return f"읽지 못함: 이 주소는 스크립트로 다른 화면에 넘어갑니다. 브라우저에서 열린 뒤의 주소를 넣어 주세요. (주소: {current})"
            if not text.strip():
                return f"읽지 못함: 페이지에 글이 없습니다. (주소: {current})"
            note = ""
            if len(text) > MAX_CHARS:
                text = text[:MAX_CHARS]
                note = "\n\n(내용이 길어 앞부분만 돌려줍니다.)"
            return f"읽은 주소: {current}\n\n{text}{note}"
    return f"읽지 못함: 주소가 너무 여러 번 다른 곳으로 넘어갑니다. (주소: {url})"


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
