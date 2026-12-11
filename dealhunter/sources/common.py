from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser
from zoneinfo import ZoneInfo

import httpx


class SourceError(Exception):
    def __init__(self, error_class: str, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.error_class = error_class
        self.retry_after = retry_after


def money(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value).strip().replace("$", "").replace(",", ""))
        if not amount.is_finite() or not 0 <= amount <= 10_000_000:
            return None
        return int((amount * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        return None


def integer(value) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        try:
            return int(value)
        except ValueError:
            pass
    return None


def epoch(value, *, local_zone: str = "America/Los_Angeles") -> int | None:
    if (number := integer(value)) is not None:
        return number if 0 < number < 253402300800 else None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.strptime(value.strip(), "%m/%d/%Y %H:%M:%S")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(local_zone))
    return int(parsed.timestamp())


def condition(value) -> str:
    text = re.sub(r"[_-]+", " ", str(value or "")).casefold()
    grades = (
        (r"\b(?:untested|unverified|not tested|not working|for parts)\b", "untested"),
        (r"\blike new\b", "like_new"),
        (r"\bvery good\b", "very_good"),
        (r"\b(?:open box|opened|excellent|certified)\b", "open_box"),
        (r"\b(?:refurbished|renewed|reconditioned)\b", "refurbished"),
        (r"\bacceptable\b", "acceptable"),
        (r"\bgood\b", "good"),
        (r"\b(?:new|factory sealed|brand new)\b", "new"),
    )
    for pattern, result in grades:
        if re.search(pattern, text):
            return result
    return "unknown"


def safe_url(value) -> str | None:
    if not isinstance(value, str) or not value or any(ord(char) < 33 for char in value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme in ("http", "https") and parsed.hostname and parsed.username is None:
            return value
    except ValueError:
        pass
    return None


def json_object(response: httpx.Response) -> dict:
    try:
        payload = response.json()
    except ValueError:
        raise SourceError("parse_error", "Expected a JSON response") from None
    if not isinstance(payload, dict):
        raise SourceError("parse_error", "Expected a JSON object")
    return payload


def response_error(response: httpx.Response, *, public_site: bool) -> SourceError | None:
    status = response.status_code
    if status in (429, 503):
        after = response.headers.get("Retry-After")
        seconds = integer(after)
        if seconds is None and after:
            try:
                seconds = max(0, int(parsedate_to_datetime(after).timestamp() - time.time()))
            except (ValueError, TypeError, OverflowError):
                seconds = None
        if status == 429:
            return SourceError("http_429", "Rate-limited by source", seconds)
        return SourceError("http_5xx", "Source temporarily unavailable (503)", seconds)
    if status == 403 and public_site:
        return SourceError("bot_challenge", "Public source denied access (403)")
    if status == 404:
        return SourceError("not_found", "Source returned 404")
    if status >= 500:
        return SourceError("http_5xx", f"Source returned {status}")
    if status >= 300:
        return SourceError("http_error", f"Source returned {status}")
    if "text/html" in response.headers.get("content-type", ""):
        text = response.text[:10000].lower()
        indicators = ("<title>just a moment", "<title>access denied", "cf-chl-", "captcha-delivery.com")
        if any(marker in text for marker in indicators):
            return SourceError("bot_challenge", "Source returned an access challenge")
    return None


class HTTPSource:
    def __init__(
        self,
        root: str,
        *,
        min_interval_s: float,
        user_agent: str,
        public_site: bool = False,
        client: httpx.AsyncClient | None = None,
    ):
        self.root = root
        self.public_site = public_site
        self.user_agent = user_agent
        self.min_interval_s = min_interval_s
        self.client = client or httpx.AsyncClient(
            headers={"User-Agent": user_agent}, follow_redirects=False, timeout=20, http2=True,
        )
        self._lock = asyncio.Lock()
        self._next_request = 0.0
        self._robots: dict[str, tuple[float, RobotFileParser]] = {}
        self._conditional: dict[str, tuple[float, httpx.Response]] = {}
        self.request_count = 0

    async def aclose(self) -> None:
        await self.client.aclose()

    async def _send(self, method: str, url: str, **kwargs) -> httpx.Response:
        delay = self._next_request - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        self.request_count += 1
        try:
            result = await self.client.request(method, url, **kwargs)
            return result
        except httpx.TimeoutException:
            raise SourceError("timeout", "Source request timed out") from None
        except httpx.HTTPError:
            raise SourceError("http_5xx", "Source connection failed") from None
        finally:
            self._next_request = max(self._next_request, time.monotonic() + self.min_interval_s)

    async def _check_robots(self, url: str) -> None:
        target = httpx.URL(url)
        origin = str(target.copy_with(path="/", query=None, fragment=None))
        cached = self._robots.get(origin)
        now = time.monotonic()
        if not cached or cached[0] < now:
            robots_url = str(target.copy_with(path="/robots.txt", query=None, fragment=None))
            response = await self._send("GET", robots_url)
            parser = RobotFileParser(robots_url)
            if response.status_code in (404, 410):
                parser.parse(["User-agent: *", "Disallow:"])
            else:
                if error := response_error(response, public_site=True):
                    raise error
                parser.parse(response.text.splitlines())
            self._robots[origin] = (now + 86400, parser)
        else:
            parser = cached[1]
        if not parser.can_fetch(self.user_agent, url):
            raise SourceError("robots_denied", "robots.txt disallows the source route")
        if seconds := parser.crawl_delay(self.user_agent):
            self.min_interval_s = max(self.min_interval_s, seconds)

    async def request(
        self, method: str, path: str, *, check_status: bool = True, conditional: bool = False,
        **kwargs,
    ) -> httpx.Response:
        target = httpx.URL(self.root).join(path)
        root = httpx.URL(self.root)
        if (target.scheme, target.host, target.port) != (root.scheme, root.host, root.port):
            raise SourceError("invalid_url", "Source URL left the configured origin")
        url = str(target)
        headers = dict(kwargs.pop("headers", {}))
        cache_key = str(target.copy_merge_params(kwargs.get("params") or {}))
        async with self._lock:
            if self.public_site:
                await self._check_robots(cache_key)
            now = time.monotonic()
            cached = self._conditional.get(cache_key) if conditional else None
            if cached and now - cached[0] < 86400:
                for field, check in (("etag", "If-None-Match"), ("last-modified", "If-Modified-Since")):
                    if value := cached[1].headers.get(field):
                        headers[check] = value
            response = await self._send(method, url, headers=headers, **kwargs)
            if response.status_code == 304 and cached:
                return cached[1]
            error = response_error(response, public_site=self.public_site)
            if error and error.retry_after:
                self._next_request = max(self._next_request, now + error.retry_after)
            if error and check_status:
                raise error
            if conditional and response.status_code == 200:
                if "etag" in response.headers or "last-modified" in response.headers:
                    if len(self._conditional) >= 128:
                        self._conditional.pop(next(iter(self._conditional)))
                    self._conditional[cache_key] = (now, response)
            return response
