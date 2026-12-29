"""Docker Hub search and tag lists for the Pull dialog: the one module that speaks Hub's web API.

Hub's search and tag pages (verified 2026-12-14, anonymous):
  * GET hub.docker.com/api/search/v3/catalog/search?query&from&size: what Hub's own site and Docker
    Desktop show (description, stars, pulls as text like "10M+", `source` "store" = Docker Official
    Image, "verified_publisher", architectures). Undocumented, so its shape is checked (ShapeChanged).
  * GET hub.docker.com/v2/search/repositories/?query&page&page_size: older and documented, exact pull
    counts, `is_official`, nothing about verified publishers.
  * GET hub.docker.com/v2/namespaces/<ns>/repositories/<repo>/tags?page&page_size&name: each tag's
    images (os, architecture, variant, size, digest) and when it was pushed.
`search` tries them in that order; when Hub can't be read at all, the engine's own `GET /images/search`
(the registry's v1 search: names, descriptions, stars) answers instead, marked `source: "engine"`.
Tags of other registries come from the registry itself (registry.list_tags: names only), with the
engine's docker login when it wants one (services/credentials.py).

Asked by the backend, never the engine, always anonymously (no login ever goes to Hub's web API),
kept in memory for CACHE_TTL_S.
"""

import asyncio
import logging
import re
import time
from collections import OrderedDict

import aiodocker
import aiohttp

from app.services import credentials, registry

log = logging.getLogger("pierside.hubsearch")

HUB = "https://hub.docker.com"
SEARCH_V3 = f"{HUB}/api/search/v3/catalog/search"
SEARCH_V2 = f"{HUB}/v2/search/repositories/"
PAGE_SIZE = 25
TAG_PAGE_SIZE = 50
TIMEOUT_S = 10
CACHE_TTL_S = 600
CACHE_MAX = 200
MAX_QUERY = 100

_QUERY = re.compile(r"^[\w .:/@+-]{1,100}$")
_NAME_PART = re.compile(r"^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*$")

_cache: "OrderedDict[tuple, tuple[float, dict]]" = OrderedDict()


class ShapeChanged(Exception):
    """Hub answered with something this module doesn't know: its web API changed."""


class HubError(Exception):
    """Neither Hub nor the engine answered a search; the message is for the user."""


def valid_query(q: str) -> bool:
    return bool(_QUERY.match(q or "")) and len(q.strip()) >= 2


def _remember(key: tuple, value: dict) -> dict:
    _cache[key] = (time.monotonic(), value)
    _cache.move_to_end(key)
    while len(_cache) > CACHE_MAX:
        _cache.popitem(last=False)
    return value


def _recall(key: tuple) -> dict | None:
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_TTL_S:
        return hit[1]
    _cache.pop(key, None)
    return None


def _ref(namespace: str, name: str) -> str:
    return name if namespace == "library" else f"{namespace}/{name}"


# ---- answers -> one shape ---------------------------------------------------------------------------


def parse_v3(body) -> dict:
    """The v3 search's answer -> {"total", "results": [{ref, namespace, name, description, stars, pulls,
    official, verified, architectures}]}. Hardened images (type "dhi") need a subscription to pull, and
    other types (extensions, plugins) aren't images to pull: both are left out."""
    if not isinstance(body, dict) or not isinstance(body.get("results"), list) or not isinstance(body.get("total"), int):
        raise ShapeChanged("v3 search")
    out = []
    for r in body["results"]:
        if not isinstance(r, dict):
            raise ShapeChanged("v3 result")
        if r.get("type") != "image":
            continue
        plans = r.get("rate_plans") if isinstance(r.get("rate_plans"), list) else []
        plan = plans[0] if plans and isinstance(plans[0], dict) else {}
        repos = plan.get("repositories") if isinstance(plan.get("repositories"), list) else []
        repo = repos[0] if repos and isinstance(repos[0], dict) else {}
        slug = str(r.get("id") or "")
        namespace = str(repo.get("namespace") or slug.partition("/")[0])
        name = str(repo.get("name") or slug.partition("/")[2])
        if not (_NAME_PART.match(namespace) and all(_NAME_PART.match(p) for p in name.split("/") if p)) or not name:
            continue
        source = str(r.get("source") or "")
        archs = [str(a.get("name")) for a in plan.get("architectures") or [] if isinstance(a, dict) and a.get("name") and a.get("name") != "unknown"]
        out.append({
            "ref": _ref(namespace, name),
            "namespace": namespace,
            "name": name,
            "description": str(r.get("short_description") or repo.get("description") or ""),
            "stars": r.get("star_count") if isinstance(r.get("star_count"), int) else None,
            "pulls": str(repo.get("pull_count") or "") or None,
            "official": bool(repo.get("is_official")) or source == "store",
            "verified": source == "verified_publisher",
            "architectures": archs,
        })
    return {"total": body["total"], "results": out}


def _pulls_text(n) -> str | None:
    if not isinstance(n, int):
        return None
    for limit, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if n >= limit:
            return f"{n // limit}{suffix}+"
    return str(n)


def parse_v2(body) -> dict:
    if not isinstance(body, dict) or not isinstance(body.get("results"), list) or not isinstance(body.get("count"), int):
        raise ShapeChanged("v2 search")
    out = []
    for r in body["results"]:
        if not isinstance(r, dict) or not isinstance(r.get("repo_name"), str):
            raise ShapeChanged("v2 result")
        full = r["repo_name"]
        namespace, _, name = full.rpartition("/")
        namespace = namespace or "library"
        if not (_NAME_PART.match(namespace) and _NAME_PART.match(name)):
            continue
        out.append({
            "ref": _ref(namespace, name),
            "namespace": namespace,
            "name": name,
            "description": str(r.get("short_description") or ""),
            "stars": r.get("star_count") if isinstance(r.get("star_count"), int) else None,
            "pulls": _pulls_text(r.get("pull_count")),
            "official": bool(r.get("is_official")),
            "verified": False,
            "architectures": [],
        })
    return {"total": body["count"], "results": out}


def parse_engine(rows) -> dict:
    """The engine's GET /images/search (the registry's v1 search)."""
    if not isinstance(rows, list):
        raise ShapeChanged("engine search")
    out = []
    for r in rows:
        if not isinstance(r, dict) or not isinstance(r.get("name"), str):
            continue
        namespace, _, name = r["name"].rpartition("/")
        namespace = namespace or "library"
        out.append({
            "ref": _ref(namespace, name),
            "namespace": namespace,
            "name": name,
            "description": str(r.get("description") or ""),
            "stars": r.get("star_count") if isinstance(r.get("star_count"), int) else None,
            "pulls": None,
            "official": bool(r.get("is_official")),
            "verified": False,
            "architectures": [],
        })
    return {"total": len(out), "results": out}


def parse_tags(body) -> dict:
    """Hub's tag page -> {"total", "tags": [{name, lastPushed, images: [{os, architecture, variant, size, digest}]}]}."""
    if not isinstance(body, dict) or not isinstance(body.get("results"), list) or not isinstance(body.get("count"), int):
        raise ShapeChanged("tags")
    tags = []
    for t in body["results"]:
        if not isinstance(t, dict) or not isinstance(t.get("name"), str):
            raise ShapeChanged("tag")
        images = []
        for im in t.get("images") or []:
            if not isinstance(im, dict):
                continue
            images.append({
                "os": str(im.get("os") or ""),
                "architecture": str(im.get("architecture") or ""),
                "variant": str(im.get("variant") or "") or None,
                "size": im.get("size") if isinstance(im.get("size"), int) else None,
                "digest": str(im.get("digest") or "") or None,
            })
        tags.append({"name": t["name"], "lastPushed": t.get("tag_last_pushed") or t.get("last_updated"), "images": images})
    return {"total": body["count"], "tags": tags}


# ---- asking ------------------------------------------------------------------------------------------


async def _get_json(http: aiohttp.ClientSession, url: str, params: dict):
    async with http.get(url, params=params, headers={"User-Agent": registry.USER_AGENT, "Accept": "application/json"}) as resp:
        if resp.status == 429:
            raise registry.RateLimited("Docker Hub's rate limit was reached; try again in a minute")
        if resp.status == 404:
            raise registry.NotFound("Docker Hub has no such repository")
        if resp.status >= 400:
            raise registry.Unreachable(f"Docker Hub answered {resp.status}")
        return await resp.json(content_type=None)


def _session() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_S))


async def search(q: str, page: int = 0, docker: aiodocker.Docker | None = None) -> dict:
    """{"query", "page", "pageSize", "total", "source": "hub" | "hub-v2" | "engine", "results"}."""
    q = q.strip()
    if not valid_query(q):
        raise ValueError("Type at least 2 letters, digits or . _ - / :")
    page = max(0, min(int(page), 40))
    key = ("search", q.lower(), page)
    hit = _recall(key)
    if hit is not None:
        return hit
    problems = []
    async with _session() as http:
        try:
            body = await _get_json(http, SEARCH_V3, {"query": q, "from": page * PAGE_SIZE, "size": PAGE_SIZE})
            return _remember(key, {"query": q, "page": page, "pageSize": PAGE_SIZE, "source": "hub", **parse_v3(body)})
        except (ShapeChanged, registry.RegistryError, aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            problems.append(f"v3: {e}")
            log.info("Docker Hub's search (v3) failed, trying v2: %s", e)
        try:
            body = await _get_json(http, SEARCH_V2, {"query": q, "page": page + 1, "page_size": PAGE_SIZE})
            return _remember(key, {"query": q, "page": page, "pageSize": PAGE_SIZE, "source": "hub-v2", **parse_v2(body)})
        except (ShapeChanged, registry.RegistryError, aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            problems.append(f"v2: {e}")
            log.info("Docker Hub's search (v2) failed, asking the engine: %s", e)
    if docker is not None and page == 0:
        try:
            rows = await docker._query_json("images/search", params={"term": q, "limit": PAGE_SIZE})
            return _remember(key, {"query": q, "page": 0, "pageSize": PAGE_SIZE, "source": "engine", **parse_engine(rows)})
        except (aiodocker.DockerError, ShapeChanged, aiohttp.ClientError, asyncio.TimeoutError) as e:
            problems.append(f"engine: {e}")
    raise HubError("Docker Hub's search can't be reached right now" + (f" ({problems[-1]})" if problems else ""))


def _hub_repo(ref: registry.Ref) -> tuple[str, str] | None:
    if ref.registry != registry.DOCKER_HUB:
        return None
    namespace, _, name = ref.repo.partition("/")
    return (namespace, name) if name and "/" not in name else None


async def tags(ref_text: str, page: int = 0, q: str = "", engine_id: str | None = None) -> dict:
    """{"ref", "source": "hub" | "registry", "page", "pageSize", "total", "tags": [{name, lastPushed, images}]}
    for a repository (any tag in `ref_text` is ignored). Docker Hub: from Hub's web API, a page at a
    time, `q` filtering by name; other registries: every tag name from the registry (with the engine's
    login when it wants one), filtered and paged here."""
    ref = registry.parse_ref(ref_text)
    if ref is None:
        raise ValueError("Not an image name")
    page = max(0, min(int(page), 200))
    q = (q or "").strip()[:MAX_QUERY]
    hub = _hub_repo(ref)
    # Hub's own answer is the same for everyone; one read with an engine's login is that engine's only.
    hub_key, key = ("tags", ref.name, page, q.lower(), None), ("tags", ref.name, page, q.lower(), engine_id)
    hit = (_recall(hub_key) if hub else None) or _recall(key)
    if hit is not None:
        return hit
    hidden = False
    if hub:
        namespace, name = hub
        params = {"page": page + 1, "page_size": TAG_PAGE_SIZE, "ordering": "last_updated", **({"name": q} if q else {})}
        async with _session() as http:
            try:
                body = await _get_json(http, f"{HUB}/v2/namespaces/{namespace}/repositories/{name}/tags", params)
                return _remember(hub_key, {"ref": ref.name, "source": "hub", "page": page, "pageSize": TAG_PAGE_SIZE, **parse_tags(body)})
            except registry.NotFound:
                hidden = True  # or it doesn't exist: Hub says the same for both, the registry with a login doesn't
            except (ShapeChanged, aiohttp.ClientError, asyncio.TimeoutError, ValueError, registry.RateLimited, registry.Unreachable) as e:
                # Hub's web API failed: the registry's own list still names the tags.
                log.info("Docker Hub's tag list for %s failed, asking the registry: %s", ref.name, e)
    try:
        names = await _registry_tags(ref, engine_id)
    except (registry.AuthRequired, registry.NotFound) as e:
        if hidden:
            raise registry.NotFound(f"Docker Hub has no repository {ref.repo}, or it is private and the engine's docker login can't read it") from e
        if isinstance(e, registry.NotFound):
            raise registry.NotFound("The registry has no such repository") from e
        raise
    if q:
        names = [n for n in names if q.lower() in n.lower()]
    names.sort(key=lambda n: (n != "latest", n))
    start = page * TAG_PAGE_SIZE
    chunk = names[start:start + TAG_PAGE_SIZE]
    return _remember(key, {"ref": ref.name, "source": "registry", "page": page, "pageSize": TAG_PAGE_SIZE, "total": len(names),
                           "tags": [{"name": n, "lastPushed": None, "images": []} for n in chunk]})


async def _registry_tags(ref: registry.Ref, engine_id: str | None) -> list[str]:
    async with _session() as http:
        if engine_id is None:
            return await registry.list_tags(ref, http)
        return await credentials.with_login(engine_id, credentials.server_of(ref), lambda cred: registry.list_tags(ref, http, cred), wait=20)
