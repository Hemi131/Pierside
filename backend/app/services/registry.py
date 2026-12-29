"""Reading image registries from the backend: references, digests and tag lists.

Used by the image update check (services/imageupdates.py), the scanner's newest-database check
(services/scanner.py) and the Pull dialog's tag list (services/hubsearch.py). Nothing here pulls
anything: a tag's digest is read with a HEAD request for its manifest, which Docker Hub doesn't count
against its pull limit.

Anonymous by default. A `Credential` (the user's own docker login for that registry, given for one
request by services/credentials.py, never stored) goes only to the registry's own host or to the
token realm its challenge names, over https (plain http only to this computer or a registry the local
engine lists as insecure, `Credential.plain_http`; never for an SSH engine's login, `https_only`), and never across a
redirect to another host, nor for a challenge from one: every request follows redirects by hand (`_send`). Without one, a private
image raises AuthRequired; with one the registry refused, AuthFailed.
"""

import asyncio
import base64
import hashlib
import ipaddress
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlencode, urljoin, urlsplit

import aiohttp

DOCKER_HUB = "docker.io"
DOCKER_HUB_API = "registry-1.docker.io"
USER_AGENT = "Pierside"

# Every manifest a tag can name, so the registry answers with the digest a pull records in RepoDigests
# (an index / manifest list for a multi-platform image, else the manifest itself).
MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
    )
)

_HOST = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?$")
_PATH_PART = re.compile(r"^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*$")
_TAG = re.compile(r"^\w[\w.-]{0,127}$")
_DIGEST = re.compile(r"^[a-z0-9]+(?:[.+_-][a-z0-9]+)*:[A-Fa-f0-9]{32,}$")


class RegistryError(Exception):
    """A digest that couldn't be read. `reason` is one of the subclasses' names, for the UI."""

    reason = "unreachable"


class AuthRequired(RegistryError):
    reason = "auth"


class AuthFailed(AuthRequired):
    """A login was sent and the registry refused it (wrong or expired, or no access to this image)."""

    reason = "authFailed"


class NotOverHttp(AuthRequired):
    """There is a login, but it would go in clear text where the engine wouldn't send it from here."""

    reason = "plainHttp"


class Redirected(AuthRequired):
    """The login was asked for by another address the registry redirected to, which doesn't get it."""

    reason = "redirected"


class NotFound(RegistryError):
    reason = "notFound"


class RateLimited(RegistryError):
    reason = "rateLimited"


class Unreachable(RegistryError):
    reason = "unreachable"


@dataclass(frozen=True)
class Credential:
    """One registry login: a user name and password (or access token), or an identity token
    (`kind` "identitytoken", the docker CLI's `<token>` user name: an OAuth refresh token). Its repr
    never shows the secret, so it can't reach a log line or an error text by accident."""

    username: str = field(repr=False)
    secret: str = field(repr=False)
    kind: str = "password"
    # Whether the engine sends logins to this host over plain http too (its insecure-registries).
    plain_http: Callable[[str], bool] | None = field(default=None, repr=False, compare=False)
    # An SSH engine's login: https only, whatever its lists say. They are about the server's own network;
    # from here an address on them, or localhost, is another computer or program.
    https_only: bool = field(default=False, repr=False, compare=False)

    def __repr__(self) -> str:
        return f"Credential(<{self.kind}>)"

    __str__ = __repr__

    def basic(self) -> str:
        return "Basic " + base64.b64encode(f"{self.username}:{self.secret}".encode()).decode()

    def engine_auth(self, server: str) -> str:
        """The X-Registry-Auth header for the engine's images/create (base64url JSON)."""
        body = {"identitytoken": self.secret} if self.kind == "identitytoken" else {
            "username": self.username, "password": self.secret, "serveraddress": server}
        return base64.urlsafe_b64encode(json.dumps(body).encode()).decode()


@dataclass(frozen=True)
class Ref:
    registry: str  # as Docker names it: docker.io for Docker Hub
    repo: str  # library/nginx for an official image
    tag: str | None
    digest: str | None

    @property
    def name(self) -> str:
        """registry/repo, the same for every way of writing it (nginx, docker.io/library/nginx)."""
        return f"{self.registry}/{self.repo}"

    @property
    def canonical(self) -> str:
        return self.name + (f":{self.tag}" if self.tag else "") + (f"@{self.digest}" if self.digest else "")

    @property
    def api_host(self) -> str:
        return DOCKER_HUB_API if self.registry == DOCKER_HUB else self.registry


def parse_ref(text: str) -> Ref | None:
    """An image reference as Docker reads it ("nginx", "user/app:1", "ghcr.io/o/r:t",
    "localhost:5000/x@sha256:…"), or None when it isn't one (an image id, for example)."""
    ref = (text or "").strip()
    if not ref or ref.startswith("sha256:"):
        return None
    digest = None
    if "@" in ref:
        ref, digest = ref.split("@", 1)
        if not _DIGEST.match(digest):
            return None
    # The first part is a registry when it looks like a host (has . or :, or is localhost, or has capitals).
    first, slash, rest = ref.partition("/")
    if slash and (any(ch in first for ch in ".:") or first == "localhost" or first.lower() != first):
        registry, path = first, rest
        if not _HOST.match(registry):
            return None
    else:
        registry, path = DOCKER_HUB, ref
    if registry == "index.docker.io":
        registry = DOCKER_HUB
    tag = None
    head, sep, tail = path.rpartition(":")
    if sep:
        path, tag = head, tail
        if not _TAG.match(tag):
            return None
    if registry == DOCKER_HUB and "/" not in path:
        path = f"library/{path}"
    if not path or not all(_PATH_PART.match(p) for p in path.split("/")):
        return None
    if tag is None and digest is None:
        tag = "latest"
    return Ref(registry, path, tag, digest)


def same_repo(a: str, b: str) -> bool:
    """Two references name the same repository ("nginx@sha256:…" and "docker.io/library/nginx:1")."""
    ra, rb = parse_ref(a), parse_ref(b)
    return bool(ra and rb and ra.name == rb.name)


def http_allowed(host: str) -> bool:
    """Where a registry is read over plain http when https fails, without a login: localhost, loopback
    and private addresses (as Trivy does by itself)."""
    name = host_name(host)
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_private
    except ValueError:
        return False


def host_name(host: str) -> str:
    """The host of host[:port], without an IPv6 address's brackets."""
    return host[1:].split("]", 1)[0] if host.startswith("[") else host.split(":", 1)[0]


def is_loopback(host: str) -> bool:
    name = host_name(host)
    try:
        return name == "localhost" or ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def challenge(headers) -> dict[str, str]:
    """The fields of a registry's WWW-Authenticate challenge (realm, service, scope)."""
    return dict(re.findall(r'(\w+)="([^"]*)"', headers.get("WWW-Authenticate", "")))


def _scheme(headers) -> str:
    """The challenge's scheme, lower case: "bearer", "basic" or ""."""
    return headers.get("WWW-Authenticate", "").strip().split(" ", 1)[0].lower()


def _secure(url: str, cred: Credential) -> bool:
    """A login may go there: https, or plain http where Docker itself would send it: loopback, and what
    the engine lists as an insecure registry. A private address alone isn't enough: when its https fails
    (a CA only Docker knows), whoever answers on http there would get the password."""
    parts = urlsplit(url)
    if parts.scheme != "http" or not parts.netloc:
        return parts.scheme == "https"
    host = parts.netloc.rpartition("@")[2]  # `127.0.0.1:x@other` is a request to `other`
    return not cred.https_only and (is_loopback(host) or (cred.plain_http is not None and cred.plain_http(host)))


def _origin(url: str) -> tuple:
    p = urlsplit(url)
    return p.scheme, p.hostname, p.port or {"https": 443, "http": 80}.get(p.scheme)


def _without_auth(headers: dict) -> dict:
    return {k: v for k, v in headers.items() if k.lower() != "authorization"}


MAX_REDIRECTS = 5


async def _send(http: aiohttp.ClientSession, method: str, url: str, headers: dict, data=None) -> tuple[aiohttp.ClientResponse, str]:
    """One request, following redirects by hand: the Authorization header goes no further than the
    host it was meant for (a blob or a token answered from a CDN or another host gets none), nor to
    plain http; a request with a form (an identity token is in it) isn't sent there at all. The answer
    (the caller releases it) and the address it came from."""
    for _ in range(MAX_REDIRECTS + 1):
        resp = await http.request(method, url, headers=headers, data=data, allow_redirects=False)
        location = resp.headers.get("Location")
        if resp.status not in (301, 302, 303, 307, 308) or not location:
            return resp, url
        resp.release()
        nxt = urljoin(url, location)
        here, there = urlsplit(url), urlsplit(nxt)
        if there.scheme not in ("http", "https"):
            raise Unreachable("the registry redirected to an address that isn't http(s)")
        if there.netloc != here.netloc or (there.scheme == "http" and here.scheme == "https"):
            headers = _without_auth(headers)
            if data is not None:
                raise Unreachable("the registry's login address redirected to another host, so Pierside doesn't send your login there")
        if resp.status == 303 and method != "HEAD":
            method, data = "GET", None
        url = nxt
    raise Unreachable("the registry redirected too often")


TOKEN_BYTES, MANIFEST_BYTES = 1024 * 1024, 4 * 1024 * 1024
MAX_PAGES = 50  # of a tag list: 200 tags are asked for in one, some registries give fewer
TAGS_TIMEOUT_S = 30


async def _body(resp: aiohttp.ClientResponse, limit: int = MANIFEST_BYTES) -> bytes:
    """An answer's body, up to `limit` after unpacking (a small packed one can become gigabytes)."""
    out = bytearray()
    async for chunk in resp.content.iter_chunked(64 * 1024):
        out += chunk
        if len(out) > limit:
            resp.close()  # don't read on, also not to reuse the connection
            raise Unreachable(f"the registry's answer is larger than {limit // (1024 * 1024)} MB")
    return bytes(out)


async def _json(resp: aiohttp.ClientResponse, limit: int = MANIFEST_BYTES):
    data = await _body(resp, limit)
    try:
        return json.loads(data or b"null")
    except RecursionError:  # thousands of brackets in each other
        raise Unreachable("the registry's answer can't be read") from None


async def bearer(http: aiohttp.ClientSession, headers, cred: Credential | None = None) -> str | None:
    """A pull token for the registry's 401 challenge (anonymous, or for `cred`), or None when it
    offers none. A login goes to the realm only over https (or http where `_secure`)."""
    ch = challenge(headers)
    realm = ch.get("realm")
    if not realm:
        return None
    if urlsplit(realm).scheme not in ("http", "https"):
        raise Unreachable("the registry's login address isn't http(s)")
    if cred is not None and not _secure(realm, cred):
        raise AuthRequired("the registry's login address isn't https, so Pierside doesn't send your login there")
    fields = {k: ch[k] for k in ("service", "scope") if k in ch}
    base = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
    if cred is not None and cred.kind == "identitytoken":
        # An OAuth refresh token (docker login with a browser / an identity provider): exchanged at
        # the realm the way the docker CLI does.
        form = {"grant_type": "refresh_token", "refresh_token": cred.secret, "client_id": "pierside", **fields}
        t, _ = await _send(http, "POST", realm, base, data=form)
    else:
        auth = {"Authorization": cred.basic()} if cred is not None else {}
        t, _ = await _send(http, "GET", realm + ("&" if "?" in realm else "?") + urlencode(fields), {**base, **auth})
    try:
        if t.status in (401, 403):
            raise (AuthFailed("the registry refused your login") if cred is not None else AuthRequired("the registry wants a login"))
        if t.status >= 400:
            raise Unreachable(f"the registry's login address answered {t.status}")
        body = await _json(t, TOKEN_BYTES)
    finally:
        t.release()
    if not isinstance(body, dict):
        return None
    return body.get("token") or body.get("access_token")


async def _ask(http: aiohttp.ClientSession, method: str, url: str, headers: dict, cred: Credential | None = None) -> aiohttp.ClientResponse:
    """One request, with a token (anonymous, or for `cred`) when the registry asks for one. The
    caller releases it. With `cred`, a Basic challenge is answered only on the very host the
    request went to. No login at all for a challenge that came over plain http (`_secure`), or from
    another host after a redirect: whoever sent it could also name a login address of their own."""
    resp, answered = await _send(http, method, url, headers)
    if resp.status != 401:
        return resp
    scheme, hdrs = _scheme(resp.headers), resp.headers
    resp.release()
    if cred is not None and not _secure(url, cred):
        if cred.https_only:
            raise NotOverHttp("the registry isn't on https, so Pierside doesn't send the server's login there from this computer")
        raise NotOverHttp("the registry isn't on https, so Pierside doesn't send your login there (unless the engine lists it, by this name, under insecure-registries)")
    if cred is not None and _origin(answered) != _origin(url):
        raise Redirected("the registry redirected to another address, which wants a login; Pierside doesn't send yours there")
    if scheme == "basic":
        if cred is None:
            raise AuthRequired("the registry wants a login")
        if cred.kind == "identitytoken":
            raise AuthRequired("the registry wants a password login, and your docker login for it is a token")
        auth = cred.basic()
    else:
        token = await bearer(http, hdrs, cred)
        if token is None:
            raise AuthRequired("the registry wants a login")
        auth = f"Bearer {token}"
    return (await _send(http, method, url, {**headers, "Authorization": auth}))[0]


def _raise_for(resp: aiohttp.ClientResponse, cred: Credential | None = None) -> None:
    if resp.status in (401, 403):
        raise (AuthFailed("the registry refused your login for this image") if cred is not None else AuthRequired("the registry wants a login"))
    if resp.status == 404:
        raise NotFound("no such image or tag in the registry")
    if resp.status == 429:
        raise RateLimited("the registry's rate limit was reached")
    if resp.status >= 400:
        raise Unreachable(f"the registry answered {resp.status}")


async def get_manifest(http: aiohttp.ClientSession, url: str, accept: str, cred: Credential | None = None) -> dict:
    """GET a manifest by its full URL (scanner's database artifacts)."""
    resp = await _ask(http, "GET", url, {"Accept": accept, "User-Agent": USER_AGENT, "Accept-Encoding": "identity"}, cred)
    try:
        _raise_for(resp, cred)
        return await _json(resp)
    finally:
        resp.release()


def _schemes(host: str) -> tuple[str, ...]:
    return ("https", "http") if http_allowed(host) else ("https",)


async def remote_digest(ref: Ref, http: aiohttp.ClientSession, cred: Credential | None = None) -> str:
    """The digest the registry has for the reference's tag now. Raises RegistryError."""
    if not ref.tag:
        raise NotFound("the reference has no tag")
    headers = {"Accept": MANIFEST_TYPES, "User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
    last: Exception | None = None
    for scheme in _schemes(ref.api_host):
        url = f"{scheme}://{ref.api_host}/v2/{ref.repo}/manifests/{ref.tag}"
        try:
            resp = await _ask(http, "HEAD", url, headers, cred)
            try:
                _raise_for(resp, cred)
                digest = resp.headers.get("Docker-Content-Digest")
            finally:
                resp.release()
            if digest:
                return digest
            # A registry that doesn't name the digest in a HEAD answer: the manifest's own sha256.
            resp = await _ask(http, "GET", url, headers, cred)
            try:
                _raise_for(resp, cred)
                return resp.headers.get("Docker-Content-Digest") or "sha256:" + hashlib.sha256(await _body(resp)).hexdigest()
            finally:
                resp.release()
        except RegistryError:
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError) as e:
            last = e
    raise Unreachable(str(last) or type(last).__name__)


MAX_TAGS = 1000
_NEXT = re.compile(r'<([^>]+)>\s*;\s*rel="?next"?')


async def list_tags(ref: Ref, http: aiohttp.ClientSession, cred: Credential | None = None, limit: int = MAX_TAGS) -> list[str]:
    """The repository's tags (`/v2/<repo>/tags/list`, every page by its Link header, at most
    `limit`; at most MAX_PAGES pages), in the registry's order. Raises RegistryError."""
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
    last: Exception | None = None
    for scheme in _schemes(ref.api_host):
        url: str | None = f"{scheme}://{ref.api_host}/v2/{ref.repo}/tags/list?n=200"
        tags: list[str] = []
        seen: set[str] = set()
        try:
            async with asyncio.timeout(TAGS_TIMEOUT_S):
                while url and len(tags) < limit and url not in seen and len(seen) < MAX_PAGES:
                    seen.add(url)
                    resp = await _ask(http, "GET", url, headers, cred)
                    try:
                        _raise_for(resp, cred)
                        body = await _json(resp)
                        link = _NEXT.search(resp.headers.get("Link", ""))
                    finally:
                        resp.release()
                    page = body.get("tags") if isinstance(body, dict) else None
                    tags.extend(t for t in (page or []) if isinstance(t, str) and _TAG.match(t))
                    nxt = urljoin(url, link.group(1)) if link else None
                    # The next page only from the same registry: a Link elsewhere would carry the token there.
                    url = nxt if nxt and urlsplit(nxt).netloc == urlsplit(url).netloc else None
            return tags[:limit]
        except RegistryError:
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError) as e:
            last = e
    raise Unreachable(str(last) or type(last).__name__)
