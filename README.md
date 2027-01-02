# AnimeSonarrProxy

AnimeSonarrProxy is a FastAPI proxy for anime automation. It accepts Sonarr and
Radarr Torznab requests, resolves the requested media to anime-friendly titles,
searches Nyaa RSS directly, parses release titles, filters uncertain matches,
and returns manager-friendly release titles. A separate Newznab endpoint supports Sonarr and Radarr through configurable
upstream Usenet providers. The Torznab endpoint also supports live-action TV
searches in the English-translated Nyaa category.

## Quick start with Docker Compose

You need Docker with the Compose plugin and network access to the search and
metadata providers. Run these commands from the repository root:

```bash
cp .env.example .env
```

Set `API_KEY` in `.env` to your own key. Then start the service:

```bash
docker compose up -d
curl --fail 'http://localhost:8000/api?t=caps'
```

The request returns XML capabilities. It confirms that the API responds, but does
not test a search or provider credentials. Configure an indexer below and use its
Test button to check the connection.

The supplied Compose file pulls a registry image. To build the checked-out code,
replace its `image:` entry with `build: .`, then run `docker compose up -d --build`.
See [Unraid setup](UNRAID_SETUP.md) for Unraid paths and
[container images](.github/CONTAINER_REGISTRY.md) for build triggers and tags.

## Request flow

- `/api` resolves metadata, searches Nyaa RSS, parses releases, filters matches,
  and returns normalized Torznab RSS.
- `/newznab` searches upstream Newznab providers. Resolved TV episode requests
  use anime title and episode mapping. Other supported requests can pass search
  constraints to providers without local metadata.
- `/newznab?t=get` retrieves the NZB from the configured provider.

For anime episodes, `/api` searches Nyaa for the season and episode (`S02E01`,
`S2 - 01`, `2nd Season - 01`) and for the absolute number (`- 13`). For season 1,
releases found by this search must be named exactly like the series, because arc
seasons often restart their episode numbers.

When a season or cour has a distinct title in the local mapping, the proxy also
searches for that title with the episode number counted within the entry. For
example, Monogatari S06E08 can appear as
`Monogatari Series - Off & Monster Season - 08`. The release must name the mapped
entry to use that number. The RSS response keeps Sonarr's season and episode.

If Sonarr counts specials in its absolute order, a first-season episode can have
two numbers. For example, One-Punch Man S01E05 has absolute number 7 and scene
number 5. The proxy searches for 5 and returns `S01E05` without the conflicting
absolute number. It uses a different absolute number in season 1 only when
Sonarr's scene absolute number is the same. A number that restarts in a later
cour needs a distinct entry name.

Regular episode searches exclude releases labeled OVA, OAD or special, numbered
sequels such as `One Punch Man 3 - 05`, and, in season 1, releases with another
year. Words and years in the requested title, such as `Special A` or
`Maou 2099`, do not count.

For regular anime season searches, the proxy uses Sonarr's cached episode list
and groups episode numbers into at most eight Nyaa queries. It returns individual
episodes, skips packs and ambiguous matches, and puts the best result for each
episode ahead of alternatives. Within each round, monitored episodes without
files come first. If a season has more than 78 episodes and 1–78
monitored gaps, the proxy targets the gaps across all resolutions. It can
target up to 208 episode numbers per request. Larger seasons prioritize
missing episodes and spread the available slots across the season.
Without a Sonarr episode list, it queries episodes 1–26 and
requires a season marker for TVDB requests. A title-only first-season search
can also return plain episode numbers with the source titles unchanged.

For long first seasons with matching absolute and season numbers, the proxy
can narrow searches to 1080p releases such as `Black Clover - 100`. If at
least a third of the wanted episodes in a group lack seeders, or the last
three do, the remaining queries use all resolutions and include season
markers. A repeated absolute number of 100
or more is omitted from returned titles. Sonarr can then read `S01E100`
without confusing it with an absolute-only search. Distinct numbers such as
`S23E01 - 1156` are preserved.

For regular anime, the proxy can also try Sonarr's alternate titles. It checks
the full alias and requires the requested season marker for a later season.
Named seasons with restarted numbers still require an episode mapping. Both
Nyaa and Newznab searches use it, so `Show III - 04` can match `S03E04`.
A release under the title of another season, such as `Show XX - 04` in a season
1 search, is rejected. `S02E13` also does not match `S02E01` with absolute
number 13 when Sonarr lists a separate `S02E13`.
First-season Newznab searches reject numbered sequels such as
`Show.II.E04` when Sonarr or the query confirms `Show` as the series title.
These searches reuse a bounded set of provider results and apply the filter
before pagination.

For anime episode searches without a TVDB ID, the proxy checks the requested
title against the release name and rejects conflicting season markers. It leaves
the source title intact when the absolute number is unknown.

The returned RSS title is intentionally not always the original Nyaa title. The
proxy preserves the original Nyaa title internally and returns a normalized title
that Sonarr or Radarr can parse more reliably.

Examples:

```text
[SubsPlease] One Piece - S23E01 - 1156 (1080p)
Suzume (2022) [1080p][BDRip] -Group
```

## API reference

Torznab endpoints are served from `GET /api`.

| Query | Purpose |
| --- | --- |
| `t=caps` | Torznab capabilities. |
| `t=tvsearch&tvdbid=&season=&ep=` | Sonarr episode search. |
| `t=tvsearch&tvdbid=&season=&cat=5070` | Anime season search by TVDB ID, without `ep`. |
| `t=tvsearch&q=&season=&cat=5070` | Anime season search by title, without `ep`. |
| `t=tvsearch&tvdbid=&q=&cat=5070` | Anime episode search by number in `q`: the scene absolute number, or the absolute number if there is none. Returns nothing if several episodes have the number. Requires Sonarr integration. |
| `t=movie&tmdbid=` | Radarr movie search by TMDB ID. |
| `t=movie&imdbid=` | Radarr movie search by IMDb ID. |
| `t=movie&q=&year=` | Radarr/manual movie title fallback. |
| `t=movie` | Recent movie releases for Radarr RSS sync and its Test button. |
| `t=search&q=` | Guarded generic/manual search and indexer tests. |

Searches other than `caps` require `apikey`.

Newznab endpoints are served from `GET /newznab`.

| Query | Purpose |
| --- | --- |
| `t=caps` | Newznab capabilities. |
| `t=tvsearch&tvdbid=&season=&ep=` | Sonarr episode search through upstream Newznab providers. |
| `t=search&q=` | Generic upstream search and indexer tests; omit `q` for RSS. |
| `t=movie&tmdbid=` | Movie search by TMDB ID. Also accepts `imdbid`, `q`, and `year`. |
| `t=get&provider=&id=` | Proxied NZB download from the selected upstream provider. |

Newznab searches and downloads require the local `apikey`. Upstream provider API
keys are configured server-side and are not returned to Sonarr in RSS links.

## Metadata sources

- [Fribb/anime-lists](https://github.com/Fribb/anime-lists) maps TVDB, TMDB movie,
  and IMDb IDs to AniDB, MyAnimeList, and AniList entries. It has no titles.
- [anime-offline-database](https://github.com/manami-project/anime-offline-database)
  provides titles, synonyms, and years for those entries. It has no TVDB, TMDB, or
  IMDb IDs. The repository is archived, so its titles no longer change.
- TheXEM provides TVDB season/episode to anime absolute episode conversion.
- Optional Sonarr API integration confirms series title, season/episode, absolute
  episode number, and specials.
- Optional Radarr API integration confirms movie title, alternate titles, IDs, and
  year.

Live-action TV metadata can also use TMDB and TVmaze. TMDB requires
`TMDB_API_KEY`. See the configuration table for source settings.

The proxy downloads both anime files to `DATA_DIR` and joins them at startup. If a
download fails or is malformed, the proxy keeps the last good file. Without usable
files it still starts, but it needs Sonarr or Radarr to resolve anime IDs.

Titles from Sonarr and Radarr come first, and Nyaa searches run them separately from
local titles. Without Sonarr, some requests remain unresolved:

- Without a number from TheXEM, later seasons rely on explicit season markers
  or a named entry with a mapped episode number.
- Specials need exactly one anime entry for the requested episode.

Fribb/anime-lists uses the
[Open Database License (ODbL) 1.0](https://github.com/Fribb/anime-lists/blob/master/LICENSE).
anime-offline-database uses ODbL 1.0 and the Database Contents License 1.0. This
repository and its Docker image do not include either file. If you redistribute the
downloaded data, follow those licenses.

The application has no WebUI or manual mapping overrides. Prowlarr is not required.

## Nyaa categories and filters

The proxy searches Nyaa directly when the Torznab request includes a supported
category:

| Torznab category | Nyaa category |
| --- | --- |
| `5070` Anime | `1_2` Anime English-translated |
| `2060` Movies/Anime | `1_2` Anime English-translated |
| `100041` Live Action/English-translated | `4_1` Live Action English-translated |

If no supported category is selected, the proxy does not search Nyaa.

Default Nyaa filters:

```env
NYAA_URL=https://nyaa.si
NYAA_NO_REMAKES=true
NYAA_TRUSTED_ONLY=false
```

If `NYAA_TRUSTED_ONLY=true`, the trusted-only Nyaa filter is used instead of
no-remakes. Otherwise `NYAA_NO_REMAKES=true` uses Nyaa's no-remakes filter for
selected categories.

## Configuration

Settings load from environment variables and `.env`. Names are case-sensitive.
Use [`.env.example`](.env.example) as a template. The optional integrations in the
template are commented out until you supply real addresses and keys.

Set your own API key before deployment. The application accepts a placeholder
by default; it does not enforce a required value.

| Variable | Description |
| --- | --- |
| `API_KEY` | Local API key for both endpoints, including NZB downloads. Use this key in Sonarr and Radarr. |

Optional:

| Variable | Default |
| --- | --- |
| `HOST` | `0.0.0.0` |
| `PORT` | `8000` |
| `NEWZNAB_URL` / `NEWZNAB_API_KEY` | unset |
| `NEWZNAB_API_PATH` | unset; use `NEWZNAB_URL` as the complete endpoint |
| `NEWZNAB_ID` | `newznab` |
| `NEWZNAB_NAME` | `Newznab` |
| `NEWZNAB_CATEGORIES` | `5070` |
| `NEWZNAB_PROVIDERS` | unset |
| `NEWZNAB_MAX_QUERY_VARIANTS` | `12` |
| `NEWZNAB_MAX_PAGES_PER_QUERY` | `10` |
| `NEWZNAB_DEFAULT_CATEGORIES` | `5070` |
| `PUBLIC_BASE_URL` | unset |
| `SONARR_URL` / `SONARR_API_KEY` | unset |
| `RADARR_URL` / `RADARR_API_KEY` | unset |
| `TMDB_API_KEY` | unset |
| `DRAMA_METADATA_ENABLED` | `true` |
| `DRAMA_METADATA_SOURCE_ORDER` | `["sonarr","tmdb","tvmaze"]` |
| `NYAA_URL` | `https://nyaa.si` |
| `NYAA_NO_REMAKES` | `true` |
| `NYAA_TRUSTED_ONLY` | `false` |
| `DATA_DIR` | `/app/data` |
| `ANIME_DB_URL` | Latest release URL in [app/config.py](app/config.py) |
| `ANIME_ID_MAPPING_URL` | Fribb/anime-lists URL in [app/config.py](app/config.py) |
| `ANIME_DB_UPDATE_INTERVAL` | `86400` |
| `CACHE_TTL` | `3600` |
| `MAX_RESULTS_PER_QUERY` | `100` |
| `TORZNAB_DEFAULT_LANGUAGE` | `English` |
| `STRICT_TITLE_MATCHING` | `on`; see [strict matching](#strict-matching) |
| `STRICT_EPISODE_MATCHING` | `on`; see [strict matching](#strict-matching) |
| `STRICT_SPECIAL_MATCHING` | `on`; see [strict matching](#strict-matching) |
| `LOG_LEVEL` | `INFO` |

Time values are in seconds. `ANIME_DB_UPDATE_INTERVAL` controls the age check for the
ID mapping and title files at startup; there is no scheduled refresh task.
`CACHE_TTL` controls the Sonarr, Radarr, TMDB, and TVmaze caches. If Sonarr or Radarr
is unreachable when an entry expires, the proxy keeps using the old data. If an
episode is missing from the cached Sonarr list, the proxy refetches the list without
waiting for it to expire. After a refetch that does not find the episode, it waits 60
seconds before doing this again for the same series. Nyaa has a separate 60-second
cache, and TheXEM caches supported responses for seven days.

Set `DATA_DIR=./data` for local development. Persist `/app/data` in Docker.
`HOST` and `PORT` apply when you run `python -m app.main`. The Docker image and
explicit Uvicorn commands use their command-line host and port. To change the
external Docker port, change the port mapping, for example `8080:8000`.

The supplied Compose file forwards only its listed environment variables and fixes
some values. To use settings such as `TMDB_API_KEY`, `DRAMA_METADATA_ENABLED`,
`DRAMA_METADATA_SOURCE_ORDER`, `ANIME_DB_URL`, or `ANIME_ID_MAPPING_URL`, add them to
its `environment` section. A value in `.env` alone does not pass an unlisted variable
to the container.

Use a JSON array for `DRAMA_METADATA_SOURCE_ORDER`. Newznab category settings
accept a JSON array or comma-separated IDs.

### Strict matching

Three checks run on releases that already match. They can only remove results. Each
one has its own setting and is `on` by default.

| Setting | Check |
| --- | --- |
| `STRICT_TITLE_MATCHING` | The requested title must be a whole name in the release. `Air` no longer matches `Fairy Tail`. Text after the title is allowed, so `Dragon Ball` still matches `Dragon Ball Super`. Movies use this check only. |
| `STRICT_EPISODE_MATCHING` | An absolute number up to 30 does not match a release that names a different season. Releases that name season 1 always pass. |
| `STRICT_SPECIAL_MATCHING` | `OVA`, `OAD`, and `Special` must be whole words, and an explicit `S00E05` must match the requested number. Packs such as `Title II + OVA` are rejected. `Title II OVA` is rejected only if the special is known as `Title OVA`. Except for packs, a matching episode title always passes. |

| Value | Effect |
| --- | --- |
| `on` | The check removes releases and logs each one. |
| `shadow` | Results do not change. Each release the check would remove is logged. |
| `off` | The check does not run. |

With `LOG_LEVEL=INFO`, list what the checks removed or would remove:

```bash
docker compose logs animesonarrproxy | grep "Strict matching"
```

Each line gives the check, the requested episode, and the original release title. If
a line names a release that you wanted, set that check to `shadow` or `off`.

## Sonarr Torznab setup

Add a custom Torznab indexer:

- URL: `http://your-server-ip:8000`
- API path: `/api`
- API key: `API_KEY`
- Categories: `5070`

For best episode matching, configure `SONARR_URL` and `SONARR_API_KEY`.

## Sonarr Newznab setup

Add a custom Newznab indexer:

- URL: `http://your-server-ip:8000`
- API path: `/newznab`
- API key: `API_KEY`
- Anime categories: `5070`

Keep `/newznab` in the API path field, not in both the URL and API path.
The API key here is the proxy's key, not an upstream provider's key.

Configure one upstream Newznab provider with simple env vars:

```env
NEWZNAB_URL=https://api.nzbgeek.info
NEWZNAB_API_KEY=your_nzbgeek_api_key
NEWZNAB_ID=nzbgeek
NEWZNAB_NAME=NZBGeek
NEWZNAB_CATEGORIES=5070
```

For multiple providers, set `NEWZNAB_PROVIDERS` to a JSON array. A nonempty array
replaces the simple provider settings:

```env
NEWZNAB_PROVIDERS=[{"id":"nzbgeek","name":"NZBGeek","url":"https://api.nzbgeek.info","api_key":"your_nzbgeek_api_key","enabled":true,"categories":[5070],"priority":100,"timeout":30.0}]
```

Each provider requires `id`, `name`, `url`, and `api_key`. Optional defaults are
`enabled=true`, `categories=[5070]`, `priority=100`, and `timeout=30.0` seconds.
Use a unique ID for each provider because download links select providers by ID.

`/api` remains Torznab/Nyaa only. `/newznab` is the upstream Newznab provider
proxy and uses `t=get` to proxy NZB downloads without exposing provider API keys.

`NEWZNAB_URL` must be the provider's complete API endpoint. For providers that
use `/api`, set `NEWZNAB_URL=https://indexer.example/api`, or use
`NEWZNAB_URL=https://indexer.example` with `NEWZNAB_API_PATH=/api`.
For multiple providers, the equivalent optional field is `"api_path":"/api"`.
Specify the path only once. Leave it unset for APIs served at the host root,
such as the NZBGeek example above. URLs must use HTTP(S); configure keys separately.

The Newznab proxy forwards anime ID/absolute-number searches, season searches,
title searches, daily air dates, and RSS requests with their search parameters.
TVDB season/episode searches use anime title and episode mapping when Sonarr confirms
the series. Otherwise the proxy returns the provider's ID results unchanged. If there
are none, it searches the provider by local anime titles, except for specials.

To limit upstream requests:

- Complete results of identical searches are reused for 60 seconds. RSS requests
  without a search term or ID are always fetched again.
- An account or login error stops the remaining requests to that provider for the
  current search. Other providers continue.
- After a rate limit or quota error, the proxy sends no more searches to that
  provider for the time in its `Retry-After` header. Without the header, the pause
  is 60 seconds and doubles up to one hour while the provider stays limited.
  Downloads have their own pause.
- While all providers are paused, searches without results return HTTP 429 with
  `Retry-After`, so that Sonarr and Radarr wait too. Downloads from a paused
  provider do the same.
- `NEWZNAB_MAX_PAGES_PER_QUERY` limits the pages fetched for one upstream query.
  The default covers 1,000 results at 100 per page. When the manager requests
  fewer results per page, more pages are allowed to cover the same number. The log
  has a warning when a query reaches the limit. Requests for a deeper `offset`
  still fetch all the pages they need.

### Radarr Newznab setup

Add a custom **Newznab** indexer with URL `http://your-server-ip:8000`, API path
`/newznab`, the proxy's `API_KEY`, and movie category `2000` or the desired movie
subcategories. The Newznab endpoint labels category `2060` as Movies/3D. The Torznab endpoint
uses that same ID for its local Movies/Anime mapping. Keep the endpoint category
settings separate.
Movie ID, title/year, and RSS requests are forwarded to the upstream providers.
The providers must support the requested Newznab search types and identifiers.
Radarr metadata integration is not required for these forwarded searches.

If downloads need a different reachable address, set `PUBLIC_BASE_URL` to the
proxy's base URL, without `/newznab`. Generated NZB links use that address.

## Radarr Torznab setup

Add a custom Torznab indexer:

- URL: `http://your-server-ip:8000`
- API path: `/api`
- API key: `API_KEY`
- Categories: `2000,2060`

For best movie title/year matching, configure `RADARR_URL` and `RADARR_API_KEY`.
The `/api` endpoint needs `2060` to select Nyaa anime movies; `2000` alone does
not select a Nyaa category.

Radarr's RSS sync requests movies without an ID or title. The proxy answers with
recent Nyaa releases that are labeled as movies or carry a release year, newest
first, and drops releases that parse as episodes, seasons, or packs. Nyaa has no
movie category, so some OVAs and specials remain. This feed keeps the original Nyaa
titles, and Radarr matches them against its library. Radarr usually needs a year in
the title, so it ignores most releases without one; an ID search can still find them.
The Test button uses the same request and fails if the feed is empty.

## Development

Use Python 3.11, the version in the Docker image. From the repository root:

```bash
python -m venv venv
source venv/bin/activate
python -m pip install -r requirements-dev.txt
cp .env.example .env
```

On Windows, activate with `venv\Scripts\activate` in Command Prompt or
`.\venv\Scripts\Activate.ps1` in PowerShell. Set your `API_KEY` and
`DATA_DIR=./data` in `.env`, then start the server:

```bash
python -m uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

Run all tests or one endpoint suite:

```bash
python -m pytest
python -m pytest tests/test_direct_nyaa_flow.py
python -m pytest tests/test_newznab_flow.py
```

## Troubleshooting

| Symptom | Check |
| --- | --- |
| HTTP 403 | The manager must use the proxy's `API_KEY`. |
| `/newznab` search returns HTTP 503 | Configure at least one enabled provider with a URL and API key. |
| `/newznab` returns HTTP 429 | The upstream request or download limit is reached. Wait for the time in `Retry-After`. The log shows the provider and its error. |
| Nyaa returns no results | Include a supported `cat` value. Metadata or match filtering can also exclude results. Check service logs. |
| `/newznab` search is empty or incomplete | Check the log for `search failed` or `search stopped at the limit`. Provider errors are logged with their code and description. |
| NZB download fails | Check provider credentials and the proxy address in the download link. Set `PUBLIC_BASE_URL` if needed. |
| Manager metadata lookup fails in Docker | Use an address reachable from the proxy container. `localhost` refers to that container. |
| `/` returns HTTP 404 | There is no WebUI. Use `/api?t=caps` or `/newznab?t=caps` to check the API. |

View container logs with `docker compose logs --tail=100 animesonarrproxy`.
An empty search response can also follow an upstream error; check the logs before
assuming that no releases exist.

## Maintainer references

- [Dependency installation](REQUIREMENTS.md)
- [Project glossary](CONTEXT.md)
- [Direct Nyaa design decision](docs/adr/0001-direct-nyaa-core-flow.md)
- [TheXEM client reference](docs/thexem_api.md)
- [Agent guidelines](AGENTS.md)
