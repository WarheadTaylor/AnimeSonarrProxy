"""Newznab upstream provider client and RSS parsing."""

import asyncio
import logging
import math
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, quote_plus, urlsplit
from xml.etree import ElementTree as ET

import httpx

from app.config import NewznabProviderSettings, settings
from app.models import SearchResult

logger = logging.getLogger(__name__)

NEWZNAB_NS = "http://www.newznab.com/DTD/2010/feeds/attributes/"


# Reuse identical upstream searches for as long as the Nyaa client does (seconds).
NEWZNAB_CACHE_TTL = 60
NEWZNAB_CACHE_MAX_ENTRIES = 100
NEWZNAB_CACHE_MAX_RESULTS = 20_000

# The page limit is defined for full pages; smaller pages get more requests.
NEWZNAB_FULL_PAGE_SIZE = 100

# Quota codes: 500/501 are in the nZEDb API specification; its server sends 429.
NEWZNAB_QUOTA_ERROR_CODES = {429, 500, 501}

# Pause after a rate limit without a usable Retry-After header (seconds). It
# doubles each time the provider is still limited when the pause ends.
NEWZNAB_COOLDOWN_INITIAL = 60
NEWZNAB_COOLDOWN_MAX = 3600
# Longest Retry-After value to accept (seconds).
NEWZNAB_RETRY_AFTER_MAX = 86400

NON_SEARCH_PARAMS = {"t", "cat", "limit", "offset"}


class SearchStatus(Enum):
    """How an upstream search ended."""

    COMPLETE = "complete"
    # The page limit was reached, or the feed ended before its reported total.
    PARTIAL = "partial"
    # This request failed; other queries to the provider may still work.
    FAILED = "failed"
    # The provider rejected the account or its quota is used up.
    BLOCKED = "blocked"


class NewznabRateLimitError(Exception):
    """A provider is rate limited and must not be asked again yet."""

    def __init__(self, retry_after: int) -> None:
        super().__init__(f"Rate limited for {retry_after} seconds")
        self.retry_after = retry_after


class NewznabResults(List[SearchResult]):
    """Fetched results with the upstream total for an unfiltered search."""

    def __init__(
        self,
        results: List[SearchResult],
        total: Optional[int] = None,
        status: SearchStatus = SearchStatus.COMPLETE,
    ) -> None:
        super().__init__(results)
        self.total = len(results) if total is None else total
        self.status = status

    def detached_copy(self) -> "NewznabResults":
        """Return a copy whose results can be changed without affecting this one."""
        return NewznabResults(
            [result.model_copy(deep=True) for result in self], self.total, self.status
        )


class ApiKeyLogFilter(logging.Filter):
    """Redact API key query values from HTTP client's request diagnostics."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Sanitize a formatted log record before handlers receive it."""
        record.msg = re.sub(
            r"(?i)([?&](?:apikey|api_key)=)[^&\s\"'<>]+",
            r"\1[REDACTED]",
            record.getMessage(),
        )
        record.args = ()
        return True


for _logger_name in (
    "httpx",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
):
    logging.getLogger(_logger_name).addFilter(ApiKeyLogFilter())


def configured_newznab_providers() -> list[NewznabProviderSettings]:
    """Return enabled upstream Newznab providers from settings."""
    providers = list(settings.NEWZNAB_PROVIDERS)
    if not providers and settings.NEWZNAB_URL and settings.NEWZNAB_API_KEY:
        providers = [
            NewznabProviderSettings(
                id=settings.NEWZNAB_ID,
                name=settings.NEWZNAB_NAME,
                url=settings.NEWZNAB_URL,
                api_path=settings.NEWZNAB_API_PATH,
                api_key=settings.NEWZNAB_API_KEY,
                categories=settings.NEWZNAB_CATEGORIES,
            )
        ]
    return [
        provider
        for provider in providers
        if provider.enabled and provider.url and provider.api_key
    ]


def get_newznab_provider(provider_id: str) -> Optional[NewznabProviderSettings]:
    """Return one enabled provider by ID."""
    for provider in configured_newznab_providers():
        if provider.id == provider_id:
            return provider
    return None


class NewznabClient:
    """Client for Newznab-compatible upstream providers."""

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None
        self._clock = time.monotonic
        # Keys contain upstream API keys and must never be logged.
        self._cache: Dict[Tuple[Any, ...], Tuple[float, NewznabResults]] = {}
        self._in_flight: Dict[Tuple[Any, ...], "asyncio.Task[NewznabResults]"] = {}
        # End time and unhinted length of the latest cooldown. Searches and
        # downloads have separate quotas. Keys contain API keys, as above.
        self._cooldowns: Dict[Tuple[str, str, bool], Tuple[float, float]] = {}

    async def start(self) -> None:
        """Create the shared HTTP client used for upstream requests."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient()

    async def close(self) -> None:
        """Cancel shared searches, then close the upstream HTTP client."""
        tasks = list(self._in_flight.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.clear_cache()
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    def clear_cache(self) -> None:
        """Clear cached upstream search results."""
        self._cache.clear()

    def cooldown_remaining(
        self, provider: NewznabProviderSettings, *, download: bool = False
    ) -> int:
        """Return the seconds until a rate-limited provider may be asked again.

        Searches and downloads are limited separately. Zero means not limited.
        """
        key = (provider.api_url, provider.api_key, download)
        until, _ = self._cooldowns.get(key, (0.0, 0.0))
        return max(0, math.ceil(until - self._clock()))

    def _start_cooldown(
        self,
        provider: NewznabProviderSettings,
        retry_after: Optional[str],
        *,
        download: bool = False,
    ) -> int:
        """Pause requests to a rate-limited provider and return the seconds left."""
        key = (provider.api_url, provider.api_key, download)
        now = self._clock()
        until, delay = self._cooldowns.get(key, (0.0, 0.0))
        # Errors from requests that were already running are not a new refusal.
        if until <= now:
            delay = min(delay * 2 or NEWZNAB_COOLDOWN_INITIAL, NEWZNAB_COOLDOWN_MAX)
        seconds = self._parse_retry_after(retry_after) or delay
        self._cooldowns[key] = (max(until, now + seconds), delay)
        return self.cooldown_remaining(provider, download=download)

    def _end_cooldown(
        self, provider: NewznabProviderSettings, *, download: bool = False
    ) -> None:
        """Forget an expired cooldown after the provider accepts a request."""
        if not self.cooldown_remaining(provider, download=download):
            self._cooldowns.pop((provider.api_url, provider.api_key, download), None)

    def _parse_retry_after(self, value: Optional[str]) -> Optional[float]:
        """Return the seconds in a Retry-After header, or None if it is unusable."""
        value = (value or "").strip()
        if value.isascii() and value.isdecimal():
            seconds = float(value)
        else:
            try:
                date = parsedate_to_datetime(value)
            except (TypeError, ValueError):
                return None
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            seconds = (date - datetime.now(timezone.utc)).total_seconds()
        return min(seconds, NEWZNAB_RETRY_AFTER_MAX) if seconds > 0 else None

    async def search(
        self,
        provider: NewznabProviderSettings,
        params: dict[str, Any],
        fallback_categories: Optional[list[int]] = None,
        *,
        fetch_all: bool = False,
        stop: Optional[asyncio.Event] = None,
    ) -> NewznabResults:
        """Fetch the requested prefix, or all pages needed for local matching.

        Preserve the provider total when its feed includes pagination metadata.
        Reuse recent complete results, and share a fetch that is already running.
        Pass the same ``stop`` event to related searches of one provider: an
        account or quota error sets it, and no further pages are then requested.
        A rate-limited provider is not asked again until its cooldown ends.
        """
        request_params = self._request_params(provider, params)
        target = max(0, int(params.get("limit", 100)))
        page_size = max(1, min(target, settings.MAX_RESULTS_PER_QUERY))
        request_params["limit"] = str(page_size)
        key = (
            provider.id,
            provider.name,
            provider.api_url,
            tuple(sorted(request_params.items())),
            tuple(fallback_categories or provider.categories),
            target,
            fetch_all,
        )
        # Taken from the caller's parameters, which never include the API key.
        log_query = {
            name: value
            for name, value in params.items()
            if value is not None and name not in {"limit", "offset"}
        }
        # RSS polls must see new releases, so only actual searches are cached.
        cacheable = any(
            value not in (None, "", [])
            for name, value in params.items()
            if name not in NON_SEARCH_PARAMS
        )

        results = NewznabResults([], status=SearchStatus.FAILED)
        # If a shared fetch fails, try once more instead of inheriting its failure.
        for _ in range(2):
            cached = self._get_cached(key)
            if cached is not None:
                logger.debug("Newznab provider %s search cache hit", provider.id)
                return cached.detached_copy()
            if stop is not None and stop.is_set():
                break
            if self.cooldown_remaining(provider):
                logger.debug("Newznab provider %s is rate limited", provider.id)
                results = NewznabResults([], status=SearchStatus.BLOCKED)
                break
            task = self._in_flight.get(key)
            shared = task is not None
            if task is None:
                task = asyncio.create_task(
                    self._fetch(
                        provider,
                        request_params,
                        fallback_categories,
                        target=target,
                        page_size=page_size,
                        fetch_all=fetch_all,
                        stop=stop,
                        cache_key=key if cacheable else None,
                        log_query=log_query,
                    )
                )
                self._in_flight[key] = task
                task.add_done_callback(lambda _: self._in_flight.pop(key, None))
            # A cancelled caller must not cancel the fetch for the others.
            results = await asyncio.shield(task)
            if not shared or results.status is not SearchStatus.FAILED:
                break

        if stop is not None and results.status is SearchStatus.BLOCKED:
            stop.set()
        return results.detached_copy()

    async def _fetch(
        self,
        provider: NewznabProviderSettings,
        request_params: dict[str, str],
        fallback_categories: Optional[list[int]],
        *,
        target: int,
        page_size: int,
        fetch_all: bool,
        stop: Optional[asyncio.Event],
        cache_key: Optional[Tuple[Any, ...]],
        log_query: Dict[str, Any],
    ) -> NewznabResults:
        """Fetch upstream pages and cache the results if they are complete."""
        results = await self._fetch_pages(
            provider,
            request_params,
            fallback_categories,
            target=target,
            page_size=page_size,
            fetch_all=fetch_all,
            stop=stop,
            log_query=log_query,
        )
        if results.status is SearchStatus.BLOCKED and stop is not None:
            stop.set()
        if results.status is SearchStatus.COMPLETE and cache_key is not None:
            self._store_cached(cache_key, results)
        return results

    async def _fetch_pages(
        self,
        provider: NewznabProviderSettings,
        request_params: dict[str, str],
        fallback_categories: Optional[list[int]],
        *,
        target: int,
        page_size: int,
        fetch_all: bool,
        stop: Optional[asyncio.Event],
        log_query: Dict[str, Any],
    ) -> NewznabResults:
        """Request pages until the search is satisfied, exhausted, or stopped."""
        request_params = dict(request_params)
        max_pages = settings.NEWZNAB_MAX_PAGES_PER_QUERY * max(
            1, -(-NEWZNAB_FULL_PAGE_SIZE // page_size)
        )
        offset = int(request_params.get("offset", 0))
        pages = 0
        reported_total = 0
        results: list[SearchResult] = []
        seen: set[str] = set()
        while True:
            if stop is not None and stop.is_set():
                return NewznabResults(results, status=SearchStatus.FAILED)
            # Another search may have reached the limit since the last page.
            if self.cooldown_remaining(provider):
                return NewznabResults(results, status=SearchStatus.BLOCKED)
            try:
                client = await self._get_client()
                response = await client.get(
                    provider.api_url,
                    params=request_params,
                    timeout=provider.timeout,
                )
                response.raise_for_status()
            except httpx.HTTPError as exc:
                return NewznabResults(results, status=self._http_failure(provider, exc))

            pages += 1
            batch = self.parse_rss(provider, response.text, fallback_categories)
            fresh = [result for result in batch if result.guid not in seen]
            results.extend(fresh)
            seen.update(result.guid for result in batch)
            try:
                root = ET.fromstring(response.text)
            except ET.ParseError:
                return NewznabResults(results, status=SearchStatus.FAILED)
            count = len(root.findall(".//item"))
            if not count:
                error = self._find_error(root)
                if error is not None:
                    return NewznabResults(
                        results,
                        status=self._report_failure(
                            provider,
                            "API error",
                            response.status_code,
                            error,
                            response.headers.get("retry-after"),
                        ),
                    )
                if root.find(".//channel") is None:
                    logger.warning(
                        "Newznab provider %s returned a response without an RSS channel",
                        provider.id,
                    )
                    return NewznabResults(results, status=SearchStatus.FAILED)
            self._end_cooldown(provider)
            pagination = root.find(f".//{{{NEWZNAB_NS}}}response")
            offset += count
            total = (
                self._safe_int(pagination.get("total", "0"))
                if pagination is not None
                else 0
            )
            reported_total = total or reported_total
            # Stop if a provider ignores offsets, or if the feed is exhausted.
            if not count or (batch and not fresh):
                return NewznabResults(
                    results,
                    status=(
                        SearchStatus.PARTIAL
                        if offset < reported_total
                        else SearchStatus.COMPLETE
                    ),
                )
            if total:
                if offset >= total:
                    return NewznabResults(results)
                if not fetch_all and len(results) >= target:
                    return NewznabResults(results, total)
            elif count < page_size:
                return NewznabResults(results)
            # An explicitly requested prefix may be deeper than the page limit.
            if pages >= max_pages and (len(results) >= target or not fresh):
                logger.warning(
                    "Newznab provider %s search stopped at the limit of %s pages "
                    "with %s results (reported total: %s): %s",
                    provider.id,
                    max_pages,
                    len(results),
                    total or "unknown",
                    log_query,
                )
                return NewznabResults(results, status=SearchStatus.PARTIAL)
            request_params["offset"] = str(offset)

    def _get_cached(self, key: Tuple[Any, ...]) -> Optional[NewznabResults]:
        """Return unexpired cached results for internal use."""
        entry = self._cache.get(key)
        if entry is None:
            return None
        stored_at, results = entry
        if self._clock() - stored_at < NEWZNAB_CACHE_TTL:
            return results
        del self._cache[key]
        return None

    def _store_cached(self, key: Tuple[Any, ...], results: NewznabResults) -> None:
        """Cache results, dropping expired entries and then the oldest ones."""
        now = self._clock()
        self._cache.pop(key, None)
        self._cache[key] = (now, results)
        for old_key, (stored_at, _) in list(self._cache.items()):
            if now - stored_at >= NEWZNAB_CACHE_TTL:
                del self._cache[old_key]
        size = sum(len(cached) for _, cached in self._cache.values())
        while (
            len(self._cache) > NEWZNAB_CACHE_MAX_ENTRIES
            or size > NEWZNAB_CACHE_MAX_RESULTS
        ):
            _, oldest = self._cache.pop(next(iter(self._cache)))
            size -= len(oldest)

    def _find_error(self, root: ET.Element) -> Optional[ET.Element]:
        """Return the Newznab error element of a response, if it has one."""
        for element in root.iter():
            if element.tag.rsplit("}", 1)[-1] == "error":
                return element
        return None

    def _http_failure(
        self, provider: NewznabProviderSettings, exc: httpx.HTTPError
    ) -> SearchStatus:
        """Log a failed request, including any Newznab error in its body."""
        if not isinstance(exc, httpx.HTTPStatusError):
            return self._report_failure(provider, type(exc).__name__, None, None)
        try:
            error = self._find_error(ET.fromstring(exc.response.text))
        except ET.ParseError:
            error = None
        return self._report_failure(
            provider,
            type(exc).__name__,
            exc.response.status_code,
            error,
            exc.response.headers.get("retry-after"),
        )

    def _report_failure(
        self,
        provider: NewznabProviderSettings,
        kind: str,
        status_code: Optional[int],
        error: Optional[ET.Element],
        retry_after: Optional[str] = None,
    ) -> SearchStatus:
        """Log a search failure and decide whether the provider must be left alone."""
        code = error.get("code", "") if error is not None else ""
        description = error.get("description", "") if error is not None else ""
        blocked = self._is_blocking_error(
            status_code, self._safe_int(code), description
        )
        consequence = "; no more requests to it for this search" if blocked else ""
        if self._is_rate_limit(status_code, self._safe_int(code), description):
            seconds = self._start_cooldown(provider, retry_after)
            consequence = f"; no more searches on it for {seconds} seconds"
        logger.warning(
            "Newznab provider %s search failed: %s status=%s code=%s description=%r%s",
            provider.id,
            kind,
            status_code,
            self._redact(provider, code) or None,
            self._redact(provider, description),
            consequence,
        )
        return SearchStatus.BLOCKED if blocked else SearchStatus.FAILED

    def _is_rate_limit(
        self, status_code: Optional[int], code: int, description: str
    ) -> bool:
        """Return whether an error means that a request or download quota is used up."""
        return (
            status_code == 429
            or code in NEWZNAB_QUOTA_ERROR_CODES
            or "request limit reached" in description.casefold()
        )

    def _is_blocking_error(
        self, status_code: Optional[int], code: int, description: str
    ) -> bool:
        """Return whether an error concerns the account or quota, not one query.

        Newznab codes 100-199 are account errors. Codes 200-399 concern the call
        or its content, such as an unsupported function or parameter.
        """
        if self._is_rate_limit(status_code, code, description):
            return True
        if 200 <= code <= 399:
            return False
        return status_code in {401, 403} or 100 <= code <= 199

    def _redact(self, provider: NewznabProviderSettings, text: str) -> str:
        """Remove the API key and URLs from provider text, and shorten it."""
        for secret in {
            provider.api_key,
            quote(provider.api_key, safe=""),
            quote_plus(provider.api_key),
        }:
            text = re.sub(re.escape(secret), "[REDACTED]", text, flags=re.IGNORECASE)
        text = re.sub(r"(?i)https?://\S+", "[URL]", text)
        return " ".join(text.split())[:200]

    async def get_nzb(
        self, provider: NewznabProviderSettings, provider_guid: str
    ) -> httpx.Response:
        """Fetch one NZB from an upstream provider.

        Raises NewznabRateLimitError, without a request during a cooldown, if the
        provider's download limit is reached.
        """
        remaining = self.cooldown_remaining(provider, download=True)
        if remaining:
            raise NewznabRateLimitError(remaining)
        client = await self._get_client()
        response = await client.get(
            provider.api_url,
            params={
                "t": "get",
                "apikey": provider.api_key,
                "id": provider_guid,
            },
            timeout=provider.timeout,
        )
        error = None
        # Providers can report a used-up quota in a document with HTTP 200.
        if b"<error" in response.content[:1000]:
            try:
                error = self._find_error(ET.fromstring(response.content))
            except ET.ParseError:
                pass
        code = error.get("code", "") if error is not None else ""
        description = error.get("description", "") if error is not None else ""
        if self._is_rate_limit(response.status_code, self._safe_int(code), description):
            seconds = self._start_cooldown(
                provider, response.headers.get("retry-after"), download=True
            )
            logger.warning(
                "Newznab provider %s get failed: status=%s code=%s description=%r; "
                "no more downloads from it for %s seconds",
                provider.id,
                response.status_code,
                self._redact(provider, code) or None,
                self._redact(provider, description),
                seconds,
            )
            raise NewznabRateLimitError(seconds)
        response.raise_for_status()
        self._end_cooldown(provider, download=True)
        return response

    async def _get_client(self) -> httpx.AsyncClient:
        """Return the shared client, initializing it for direct service use."""
        await self.start()
        assert self._client is not None
        return self._client

    def parse_rss(
        self,
        provider: NewznabProviderSettings,
        xml: str,
        fallback_categories: Optional[list[int]] = None,
    ) -> list[SearchResult]:
        """Parse a Newznab RSS response into normalized search results."""
        try:
            root = ET.fromstring(xml)
        except ET.ParseError as exc:
            logger.warning(
                "Newznab provider %s returned invalid XML: %s", provider.id, exc
            )
            return []

        results: list[SearchResult] = []
        for item in root.findall(".//item"):
            result = self._parse_item(provider, item, fallback_categories)
            if result:
                results.append(result)
        return results

    def _request_params(
        self, provider: NewznabProviderSettings, params: dict[str, Any]
    ) -> dict[str, str]:
        request_params: dict[str, str] = {"apikey": provider.api_key}
        for key, value in params.items():
            if value is None:
                continue
            if isinstance(value, list):
                request_params[key] = ",".join(str(item) for item in value)
            else:
                request_params[key] = str(value)
        return request_params

    def _parse_item(
        self,
        provider: NewznabProviderSettings,
        item: ET.Element,
        fallback_categories: Optional[list[int]],
    ) -> Optional[SearchResult]:
        title = item.findtext("title", "").strip()
        guid = item.findtext("guid", "").strip()
        link = item.findtext("link", "").strip()
        if not title or not (guid or link):
            return None

        attrs = self._newznab_attrs(item)
        provider_guid = attrs.get("guid") or guid or link
        # URL GUIDs/download links must never become credential-bearing local IDs.
        if provider_guid.lower().startswith(("http://", "https://")):
            try:
                url = urlsplit(provider_guid)
                query = parse_qs(url.query)
                provider_guid = (query.get("id") or query.get("guid") or [""])[0]
            except ValueError:
                return None
            if not provider_guid:
                return None
        attrs["guid"] = provider_guid
        categories = self._categories(attrs, fallback_categories or provider.categories)
        size = self._size(attrs, item)
        pub_date = self._parse_date(item.findtext("pubDate", ""))

        return SearchResult(
            title=title,
            original_title=title,
            guid=f"{provider.id}:{provider_guid}",
            link=link or guid,
            info_url=item.findtext("comments", "") or link or guid,
            pub_date=pub_date,
            size=size,
            seeders=self._int_attr(attrs, "seeders"),
            peers=self._int_attr(attrs, "peers"),
            indexer=provider.name,
            categories=categories,
            protocol="usenet",
            provider_id=provider.id,
            provider_guid=provider_guid,
            provider_attrs=attrs,
        )

    def _newznab_attrs(self, item: ET.Element) -> dict[str, str]:
        attrs: dict[str, str] = {}
        for element in item.iter():
            if not element.tag.endswith("attr"):
                continue
            name = element.attrib.get("name")
            value = element.attrib.get("value")
            if name and value is not None:
                if name in attrs and attrs[name] != value:
                    attrs[name] = f"{attrs[name]},{value}"
                else:
                    attrs[name] = value
        return attrs

    def _categories(
        self, attrs: dict[str, str], fallback_categories: list[int]
    ) -> list[int]:
        categories: list[int] = []
        for raw_category in attrs.get("category", "").split(","):
            raw_category = raw_category.strip()
            if not raw_category:
                continue
            try:
                category = int(raw_category)
            except ValueError:
                continue
            if category not in categories:
                categories.append(category)
        return categories or list(fallback_categories)

    def _size(self, attrs: dict[str, str], item: ET.Element) -> int:
        raw_size = attrs.get("size")
        if raw_size:
            return self._safe_int(raw_size)

        enclosure = item.find("enclosure")
        if enclosure is not None:
            return self._safe_int(enclosure.attrib.get("length", "0"))
        return 0

    def _int_attr(self, attrs: dict[str, str], name: str) -> int:
        return self._safe_int(attrs.get(name, "0"))

    def _safe_int(self, value: str) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    def _parse_date(self, value: str) -> datetime:
        if not value:
            return datetime.now(timezone.utc)
        try:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                return parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except (TypeError, ValueError):
            return datetime.now(timezone.utc)


newznab_client = NewznabClient()
