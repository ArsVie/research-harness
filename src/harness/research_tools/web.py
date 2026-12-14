"""Web search & fetch: Firecrawl/Tavily when keyed, Exa keyless MCP + arXiv by default."""

from __future__ import annotations

import asyncio
import json
import os
import re
import ssl
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import httpx

HEADERS = {
    "User-Agent": "research-harness/0.1 (multi-agent research harness)",
    "Accept": "application/json, text/html;q=0.9",
}
MCP_HEADERS = {**HEADERS, "Accept": "application/json, text/event-stream"}
_SKIP = frozenset({"script", "style", "noscript", "svg", "iframe", "template"})
_BLOCKS = frozenset(
    "p div br li ul ol tr td th h1 h2 h3 h4 h5 h6 section article header footer pre blockquote".split()
)
_ATOM = {"a": "http://www.w3.org/2005/Atom"}
_SSL = ssl.create_default_context()


async def web_search(query: str, *, max_results: int = 5, timeout: float = 15.0) -> list[dict]:
    """Search the web; returns ``[{title, url, snippet}]``."""
    q = _clean_query(query)
    if not q:
        return []
    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=timeout, verify=_SSL) as client:
        if key := os.environ.get("FIRECRAWL_API_KEY"):
            return (await _firecrawl_search(client, q, key, max_results))[:max_results]
        if key := os.environ.get("TAVILY_API_KEY"):
            return (await _tavily(client, q, key, max_results))[:max_results]
        exa, arxiv = await asyncio.gather(
            _exa_search(client, q, max_results),
            _arxiv(client, q, max_results),
            return_exceptions=True,
        )
    batches = [b for b in (exa, arxiv) if isinstance(b, list)]
    hits: list[dict] = []
    for i in range(max_results):
        for batch in batches:
            if i < len(batch) and len(hits) < max_results:
                hits.append(batch[i])
    return hits[:max_results]


async def fetch_url(
    url: str,
    *,
    max_chars: int = 8000,
    timeout: float = 15.0,
    save_dir: Path | None = None,
    index: int = 0,
) -> dict:
    """Fetch a page; returns ``{url, title, text, saved_path}`` with head/tail trimming."""
    try:
        async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=timeout, verify=_SSL) as client:
            if key := os.environ.get("FIRECRAWL_API_KEY"):
                final_url, title, text = await _firecrawl_scrape(client, url, key)
            elif "arxiv.org" in url:
                final_url, title, text = await _direct(client, url)
            else:
                try:
                    final_url, title, text = await _exa_fetch(client, url)
                except Exception:
                    final_url, title, text = "", "", ""
                if not text.strip():
                    final_url, title, text = await _direct(client, url)
    except httpx.HTTPError as exc:
        return {
            "ok": False,
            "url": url,
            "title": "",
            "text": "",
            "saved_path": "",
            "error": f"{type(exc).__name__}: {exc}",
        }
    saved: Path | None = None
    if save_dir is not None and text.strip():
        save_dir.mkdir(parents=True, exist_ok=True)
        saved = save_dir / f"{index:02d}_{_slug(final_url or url)}.txt"
        saved.write_text(text, encoding="utf-8")
    return {
        "url": final_url,
        "title": title,
        "text": trim_head_tail(text, max_chars, saved_path=saved),
        "saved_path": str(saved) if saved else "",
    }


def trim_head_tail(text: str, max_chars: int = 8000, *, saved_path: Path | None = None) -> str:
    """Keep ~75% head + ~25% tail, cutting on line boundaries with an omission marker."""
    if len(text) <= max_chars:
        return text
    head, tail = int(max_chars * 0.75), max_chars - int(max_chars * 0.75)
    cut = text.rfind("\n", 0, head)
    head = cut if cut > 0 else head
    cut = text.find("\n", len(text) - tail)
    start = cut if cut > 0 else len(text) - tail
    marker = f"[... omitted middle; full text at {saved_path} ...]" if saved_path else "[... omitted middle ...]"
    return f"{text[:head].rstrip()}\n{marker}\n{text[start:].lstrip()}"


async def _firecrawl_search(client: httpx.AsyncClient, query: str, api_key: str, limit: int) -> list[dict]:
    r = await client.post(
        "https://api.firecrawl.dev/v2/search",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"query": query, "limit": limit},
    )
    r.raise_for_status()
    data = r.json().get("data") or {}
    items = data.get("web") if isinstance(data, dict) else data
    return [
        {
            "title": x.get("title", ""),
            "url": x.get("url", ""),
            "snippet": _clean(x.get("description") or x.get("markdown") or "")[:400],
        }
        for x in (items or [])
        if x.get("url")
    ]


async def _firecrawl_scrape(client: httpx.AsyncClient, url: str, api_key: str) -> tuple[str, str, str]:
    r = await client.post(
        "https://api.firecrawl.dev/v2/scrape",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"url": url, "formats": ["markdown"]},
    )
    r.raise_for_status()
    data = r.json().get("data") or {}
    meta = data.get("metadata") or {}
    return meta.get("sourceURL") or url, _clean(meta.get("title") or ""), data.get("markdown") or ""


async def _tavily(client: httpx.AsyncClient, query: str, api_key: str, limit: int) -> list[dict]:
    r = await client.post(
        "https://api.tavily.com/search",
        json={"api_key": api_key, "query": query, "max_results": limit},
    )
    r.raise_for_status()
    return [
        {"title": x.get("title", ""), "url": x.get("url", ""), "snippet": _clean(x.get("content", ""))[:400]}
        for x in r.json().get("results") or []
        if x.get("url")
    ]


async def _exa_search(client: httpx.AsyncClient, query: str, limit: int) -> list[dict]:
    r = await client.post(
        "https://mcp.exa.ai/mcp",
        headers=MCP_HEADERS,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "web_search_exa", "arguments": {"query": query, "numResults": limit}},
        },
    )
    r.raise_for_status()
    return _parse_exa(_mcp_text(r.text))[:limit]


async def _exa_fetch(client: httpx.AsyncClient, url: str) -> tuple[str, str, str]:
    r = await client.post(
        "https://mcp.exa.ai/mcp",
        headers=MCP_HEADERS,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "web_fetch_exa", "arguments": {"urls": [url]}},
        },
    )
    r.raise_for_status()
    text = _mcp_text(r.text)
    title = re.search(r"^(?:Title:\s*|#\s+)(.+)$", text, re.M)
    final = re.search(r"^URL:\s*(\S+)", text, re.M)
    body = re.sub(r"^(Title|URL|Published|Author):.*$", "", text, flags=re.M)
    body = re.sub(r"^---$", "", body, flags=re.M).strip()
    return (final.group(1) if final else url), _clean(title.group(1)) if title else "", body


async def _arxiv(client: httpx.AsyncClient, query: str, limit: int) -> list[dict]:
    r = await client.get(
        "https://export.arxiv.org/api/query",
        params={"search_query": f"all:{query}", "start": 0, "max_results": limit},
    )
    r.raise_for_status()
    root = ET.fromstring(r.text)
    out: list[dict] = []
    for entry in root.findall("a:entry", _ATOM):
        url = (entry.findtext("a:id", "", _ATOM) or "").strip()
        title = _clean(entry.findtext("a:title", "", _ATOM) or "")
        if url and title:
            summary = _clean(entry.findtext("a:summary", "", _ATOM) or "")[:360]
            out.append({"title": title, "url": url, "snippet": summary})
    return out


async def _direct(client: httpx.AsyncClient, url: str) -> tuple[str, str, str]:
    r = await client.get(url)
    r.raise_for_status()
    parser = _TextParser()
    parser.feed(r.text)
    return str(r.url), _clean(parser.title), _clean(" ".join(parser.chunks))


def _mcp_text(payload: str) -> str:
    """Return concatenated text from a plain JSON or SSE JSON-RPC response."""
    frames = [line[6:] for line in payload.splitlines() if line.startswith("data: ")] or [payload]
    out: list[str] = []
    for frame in frames:
        try:
            data = json.loads(frame)
        except json.JSONDecodeError:
            continue
        for item in (data.get("result") or {}).get("content") or []:
            if isinstance(item, dict) and item.get("text"):
                out.append(item["text"])
    return "\n".join(out)


def _parse_exa(text: str) -> list[dict]:
    out: list[dict] = []
    for block in re.split(r"\n-{3,}\n", text):
        title = re.search(r"^Title:\s*(.+)$", block, re.M)
        url = re.search(r"^URL:\s*(\S+)", block, re.M)
        if not (title and url):
            continue
        highlights = re.search(r"^Highlights:\s*([\s\S]+)$", block, re.M)
        out.append(
            {
                "title": _clean(title.group(1)),
                "url": url.group(1),
                "snippet": _clean(highlights.group(1))[:400] if highlights else "",
            }
        )
    return out


def _slug(url: str) -> str:
    parts = urlsplit(url)
    return re.sub(r"[^a-z0-9]+", "-", f"{parts.netloc}{parts.path}".lower()).strip("-")[:80] or "page"


def _clean_query(query: str) -> str:
    """Keep the most informative search terms so long task prompts search cleanly."""
    words = re.findall(r"[A-Za-z0-9_.\-]+", query)
    stop = {"a", "an", "the", "in", "on", "of", "to", "for", "and", "or", "with", "build", "minimal", "create", "make"}
    kept = [w for w in words if w.lower() not in stop and len(w) > 1]
    return " ".join((kept or words)[:10])


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


class _TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.chunks: list[str] = []
        self._skip = 0
        self._in_title = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP:
            self._skip += 1
        elif tag == "title":
            self._in_title += 1
        if tag in _BLOCKS:
            self.chunks.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag == "title":
            self._in_title = max(0, self._in_title - 1)
        if tag in _BLOCKS:
            self.chunks.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._in_title:
            self.title += data
        else:
            self.chunks.append(data)
