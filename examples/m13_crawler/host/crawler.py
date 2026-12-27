"""Deterministic-friendly crawler core used by the M13 Host example.

Implements URL fetch with timeout/retry, HTML extraction, optional same-host
link following, rate limiting, JSON persistence, and structured error records.
Standard library only; no Core-1 syntax is required or modified.
"""

from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.request
from collections import deque
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

SCHEMA = "keel.m13.crawler.v1"
USER_AGENT = "KeelM13Crawler/1.0"


class FetchError(Exception):
    def __init__(self, code: str, message: str, attempts: int, status: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.attempts = attempts
        self.status = status


class RateLimiter:
    """Enforce a minimum interval between consecutive waits."""

    def __init__(self, min_interval: float, clock=time.monotonic, sleep=time.sleep):
        if min_interval < 0:
            raise ValueError("min_interval must be >= 0")
        self.min_interval = float(min_interval)
        self._clock = clock
        self._sleep = sleep
        self._last: float | None = None

    def wait(self) -> float:
        now = self._clock()
        if self._last is None:
            self._last = now
            return 0.0
        remaining = self.min_interval - (now - self._last)
        slept = 0.0
        if remaining > 0:
            self._sleep(remaining)
            slept = remaining
        self._last = self._clock()
        return slept


class _Extractor(HTMLParser):
    _SKIP_TAGS = {"script", "style", "noscript", "template"}

    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.description = ""
        self.text_parts: list[str] = []
        self.links: list[str] = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attrs_map = {str(k).lower(): (v or "") for k, v in attrs}
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if tag == "title":
            self._in_title = True
        elif tag == "meta":
            name = attrs_map.get("name", "").lower()
            if name == "description" and not self.description:
                self.description = attrs_map.get("content", "").strip()
        elif tag == "a":
            href = attrs_map.get("href", "").strip()
            if href:
                absolute = urljoin(self.base_url, href)
                parts = urlsplit(absolute)
                if parts.scheme in {"http", "https"} and absolute not in self.links:
                    self.links.append(absolute)
        elif tag in {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr"}:
            self.text_parts.append(" ")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self._SKIP_TAGS:
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if tag == "title":
            self._in_title = False
        elif tag in {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr"}:
            self.text_parts.append(" ")

    def handle_data(self, data):
        if self._skip_depth:
            return
        if self._in_title:
            self.title_parts.append(data)
        self.text_parts.append(data)


def extract(html_text: str, base_url: str) -> dict:
    parser = _Extractor(base_url)
    parser.feed(html_text)
    parser.close()
    title = " ".join("".join(parser.title_parts).split())
    text = " ".join("".join(parser.text_parts).split())
    return {
        "title": title,
        "description": " ".join(parser.description.split()),
        "text": text,
        "links": list(parser.links),
    }


def fetch(
    url: str,
    *,
    timeout: float = 5.0,
    retries: int = 2,
    backoff: float = 0.2,
    sleep=time.sleep,
    opener=urllib.request.urlopen,
) -> dict:
    """Fetch a URL with timeout and bounded retries for transient failures."""

    if retries < 0:
        raise ValueError("retries must be >= 0")
    attempts = 0
    last_exc: FetchError | None = None
    for attempt in range(retries + 1):
        attempts = attempt + 1
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with opener(request, timeout=timeout) as response:
                status = getattr(response, "status", None) or response.getcode()
                charset = response.headers.get_content_charset() or "utf-8"
                raw = response.read()
                body = raw.decode(charset, errors="replace")
                return {"url": url, "status": int(status), "body": body, "attempts": attempts}
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            last_exc = FetchError(
                "http_error",
                f"HTTP {status} {exc.reason}",
                attempts,
                status=status,
            )
            transient = status >= 500 or status == 429
            if transient and attempt < retries:
                sleep(backoff * (attempt + 1))
                continue
            raise last_exc from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            message = f"{type(reason).__name__}: {reason}"
            is_timeout = isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower()
            code = "timeout" if is_timeout else "network_error"
            last_exc = FetchError(code, message, attempts)
            if attempt < retries:
                sleep(backoff * (attempt + 1))
                continue
            raise last_exc from exc
    raise last_exc or FetchError("network_error", "fetch failed", attempts)


def crawl(
    urls: list[str],
    *,
    follow: bool = False,
    max_pages: int = 10,
    timeout: float = 5.0,
    retries: int = 2,
    backoff: float = 0.2,
    delay: float = 0.0,
    same_host_only: bool = True,
    sleep=time.sleep,
    opener=urllib.request.urlopen,
) -> dict:
    if max_pages < 1:
        raise ValueError("max_pages must be >= 1")
    limiter = RateLimiter(delay, sleep=sleep) if delay > 0 else None
    queue = deque(dict.fromkeys(u for u in urls if u))
    seen: set[str] = set()
    pages: list[dict] = []
    errors: list[dict] = []
    processed = 0
    while queue and processed < max_pages:
        url = queue.popleft()
        if url in seen:
            continue
        seen.add(url)
        processed += 1
        if limiter is not None:
            limiter.wait()
        try:
            result = fetch(
                url,
                timeout=timeout,
                retries=retries,
                backoff=backoff,
                sleep=sleep,
                opener=opener,
            )
        except FetchError as exc:
            errors.append(
                {
                    "url": url,
                    "code": exc.code,
                    "message": exc.message,
                    "attempts": exc.attempts,
                    "status": exc.status,
                }
            )
            continue
        parsed = extract(result["body"], url)
        pages.append(
            {
                "url": url,
                "status": result["status"],
                "attempts": result["attempts"],
                "title": parsed["title"],
                "description": parsed["description"],
                "text": parsed["text"],
                "links": parsed["links"],
            }
        )
        if follow:
            host = urlsplit(url).netloc
            for link in parsed["links"]:
                if same_host_only and urlsplit(link).netloc != host:
                    continue
                if link not in seen and link not in queue and processed + len(queue) < max_pages:
                    queue.append(link)
    return {"schema": SCHEMA, "pages": pages, "errors": errors}


def write_json(path: str | os.PathLike[str], payload: dict) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target
