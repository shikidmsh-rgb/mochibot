"""Web search using Tavily, or Baidu AI Search with a keyless Bing fallback."""

import asyncio
from calendar import monthrange
from datetime import datetime
import hashlib
import ipaddress
import json
import logging
import re
import socket
import time
from collections import OrderedDict
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from mochi.config import TZ
from mochi.skills.base import Skill, SkillContext, SkillResult

log = logging.getLogger(__name__)

_MAX_QUERY_LEN = 500
_DEFAULT_MAX_RESULTS = 5
_SEARCH_TIMEOUT_S = 10
_SEARCH_MAX_RESPONSE_BYTES = 1024 * 1024
_BING_SEARCH_URL = "https://www.bing.com/search"
_BAIDU_SEARCH_URL = "https://qianfan.baidubce.com/v2/ai_search/web_search"
_TAVILY_SEARCH_URL = "https://api.tavily.com/search"
_RECENCY_VALUES = frozenset({"week", "month", "semiyear", "year"})
_CACHE_TTL_S = 300
_CACHE_SIZE = 256


# ---------------------------------------------------------------------------
# TTL-bounded LRU cache
# ---------------------------------------------------------------------------

class _TtlCache:
    """Simple TTL + size-bounded LRU cache."""

    def __init__(self, max_size: int = 256, ttl_s: int = 300):
        self._max_size = max_size
        self._ttl_s = ttl_s
        self._store: OrderedDict[str, tuple[float, str]] = OrderedDict()

    def get(self, key: str) -> str | None:
        entry = self._store.get(key)
        if entry is None:
            return None
        inserted_at, value = entry
        if time.monotonic() - inserted_at > self._ttl_s:
            del self._store[key]
            return None
        self._store.move_to_end(key)
        return value

    def put(self, key: str, value: str) -> None:
        if key in self._store:
            del self._store[key]
        self._store[key] = (time.monotonic(), value)
        while len(self._store) > self._max_size:
            self._store.popitem(last=False)


_cache = _TtlCache(max_size=_CACHE_SIZE, ttl_s=_CACHE_TTL_S)


# ---------------------------------------------------------------------------
# Search via Bing HTML
# ---------------------------------------------------------------------------

_ASCII_LETTER_RE = re.compile(r"[A-Za-z]")


def _uses_english_search(query: str) -> bool:
    return bool(_ASCII_LETTER_RE.search(query)) and all(
        not char.isalpha() or char.isascii() for char in query
    )


def _bing_request_options(
    query: str,
    max_results: int,
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    english = _uses_english_search(query)
    headers = {
        "Accept-Language": "en-US,en;q=0.9" if english else "zh-CN,zh;q=0.9",
        "User-Agent": (
            "Mozilla/5.0"
            if english
            else (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/128.0.0.0 Safari/537.36"
            )
        ),
    }
    params = {"q": query, "count": str(max_results)}
    cookies: dict[str, str] = {}
    if english:
        params["ensearch"] = "1"
        cookies["SRCHHPGUSR"] = "SRCHLANG=EN"
    return headers, params, cookies


def _single_line(parts: list[str]) -> str:
    return re.sub(r"\s+", " ", "".join(parts)).strip()


class _BingSearchParser(HTMLParser):
    """Extract organic result cards without executing page content."""

    def __init__(self, max_results: int) -> None:
        super().__init__(convert_charrefs=True)
        self.max_results = max_results
        self.results: list[tuple[str, str, str]] = []
        self._result_depth = 0
        self._h2_depth = 0
        self._in_title_link = False
        self._in_snippet = False
        self._snippet_finished = False
        self._title_parts: list[str] = []
        self._snippet_parts: list[str] = []
        self._href = ""

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]],
    ) -> None:
        attrs_by_name = dict(attrs)
        if tag == "li":
            classes = (attrs_by_name.get("class") or "").split()
            if self._result_depth:
                self._result_depth += 1
            elif "b_algo" in classes and len(self.results) < self.max_results:
                self._result_depth = 1
            return
        if not self._result_depth:
            return
        if tag == "h2":
            self._h2_depth += 1
        elif tag == "a" and self._h2_depth and not self._in_title_link:
            self._in_title_link = True
            self._href = attrs_by_name.get("href") or ""
        elif tag == "p" and not self._snippet_finished:
            self._in_snippet = True

    def handle_endtag(self, tag: str) -> None:
        if not self._result_depth:
            return
        if tag == "a" and self._in_title_link:
            self._in_title_link = False
        elif tag == "h2" and self._h2_depth:
            self._h2_depth -= 1
        elif tag == "p" and self._in_snippet:
            self._in_snippet = False
            self._snippet_finished = True
        elif tag == "li":
            self._result_depth -= 1
            if not self._result_depth:
                self._finish_result()

    def handle_data(self, data: str) -> None:
        if self._in_title_link:
            self._title_parts.append(data)
        if self._in_snippet:
            self._snippet_parts.append(data)

    def _finish_result(self) -> None:
        title = _single_line(self._title_parts)
        href = self._href.strip()
        snippet = _single_line(self._snippet_parts)[:200]
        if title and href:
            self.results.append((title, href, snippet))
        self._h2_depth = 0
        self._in_title_link = False
        self._in_snippet = False
        self._snippet_finished = False
        self._title_parts = []
        self._snippet_parts = []
        self._href = ""


def _extract_bing_results(
    body: bytes, encoding: str | None, max_results: int,
) -> str:
    try:
        html = body.decode(encoding or "utf-8", errors="replace")
    except LookupError:
        html = body.decode("utf-8", errors="replace")
    parser = _BingSearchParser(max_results)
    parser.feed(html)
    parser.close()
    if not parser.results:
        raise ValueError("Bing search returned no web results.")
    return "\n\n".join(
        f"{index}. {title}\n   {href}\n   {snippet}"
        for index, (title, href, snippet) in enumerate(parser.results, 1)
    )


async def _bing_search(query: str, max_results: int = 5) -> str:
    cache_key = f"bing|{query}|{max_results}"
    cached = _cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        async with asyncio.timeout(_SEARCH_TIMEOUT_S):
            output = await _bing_search_within_deadline(query, max_results)
    except TimeoutError as exc:
        raise ValueError(
            f"Search timed out after {_SEARCH_TIMEOUT_S} seconds."
        ) from exc
    _cache.put(cache_key, output)
    return output


async def _bing_search_within_deadline(query: str, max_results: int) -> str:
    headers, params, cookies = _bing_request_options(query, max_results)
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(_SEARCH_TIMEOUT_S),
        headers=headers,
        cookies=cookies,
        follow_redirects=True,
    ) as client:
        async with client.stream(
            "GET", _BING_SEARCH_URL, params=params,
        ) as response:
            response.raise_for_status()
            declared_size = response.headers.get("content-length")
            if declared_size:
                try:
                    too_large = int(declared_size) > _SEARCH_MAX_RESPONSE_BYTES
                except ValueError:
                    too_large = False
                if too_large:
                    raise ValueError("Search response is larger than the 1 MB limit.")

            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > _SEARCH_MAX_RESPONSE_BYTES:
                    raise ValueError("Search response is larger than the 1 MB limit.")
                chunks.append(chunk)
            body = b"".join(chunks)
            encoding = response.charset_encoding

    return await asyncio.to_thread(
        _extract_bing_results, body, encoding, max_results,
    )


def _format_api_results(
    payload: dict, max_results: int, *, provider: str, results_key: str,
) -> str:
    code = payload.get("code")
    if provider == "Baidu" and code:
        raise ValueError(f"Baidu search returned error code {code}.")
    raw_references = payload.get(results_key)
    if provider == "Baidu" and isinstance(raw_references, dict):
        raw_references = [raw_references]
    if not isinstance(raw_references, list):
        raise ValueError(f"{provider} search response did not contain {results_key}.")

    results: list[str] = []
    for item in raw_references:
        if not isinstance(item, dict) or item.get("type", "web") != "web":
            continue
        title = _single_line([
            str(item.get("title") or item.get("web_anchor") or "")
        ])
        url = str(item.get("url") or "").strip()
        snippet = _single_line([
            str(item.get("snippet") or item.get("content") or "")
        ])[:500]
        if not title or not url:
            continue
        details = " · ".join(
            value for value in (
                _single_line([str(item.get("website") or "")]),
                _single_line([str(item.get("date") or item.get("published_date") or "")]),
            ) if value
        )
        description = " · ".join(value for value in (details, snippet) if value)
        results.append(f"{len(results) + 1}. {title}\n   {url}\n   {description}")
        if len(results) >= max_results:
            break

    if not results:
        raise ValueError(f"{provider} search returned no web results.")
    return "\n\n".join(results)


async def _api_search(
    *,
    provider: str,
    url: str,
    payload: dict,
    results_key: str,
    api_key: str,
    max_results: int,
) -> str:
    key_fingerprint = hashlib.sha256(api_key.encode()).hexdigest()[:12]
    cache_key = f"{provider}|{key_fingerprint}|{json.dumps(payload, sort_keys=True)}"
    cached = _cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        async with asyncio.timeout(_SEARCH_TIMEOUT_S):
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(_SEARCH_TIMEOUT_S),
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "MochiBot/1.0",
                },
            ) as client:
                async with client.stream(
                    "POST", url, json=payload,
                ) as response:
                    if response.status_code in {401, 403}:
                        raise ValueError(f"{provider} API key was rejected.")
                    if response.status_code in {402, 429}:
                        raise ValueError(f"{provider} search quota is unavailable.")
                    if not 200 <= response.status_code < 300:
                        raise ValueError(
                            f"{provider} search returned HTTP {response.status_code}."
                        )

                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > _SEARCH_MAX_RESPONSE_BYTES:
                            raise ValueError(
                                f"{provider} search response is larger than the 1 MB limit."
                            )
                        chunks.append(chunk)
    except TimeoutError as exc:
        raise ValueError(
            f"{provider} search timed out after {_SEARCH_TIMEOUT_S} seconds."
        ) from exc

    try:
        response_payload = json.loads(b"".join(chunks))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{provider} search returned invalid JSON.") from exc
    if not isinstance(response_payload, dict):
        raise ValueError(f"{provider} search returned an invalid response.")
    output = _format_api_results(
        response_payload, max_results, provider=provider, results_key=results_key,
    )
    _cache.put(cache_key, output)
    return output


async def _baidu_search(
    query: str, *, api_key: str, max_results: int = 5, recency: str = "",
) -> str:
    payload: dict = {
        "messages": [{"role": "user", "content": query}],
        "search_source": "baidu_search_v2",
        "resource_type_filter": [{"type": "web", "top_k": max_results}],
        "sort": {"priority": "auto"},
    }
    if recency:
        payload["search_recency_filter"] = recency
    return await _api_search(
        provider="Baidu", url=_BAIDU_SEARCH_URL, payload=payload,
        results_key="references", api_key=api_key, max_results=max_results,
    )


async def _tavily_search(
    query: str, *, api_key: str, max_results: int = 5, recency: str = "",
) -> str:
    payload: dict = {
        "query": query,
        "max_results": max_results,
        "search_depth": "basic",
        "include_answer": False,
        "include_raw_content": False,
    }
    if recency == "semiyear":
        today = datetime.now(TZ).date()
        year, month = divmod(today.year * 12 + today.month - 1 - 6, 12)
        month += 1
        payload["start_date"] = today.replace(
            year=year, month=month,
            day=min(today.day, monthrange(year, month)[1]),
        ).isoformat()
    elif recency:
        payload["time_range"] = recency
    return await _api_search(
        provider="Tavily", url=_TAVILY_SEARCH_URL, payload=payload,
        results_key="results", api_key=api_key, max_results=max_results,
    )


def _search_error_label(exc: Exception) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "request timed out"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.HTTPError):
        return "network request failed"
    if isinstance(exc, OSError):
        return "network connection failed"
    return str(exc).rstrip(".")


async def _web_search(
    query: str, *, api_key: str, max_results: int, recency: str,
    tavily_api_key: str = "",
) -> str:
    if tavily_api_key:
        return await _tavily_search(
            query, api_key=tavily_api_key, max_results=max_results, recency=recency,
        )
    if not api_key:
        output = await _bing_search(query, max_results=max_results)
        if recency:
            return (
                "[Bing does not support the requested recency filter; "
                "these results may fall outside that window.]\n\n"
                f"{output}"
            )
        return output

    try:
        return await _baidu_search(
            query, api_key=api_key, max_results=max_results, recency=recency,
        )
    except (httpx.HTTPError, ValueError, OSError) as baidu_error:
        reason = _search_error_label(baidu_error)
        log.warning("Baidu search unavailable; using Bing fallback: %s", reason)
        try:
            fallback = await _bing_search(query, max_results=max_results)
        except (httpx.HTTPError, ValueError, OSError) as bing_error:
            raise ValueError(
                "Baidu search failed "
                f"({reason}); Bing fallback failed ({_search_error_label(bing_error)})."
            ) from bing_error
        return (
            f"[Baidu search unavailable: {reason}. "
            "The following results are from Bing fallback"
            + (" and the requested recency filter was not enforced" if recency else "")
            + ".]\n\n"
            f"{fallback}"
        )


# ---------------------------------------------------------------------------
# Safe read-only webpage fetch (SSRF-guarded)
# ---------------------------------------------------------------------------

_FETCH_TIMEOUT_S = 15
_FETCH_MAX_BYTES = 2 * 1024 * 1024
_FETCH_MAX_REDIRECTS = 5
_FETCH_MIN_CHARS = 1000
_FETCH_DEFAULT_CHARS = 12000
_FETCH_MAX_CHARS = 24000
_FETCH_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)


def _is_public_ip(raw_ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(raw_ip.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return bool(addr.is_global)


async def _validate_public_url(url: str) -> str:
    clean = (url or "").strip()
    if not clean or len(clean) > 2048 or re.search(r"[\x00-\x1f\x7f]", clean):
        raise ValueError("Invalid URL.")
    parsed = urlsplit(clean)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError("Only http:// and https:// URLs are supported.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URLs with embedded credentials are not allowed.")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        raise ValueError("Private or local network addresses are not allowed.")
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    if not 1 <= port <= 65535:
        raise ValueError("Invalid port.")

    # Check literal IP first, then resolve DNS and require every resolved IP to be public.
    try:
        literal = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        literal = None
    if literal is not None:
        if not _is_public_ip(host):
            raise ValueError("Private or local network addresses are not allowed.")
        return clean

    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve host '{host}'.") from exc
    if not infos:
        raise ValueError(f"Could not resolve host '{host}'.")
    for info in infos:
        ip_str = info[4][0]
        if not _is_public_ip(ip_str):
            raise ValueError("Target resolves to a private or non-public network address.")
    return clean


class _PageTextParser(HTMLParser):
    """Extract page title and readable block text without executing scripts."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template", "iframe", "canvas", "head"})
    _BLOCK_TAGS = frozenset({
        "p", "div", "section", "article", "main", "header", "footer", "aside", "nav",
        "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "blockquote", "pre", "br", "hr",
    })

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = True
            return
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and t in self._BLOCK_TAGS:
            self.parts.append("\n")
            if t == "li":
                self.parts.append("- ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
            return
        if t in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth == 0 and t in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._skip_depth == 0:
            self.parts.append(data)

    def extract(self) -> tuple[str, str]:
        title = _single_line(self.title_parts)
        raw = "".join(self.parts)
        lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in raw.splitlines()]
        cleaned: list[str] = []
        blank_run = 0
        for line in lines:
            if not line:
                blank_run += 1
                if blank_run <= 1 and cleaned:
                    cleaned.append("")
            else:
                blank_run = 0
                cleaned.append(line)
        return title, "\n".join(cleaned).strip()


async def _fetch_webpage(url: str, *, max_chars: int = _FETCH_DEFAULT_CHARS) -> str:
    current_url = await _validate_public_url(url)
    headers = {
        "User-Agent": _FETCH_UA,
        "Accept": "text/html,application/xhtml+xml,text/plain,text/markdown,application/json;q=0.9,*/*;q=0.5",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    timeout = httpx.Timeout(_FETCH_TIMEOUT_S)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        for _ in range(_FETCH_MAX_REDIRECTS + 1):
            async with client.stream("GET", current_url, headers=headers) as resp:
                if resp.status_code in {301, 302, 303, 307, 308}:
                    location = resp.headers.get("location")
                    if not location:
                        raise ValueError(f"Redirect response ({resp.status_code}) missing Location header.")
                    next_url = urljoin(current_url, location)
                    current_url = await _validate_public_url(next_url)
                    continue
                resp.raise_for_status()
                ctype = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                if ctype and not (
                    ctype.startswith("text/")
                    or ctype in {"application/xhtml+xml", "application/json", "application/xml", "application/ld+json"}
                ):
                    raise ValueError(f"Unsupported content type: {ctype}")
                buf = bytearray()
                truncated_bytes = False
                async for chunk in resp.aiter_bytes(16384):
                    remaining = _FETCH_MAX_BYTES - len(buf)
                    if remaining <= 0:
                        truncated_bytes = True
                        break
                    if len(chunk) > remaining:
                        buf.extend(chunk[:remaining])
                        truncated_bytes = True
                        break
                    buf.extend(chunk)
                encoding = resp.encoding or "utf-8"
                try:
                    raw_text = bytes(buf).decode(encoding, errors="replace")
                except LookupError:
                    raw_text = bytes(buf).decode("utf-8", errors="replace")
                title = ""
                if not ctype or "html" in ctype or "xhtml" in ctype:
                    parser = _PageTextParser()
                    parser.feed(raw_text)
                    parser.close()
                    title, body = parser.extract()
                else:
                    body = raw_text.strip()
                if not body:
                    return f"URL: {current_url}\n(未能提取到可读正文，页面可能需要登录后查看或依赖前端脚本渲染。)"
                clipped = len(body) > max_chars
                text = body[:max_chars]
                header_lines = [f"URL: {current_url}"]
                if title:
                    header_lines.append(f"Title: {title}")
                if clipped or truncated_bytes:
                    header_lines.append(f"(正文已截断至 {len(text)} 字符)")
                return "\n".join(header_lines) + "\n\n" + text
        raise ValueError("Too many redirects.")


# ---------------------------------------------------------------------------
# Skill handler
# ---------------------------------------------------------------------------

class WebSearchSkill(Skill):
    async def execute(self, context: SkillContext) -> SkillResult:
        if context.tool_name == "fetch_webpage":
            url = str(context.args.get("url") or "").strip()
            if not url:
                return SkillResult(output="URL is empty.", success=False)
            raw_max = context.args.get("max_chars", _FETCH_DEFAULT_CHARS)
            try:
                max_chars = max(_FETCH_MIN_CHARS, min(_FETCH_MAX_CHARS, int(raw_max)))
            except (TypeError, ValueError):
                max_chars = _FETCH_DEFAULT_CHARS
            try:
                content = await _fetch_webpage(url, max_chars=max_chars)
                return SkillResult(output=content, content_source="external_web")
            except (httpx.HTTPError, ValueError, OSError) as exc:
                error = _search_error_label(exc)
                log.warning("Webpage fetch failed (%s): %s", url[:120], error)
                return SkillResult(output=f"Fetch error: {error}", success=False)

        if context.tool_name != "web_search":
            return SkillResult(output=f"Unknown tool: {context.tool_name}", success=False)

        query = (context.args.get("query") or "").strip()
        if not query:
            return SkillResult(output="Search query is empty.", success=False)
        if len(query) > _MAX_QUERY_LEN:
            return SkillResult(
                output=f"Query too long ({len(query)} chars, max {_MAX_QUERY_LEN}).",
                success=False,
            )

        max_results = context.args.get("max_results", _DEFAULT_MAX_RESULTS)
        max_results = max(1, min(10, int(max_results)))
        recency = str(context.args.get("recency") or "").strip().lower()
        if recency and recency not in _RECENCY_VALUES:
            return SkillResult(
                output="Invalid recency. Use week, month, semiyear, year, or leave it empty.",
                success=False,
            )

        try:
            result = await _web_search(
                query,
                api_key=str(self.config.get("BAIDU_API_KEY") or "").strip(),
                tavily_api_key=str(self.config.get("TAVILY_API_KEY") or "").strip(),
                max_results=max_results,
                recency=recency,
            )
            return SkillResult(output=result, content_source="external_web")
        except (httpx.HTTPError, ValueError, OSError) as exc:
            error = _search_error_label(exc)
            log.error("Web search failed: %s", error)
            return SkillResult(output=f"Search error: {error}", success=False)
