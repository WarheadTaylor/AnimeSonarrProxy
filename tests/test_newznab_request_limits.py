"""Regression coverage for limiting requests to upstream Newznab providers."""

import asyncio
import logging
from collections import Counter
from typing import AsyncIterator, Callable, Dict, List, Optional
from xml.etree import ElementTree as ET

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from pydantic import ValidationError

from app.api import newznab as newznab_module
from app.config import NewznabProviderSettings, Settings, settings
from app.services import newznab
from app.services.metadata import TvSearchContext
from app.services.newznab import NEWZNAB_NS, NewznabClient, SearchStatus
from app.services.newznab_core import NEWZNAB_FALLBACK_CONCURRENCY, NewznabCoreService

SECRET = "upstream/secret+key"
QUERY = {"t": "search", "q": "One Piece 5", "cat": [5070], "limit": 100}


def make_provider(provider_id: str = "first", **updates) -> NewznabProviderSettings:
    """Create a provider whose host name is its ID."""
    data = {
        "id": provider_id,
        "name": provider_id.title(),
        "url": f"https://{provider_id}.example",
        "api_key": SECRET,
    }
    data.update(updates)
    return NewznabProviderSettings(**data)


def feed(
    request: httpx.Request,
    hits: int,
    *,
    title: str = "Other Show S01E09 1080p",
    page_size: int = 100,
    metadata: bool = True,
) -> httpx.Response:
    """Return the requested page of a feed with the given number of hits."""
    params = request.url.params
    offset = int(params.get("offset", "0"))
    end = min(offset + min(page_size, int(params["limit"])), hits)
    prefix = params.get("q", params["t"])
    items = "".join(
        f"<item><title>{title}</title><guid>{prefix}-{number}</guid>"
        "<pubDate>Thu, 01 Jan 2026 00:00:00 +0000</pubDate></item>"
        for number in range(offset, end)
    )
    info = f'<newznab:response offset="{offset}" total="{hits}"/>' if metadata else ""
    return httpx.Response(
        200,
        text=f'<rss xmlns:newznab="{NEWZNAB_NS}"><channel>{info}{items}</channel></rss>',
    )


def api_error(code: object, description: str, status: int = 200) -> httpx.Response:
    """Return a Newznab error document."""
    return httpx.Response(
        status, text=f'<error code="{code}" description="{description}"/>'
    )


class Upstream:
    """Mocked providers that record each request."""

    def __init__(self) -> None:
        self.requests: List[httpx.Request] = []
        self.respond: Callable[[httpx.Request], httpx.Response] = lambda request: feed(
            request, 1
        )
        self.gate: Optional[asyncio.Event] = None
        self.now = 1000.0

    async def handle(self, request: httpx.Request) -> httpx.Response:
        """Record and answer one request, after the gate opens if there is one."""
        self.requests.append(request)
        if self.gate is not None:
            await self.gate.wait()
        return self.respond(request)

    def count(self, provider_id: str) -> int:
        """Return the number of requests one provider received."""
        return Counter(request.url.host for request in self.requests)[
            f"{provider_id}.example"
        ]


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Upstream:
    """Provide mocked upstream providers with a controlled cache clock."""
    monkeypatch.setattr(settings, "NEWZNAB_PROVIDERS", [make_provider()])
    monkeypatch.setattr(settings, "NEWZNAB_MAX_PAGES_PER_QUERY", 10)
    monkeypatch.setattr(settings, "MAX_RESULTS_PER_QUERY", 100)
    monkeypatch.setattr(settings, "API_KEY", "local-secret")
    return Upstream()


@pytest_asyncio.fixture
async def client(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[NewznabClient]:
    """Provide a client used by the core and API, connected to the mocks."""
    instance = NewznabClient()
    instance._client = httpx.AsyncClient(transport=httpx.MockTransport(upstream.handle))
    instance._clock = lambda: upstream.now
    monkeypatch.setattr("app.services.newznab_core.newznab_client", instance)
    yield instance
    await instance.close()


@pytest.fixture
def tv_context(monkeypatch: pytest.MonkeyPatch) -> TvSearchContext:
    """Resolve every TV request to one series with four titles."""
    context = TvSearchContext(
        tvdb_id=81797,
        season=1,
        episode=5,
        absolute_episode=5,
        search_titles=["One Piece", "Wan Pisu", "OP", "Large Treasure"],
        returned_title="One Piece",
    )

    async def resolve_tv(*args: object) -> TvSearchContext:
        return context

    monkeypatch.setattr(
        "app.services.newznab_core.metadata_resolver.resolve_tv", resolve_tv
    )
    return context


# Cache


@pytest.mark.asyncio
async def test_identical_search_is_reused_until_it_expires(
    client: NewznabClient, upstream: Upstream
) -> None:
    """A repeated search makes no request for 60 seconds, then fetches again."""
    first = await client.search(make_provider(), QUERY)
    upstream.now += 59.9
    assert await client.search(make_provider(), QUERY) == first
    assert len(upstream.requests) == 1
    upstream.now += 0.1
    assert await client.search(make_provider(), QUERY) == first
    assert len(upstream.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "updates",
    [
        {"provider": make_provider("second")},
        {"provider": make_provider(api_key="other")},
        {"params": {**QUERY, "q": "One Piece 05"}},
        {"params": {**QUERY, "cat": [5040]}},
        {"params": {**QUERY, "limit": 50}},
        {"params": {**QUERY, "limit": 200}},
        {"params": {**QUERY, "offset": 100}},
        {"fallback_categories": [2000]},
        {"fetch_all": True},
    ],
)
async def test_cache_separates_different_searches(
    client: NewznabClient, upstream: Upstream, updates: Dict[str, object]
) -> None:
    """The provider and every effective parameter are part of the cache key."""
    arguments: Dict[str, object] = {"provider": make_provider(), "params": QUERY}
    await client.search(**arguments)
    await client.search(**{**arguments, **updates})
    assert len(upstream.requests) == 2


@pytest.mark.asyncio
async def test_cached_results_keep_total_and_are_isolated(
    client: NewznabClient, upstream: Upstream
) -> None:
    """Callers cannot change cached entries, and the upstream total is kept."""
    upstream.respond = lambda request: feed(request, 230)
    first = await client.search(make_provider(), QUERY)
    first[0].title = "changed"
    first[0].categories.append(1)
    first[0].provider_attrs["guid"] = "changed"
    first.pop()
    second = await client.search(make_provider(), QUERY)
    second[0].provider_attrs.clear()
    third = await client.search(make_provider(), QUERY)
    assert len(upstream.requests) == 1
    assert (len(third), third.total) == (100, 230)
    assert third[0].title == "Other Show S01E09 1080p"
    assert third[0].categories == [5070]
    assert third[0].provider_attrs == {"guid": "One Piece 5-0"}


@pytest.mark.asyncio
async def test_empty_success_is_cached(
    client: NewznabClient, upstream: Upstream
) -> None:
    """A successful search without hits is also reused."""
    upstream.respond = lambda request: feed(request, 0)
    assert await client.search(make_provider(), QUERY) == []
    assert await client.search(make_provider(), QUERY) == []
    assert len(upstream.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        httpx.Response(500),
        httpx.Response(429),
        httpx.ReadTimeout("slow"),
        httpx.Response(200, text="not xml"),
        httpx.Response(200, text="<html><body>Maintenance</body></html>"),
        api_error(500, "Request limit reached"),
        api_error(201, "Incorrect parameter"),
    ],
    ids=["500", "429", "timeout", "xml", "html", "quota", "parameter"],
)
@pytest.mark.parametrize("bad_offset", [0, 100])
async def test_incomplete_searches_are_not_cached(
    client: NewznabClient, upstream: Upstream, bad: object, bad_offset: int
) -> None:
    """Failures on any page keep earlier pages but are not reused."""
    healthy = False

    def respond(request: httpx.Request) -> httpx.Response:
        if healthy or int(request.url.params.get("offset", "0")) != bad_offset:
            return feed(request, 150)
        if isinstance(bad, Exception):
            raise bad
        assert isinstance(bad, httpx.Response)
        return httpx.Response(bad.status_code, content=bad.content)

    upstream.respond = respond
    assert len(await client.search(make_provider(), QUERY, fetch_all=True)) == (
        bad_offset
    )
    healthy = True
    upstream.now += newznab.NEWZNAB_COOLDOWN_INITIAL
    assert len(await client.search(make_provider(), QUERY, fetch_all=True)) == 150


@pytest.mark.asyncio
async def test_feed_ending_before_its_total_is_not_cached(
    client: NewznabClient, upstream: Upstream
) -> None:
    """An empty later page does not turn a short feed into a complete result."""
    upstream.respond = lambda request: (
        httpx.Response(200, text="<rss><channel/></rss>")
        if "offset" in request.url.params
        else feed(request, 150)
    )
    assert len(await client.search(make_provider(), QUERY, fetch_all=True)) == 100
    upstream.respond = lambda request: feed(request, 150)
    assert len(await client.search(make_provider(), QUERY, fetch_all=True)) == 150


@pytest.mark.asyncio
async def test_cache_size_is_bounded(
    client: NewznabClient, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Oldest searches are dropped by entry count and by stored result count."""
    monkeypatch.setattr(newznab, "NEWZNAB_CACHE_MAX_ENTRIES", 3)
    for number in range(5):
        await client.search(make_provider(), {**QUERY, "q": str(number)})
    assert len(client._cache) == 3
    await client.search(make_provider(), {**QUERY, "q": "4"})
    assert len(upstream.requests) == 5

    monkeypatch.setattr(newznab, "NEWZNAB_CACHE_MAX_RESULTS", 100)
    upstream.respond = lambda request: feed(request, 60)
    for number in range(5, 8):
        await client.search(make_provider(), {**QUERY, "q": str(number)})
    assert sum(len(results) for _, results in client._cache.values()) == 60

    upstream.now += 60
    upstream.respond = lambda request: feed(request, 0)
    await client.search(make_provider(), {**QUERY, "q": "8"})
    assert len(client._cache) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("query_type", ["search", "tvsearch", "movie"])
async def test_rss_requests_are_not_cached(
    client: NewznabClient, upstream: Upstream, query_type: str
) -> None:
    """RSS polls always see new releases."""
    params = {"t": query_type, "q": None, "cat": [5070], "limit": 100}
    assert len(await client.search(make_provider(), params)) == 1
    upstream.respond = lambda request: feed(request, 2)
    assert len(await client.search(make_provider(), params)) == 2


async def start_together(
    client: NewznabClient, upstream: Upstream, count: int
) -> List["asyncio.Task[newznab.NewznabResults]"]:
    """Start identical searches and wait until the first request is upstream."""
    upstream.gate = asyncio.Event()
    tasks = [
        asyncio.create_task(client.search(make_provider(), QUERY)) for _ in range(count)
    ]
    while not upstream.requests:
        await asyncio.sleep(0)
    for _ in range(5):
        await asyncio.sleep(0)
    return tasks


@pytest.mark.asyncio
async def test_simultaneous_searches_share_one_fetch(
    client: NewznabClient, upstream: Upstream
) -> None:
    """A cancelled caller does not end a fetch that other callers share."""
    tasks = await start_together(client, upstream, 3)
    tasks[0].cancel()
    await asyncio.sleep(0)
    upstream.gate.set()
    cancelled, *results = await asyncio.gather(*tasks, return_exceptions=True)
    assert isinstance(cancelled, asyncio.CancelledError)
    assert [len(result) for result in results] == [1, 1]
    assert results[0][0] is not results[1][0]
    assert len(upstream.requests) == 1
    assert not client._in_flight


@pytest.mark.asyncio
async def test_shared_failure_is_retried_once_by_waiting_searches(
    client: NewznabClient, upstream: Upstream
) -> None:
    """A search does not inherit the network failure of another caller's request."""
    tasks = await start_together(client, upstream, 3)
    upstream.respond = lambda request: (
        httpx.Response(502) if len(upstream.requests) == 1 else feed(request, 1)
    )
    upstream.gate.set()
    assert [len(result) for result in await asyncio.gather(*tasks)] == [0, 1, 1]
    assert len(upstream.requests) == 2


@pytest.mark.asyncio
async def test_close_ends_running_searches(
    client: NewznabClient, upstream: Upstream
) -> None:
    """Shutdown leaves no fetch running and no cached data."""
    tasks = await start_together(client, upstream, 2)
    await client.close()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(result, asyncio.CancelledError) for result in results)
    assert not client._in_flight and not client._cache


# Provider errors


@pytest.mark.parametrize(
    "status,code,description,blocked",
    [
        (200, 100, "Incorrect user credentials", True),
        (200, 101, "Account suspended", True),
        (200, 102, "Insufficient privileges/not authorized", True),
        (200, 500, "Request limit reached", True),
        (200, 501, "Download limit reached", True),
        (200, 429, "Request limit reached", True),
        (200, 900, "Request limit reached", True),
        (401, 0, "", True),
        (403, 0, "", True),
        (429, 0, "", True),
        (429, 201, "Incorrect parameter", True),
        (200, 200, "Missing parameter", False),
        (200, 201, "Incorrect parameter", False),
        (200, 202, "No such function", False),
        (200, 203, "Function not available", False),
        (403, 203, "Function not available", False),
        (200, 300, "No such item", False),
        (200, 900, "Unknown error", False),
        (200, 0, "", False),
        (400, 201, "Incorrect parameter", False),
        (404, 0, "", False),
        (500, 0, "", False),
        (503, 0, "", False),
    ],
)
def test_error_classification(
    status: int, code: int, description: str, blocked: bool
) -> None:
    """Only account and quota errors count against the whole provider."""
    assert NewznabClient()._is_blocking_error(status, code, description) is blocked


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error,cooldown",
    [
        (api_error(500, "Request limit reached"), True),
        (api_error(100, "Incorrect user credentials"), False),
        (api_error(500, "Request limit reached", status=500), True),
        (httpx.Response(401), False),
        (httpx.Response(403), False),
        (httpx.Response(429), True),
    ],
    ids=["quota", "login", "quota-http-500", "401", "403", "429"],
)
async def test_blocking_error_stops_only_that_provider(
    client: NewznabClient,
    upstream: Upstream,
    tv_context: TvSearchContext,
    monkeypatch: pytest.MonkeyPatch,
    error: httpx.Response,
    cooldown: bool,
) -> None:
    """One provider's quota or login error leaves the other's fallbacks running."""
    monkeypatch.setattr(
        settings,
        "NEWZNAB_PROVIDERS",
        [make_provider("first"), make_provider("second")],
    )

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "first.example":
            return httpx.Response(error.status_code, content=error.content)
        if request.url.params["t"] == "tvsearch":
            return feed(request, 0)
        return feed(request, 1, title="One Piece S01E05 1080p")

    upstream.respond = respond
    results = await NewznabCoreService().tv_search(81797, 1, 5, 100)
    assert upstream.count("first") == 1
    assert upstream.count("second") == 13
    assert len(results) == 12
    assert {result.provider_id for result in results} == {"second"}

    # Only a rate limit also applies to the next search.
    await NewznabCoreService().tv_search(81797, 1, 5, 100)
    assert upstream.count("first") == (1 if cooldown else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        api_error(201, "Incorrect parameter"),
        api_error(203, "Function not available"),
        api_error(203, "Function not available", status=501),
        httpx.Response(500),
    ],
    ids=["parameter", "function", "function-http-501", "500"],
)
async def test_query_error_keeps_title_fallbacks(
    client: NewznabClient,
    upstream: Upstream,
    tv_context: TvSearchContext,
    error: httpx.Response,
) -> None:
    """A provider without TVDB search still receives every title query."""
    upstream.respond = lambda request: (
        httpx.Response(error.status_code, content=error.content)
        if request.url.params["t"] == "tvsearch"
        else feed(request, 1, title="One Piece S01E05 1080p")
    )
    assert len(await NewznabCoreService().tv_search(81797, 1, 5, 100)) == 12
    assert len(upstream.requests) == 13


@pytest.mark.asyncio
async def test_quota_error_during_fallbacks_stops_other_queries(
    client: NewznabClient, upstream: Upstream, tv_context: TvSearchContext
) -> None:
    """Running queries stop paging and queued ones never start; pages are kept."""

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.params["t"] == "tvsearch":
            return feed(request, 0)
        if len(upstream.requests) > 1 + NEWZNAB_FALLBACK_CONCURRENCY:
            return api_error(500, "Request limit reached")
        return feed(request, 3000, title="One Piece S01E05 1080p")

    upstream.respond = respond
    results = await NewznabCoreService().tv_search(81797, 1, 5, 100)
    assert len(results) == 100 * NEWZNAB_FALLBACK_CONCURRENCY
    # The second pages may already be on their way when the first error arrives.
    assert len(upstream.requests) <= 1 + 2 * NEWZNAB_FALLBACK_CONCURRENCY


@pytest.mark.asyncio
async def test_pages_before_a_quota_error_are_used(
    client: NewznabClient, upstream: Upstream, tv_context: TvSearchContext
) -> None:
    """A match on an earlier page is returned after a later page fails."""
    upstream.respond = lambda request: (
        api_error(500, "Request limit reached")
        if "offset" in request.url.params
        else feed(request, 300, title="One Piece S01E05 1080p")
    )
    assert len(await NewznabCoreService().tv_search(81797, 1, 5, 100)) == 100
    assert len(upstream.requests) == 2


@pytest.mark.asyncio
async def test_error_log_has_code_and_no_credentials(
    client: NewznabClient, upstream: Upstream, caplog: pytest.LogCaptureFixture
) -> None:
    """Provider text is logged without the key, URLs, or line breaks."""
    caplog.set_level(logging.DEBUG)
    upstream.respond = lambda request: api_error(
        500,
        "Request limit reached&#10;for upstream/secret+key at "
        "https://first.example/api?apikey=upstream%2Fsecret%2Bkey",
    )
    results = await client.search(make_provider(), QUERY)
    assert results.status is SearchStatus.BLOCKED
    messages = [r.getMessage() for r in caplog.records if r.name == newznab.__name__]
    assert len(messages) == 1
    assert "provider first search failed" in messages[0]
    assert "code=500" in messages[0]
    assert "'Request limit reached for [REDACTED] at [URL]'" in messages[0]
    assert "\n" not in messages[0]
    assert SECRET not in caplog.text
    assert "upstream%2Fsecret%2Bkey" not in caplog.text


# Rate limit cooldown


@pytest_asyncio.fixture
async def manager(
    client: NewznabClient, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    """Provide a Sonarr-like client of the proxy's API."""
    monkeypatch.setattr(newznab_module, "newznab_client", client)
    app = FastAPI()
    app.include_router(newznab_module.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://proxy.local",
        params={"apikey": "local-secret"},
    ) as instance:
        yield instance


@pytest.mark.asyncio
async def test_cooldown_doubles_until_the_provider_recovers(
    client: NewznabClient, upstream: Upstream
) -> None:
    """Without Retry-After, repeated limits pause longer; a success resets that."""
    upstream.respond = lambda request: httpx.Response(429)
    for pause in [60, 120, 240, 480, 960, 1920, 3600, 3600]:
        before = len(upstream.requests)
        for query in ("a", "b"):
            result = await client.search(make_provider(), {**QUERY, "q": query})
            assert result.status is SearchStatus.BLOCKED
        assert len(upstream.requests) == before + 1
        assert client.cooldown_remaining(make_provider()) == pause
        upstream.now += pause
    upstream.respond = lambda request: feed(request, 1)
    assert len(await client.search(make_provider(), QUERY)) == 1
    upstream.respond = lambda request: httpx.Response(429)
    await client.search(make_provider(), {**QUERY, "q": "c"})
    assert client.cooldown_remaining(make_provider()) == 60


@pytest.mark.asyncio
async def test_simultaneous_limits_count_once(
    client: NewznabClient, upstream: Upstream
) -> None:
    """Errors from requests that were already running do not lengthen the pause."""
    upstream.gate = asyncio.Event()
    upstream.respond = lambda request: httpx.Response(429)
    tasks = [
        asyncio.create_task(client.search(make_provider(), {**QUERY, "q": str(n)}))
        for n in range(3)
    ]
    while len(upstream.requests) < 3:
        await asyncio.sleep(0)
    upstream.gate.set()
    await asyncio.gather(*tasks)
    assert client.cooldown_remaining(make_provider()) == 60


@pytest.mark.parametrize(
    "value,seconds",
    [
        ("90", 90),
        ("9999999", 86400),
        ("Fri, 01 Jan 2100 00:00:00 GMT", 86400),
        ("Thu, 01 Jan 2015 00:00:00 GMT", None),
        ("0", None),
        ("-5", None),
        ("soon", None),
        ("", None),
        (None, None),
    ],
)
def test_retry_after_parsing(value: Optional[str], seconds: Optional[int]) -> None:
    """Seconds and dates are accepted up to a day; other values are ignored."""
    assert NewznabClient()._parse_retry_after(value) == seconds


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        {"t": "tvsearch", "cat": "5070"},
        {"t": "tvsearch", "tvdbid": 81797, "season": 1, "ep": 5},
        {"t": "search", "q": "One Piece 5"},
        {"t": "movie", "q": "One Piece"},
    ],
    ids=["rss", "episode", "text", "movie"],
)
async def test_manager_is_told_to_wait(
    manager: httpx.AsyncClient,
    upstream: Upstream,
    tv_context: TvSearchContext,
    params: Dict[str, object],
) -> None:
    """A rate limit is an error for the manager instead of an empty feed."""
    upstream.respond = lambda request: httpx.Response(
        429, headers={"Retry-After": "90"}
    )
    response = await manager.get("/newznab", params=params)
    assert (response.status_code, response.headers["retry-after"]) == (429, "90")
    upstream.now += 30
    response = await manager.get("/newznab", params=params)
    assert (response.status_code, response.headers["retry-after"]) == (429, "60")
    assert len(upstream.requests) == 1

    upstream.now += 60
    upstream.respond = lambda request: feed(request, 0)
    assert (await manager.get("/newznab", params=params)).status_code == 200


@pytest.mark.asyncio
async def test_other_provider_keeps_the_search_successful(
    manager: httpx.AsyncClient, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty answer from an available provider is a valid result."""
    monkeypatch.setattr(
        settings,
        "NEWZNAB_PROVIDERS",
        [make_provider("first"), make_provider("second")],
    )
    upstream.respond = lambda request: (
        httpx.Response(429) if request.url.host == "first.example" else feed(request, 0)
    )
    response = await manager.get("/newznab", params={"t": "search", "q": "One Piece"})
    assert response.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [httpx.Response(429), api_error(501, "Download limit reached")],
    ids=["429", "quota"],
)
async def test_download_limit_pauses_only_downloads(
    manager: httpx.AsyncClient, upstream: Upstream, error: httpx.Response
) -> None:
    """Refused downloads are not repeated upstream, and searches still work."""
    upstream.respond = lambda request: (
        httpx.Response(error.status_code, content=error.content)
        if request.url.params["t"] == "get"
        else feed(request, 1)
    )
    download = {"t": "get", "provider": "first", "id": "abc"}
    for _ in range(2):
        response = await manager.get("/newznab", params=download)
        assert (response.status_code, response.headers["retry-after"]) == (429, "60")
    assert len(upstream.requests) == 1
    response = await manager.get("/newznab", params={"t": "search", "q": "One Piece"})
    assert response.status_code == 200

    upstream.now += 60
    upstream.respond = lambda request: httpx.Response(200, text="<nzb/>")
    assert (await manager.get("/newznab", params=download)).text == "<nzb/>"


# Page limit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hits,requests,warned", [(999, 10, False), (1000, 10, False), (1001, 10, True)]
)
async def test_page_limit_applies_per_query(
    client: NewznabClient,
    upstream: Upstream,
    caplog: pytest.LogCaptureFixture,
    hits: int,
    requests: int,
    warned: bool,
) -> None:
    """Only a query with more than ten full pages is cut off, with a warning."""
    upstream.respond = lambda request: feed(request, hits)
    results = await client.search(make_provider(), QUERY, fetch_all=True)
    assert len(results) == min(hits, 1000)
    assert len(upstream.requests) == requests
    assert ("limit of 10 pages" in caplog.text) is warned
    if warned:
        assert "provider first" in caplog.text
        assert "'q': 'One Piece 5'" in caplog.text
        assert SECRET not in caplog.text
        assert not client._cache


@pytest.mark.asyncio
async def test_small_requested_pages_do_not_lower_the_limit(
    client: NewznabClient, upstream: Upstream
) -> None:
    """A manager limit of 10 still lets matching scan 1,000 results."""
    upstream.respond = lambda request: feed(request, 3000)
    results = await client.search(
        make_provider(), {**QUERY, "limit": 10}, fetch_all=True
    )
    assert len(results) == 1000


@pytest.mark.asyncio
async def test_page_limit_ends_feeds_without_usable_items(
    client: NewznabClient, upstream: Upstream
) -> None:
    """Pages without usable items cannot keep a search running."""
    items = "<item><title>No ID</title></item>" * 100
    upstream.respond = lambda request: httpx.Response(
        200, text=f"<rss><channel>{items}</channel></rss>"
    )
    assert await client.search(make_provider(), QUERY) == []
    assert len(upstream.requests) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata", [True, False])
async def test_deep_offset_is_served_beyond_the_page_limit(
    client: NewznabClient, upstream: Upstream, metadata: bool
) -> None:
    """Explicit paging returns every requested page, deeper than the limit."""
    upstream.respond = lambda request: feed(
        request, 1730, page_size=50, metadata=metadata
    )
    if not metadata:
        # Without a reported total, a short page would end the feed.
        upstream.respond = lambda request: feed(request, 1730, metadata=False)
    app = FastAPI()
    app.include_router(newznab_module.router)
    guids = []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://proxy.local"
    ) as manager:
        for offset in range(0, 1800, 100):
            response = await manager.get(
                "/newznab",
                params={
                    "t": "search",
                    "q": "One Piece",
                    "apikey": "local-secret",
                    "offset": offset,
                    "limit": 100,
                },
            )
            root = ET.fromstring(response.text)
            if metadata:
                info = root.find(f".//{{{NEWZNAB_NS}}}response")
                assert info.attrib["total"] == "1730"
            guids.extend(item.findtext("guid") for item in root.findall(".//item"))
    assert len(guids) == len(set(guids)) == 1730


def test_page_limit_setting() -> None:
    """The limit defaults to ten pages and cannot disable searching."""
    assert Settings.model_fields["NEWZNAB_MAX_PAGES_PER_QUERY"].default == 10
    with pytest.raises(ValidationError):
        Settings(_env_file=None, NEWZNAB_MAX_PAGES_PER_QUERY=0)
