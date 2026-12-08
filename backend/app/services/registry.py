"""Reading image registries from the backend (anonymous access only): references and digests.

Used by the image update check (services/imageupdates.py) and the scanner's newest-database check
(services/scanner.py). Nothing here pulls anything: a tag's digest is read with a HEAD request for
its manifest, which Docker Hub doesn't count against its pull limit. Private images can't be read
(the user's registry logins are on their computer, never in the backend): they raise AuthRequired.
"""

import hashlib
import ipaddress
import re
from dataclasses import dataclass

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


class NotFound(RegistryError):
    reason = "notFound"


class RateLimited(RegistryError):
    reason = "rateLimited"


class Unreachable(RegistryError):
    reason = "unreachable"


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
    """Where Docker and Trivy fall back to plain http by themselves: localhost, loopback and private
    addresses."""
    name = host[1:].split("]", 1)[0] if host.startswith("[") else host.split(":", 1)[0]
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_private
    except ValueError:
        return False


def challenge(headers) -> dict[str, str]:
    """The fields of a registry's WWW-Authenticate challenge (realm, service, scope)."""
    return dict(re.findall(r'(\w+)="([^"]*)"', headers.get("WWW-Authenticate", "")))


async def bearer(http: aiohttp.ClientSession, headers) -> str | None:
    """An anonymous pull token for the registry's 401 challenge, or None when it offers none."""
    ch = challenge(headers)
    if not ch.get("realm"):
        return None
    params = {k: ch[k] for k in ("service", "scope") if k in ch}
    async with http.get(ch["realm"], params=params, headers={"User-Agent": USER_AGENT}) as t:
        if t.status in (401, 403):
            raise AuthRequired("the registry wants a login")
        t.raise_for_status()
        body = await t.json(content_type=None)
    return body.get("token") or body.get("access_token")


async def _ask(http: aiohttp.ClientSession, method: str, url: str, headers: dict) -> aiohttp.ClientResponse:
    """One request, with an anonymous token when the registry asks for one. The caller releases it."""
    resp = await http.request(method, url, headers=headers)
    if resp.status == 401:
        token = await bearer(http, resp.headers)
        resp.release()
        if token is None:
            raise AuthRequired("the registry wants a login")
        resp = await http.request(method, url, headers={**headers, "Authorization": f"Bearer {token}"})
    return resp


def _raise_for(resp: aiohttp.ClientResponse) -> None:
    if resp.status in (401, 403):
        raise AuthRequired("the registry wants a login")
    if resp.status == 404:
        raise NotFound("no such image or tag in the registry")
    if resp.status == 429:
        raise RateLimited("the registry's rate limit was reached")
    if resp.status >= 400:
        raise Unreachable(f"the registry answered {resp.status}")


async def get_manifest(http: aiohttp.ClientSession, url: str, accept: str) -> dict:
    """GET a manifest by its full URL (scanner's database artifacts)."""
    resp = await _ask(http, "GET", url, {"Accept": accept, "User-Agent": USER_AGENT})
    try:
        resp.raise_for_status()
        return await resp.json(content_type=None)
    finally:
        resp.release()


async def remote_digest(ref: Ref, http: aiohttp.ClientSession) -> str:
    """The digest the registry has for the reference's tag now. Raises RegistryError."""
    if not ref.tag:
        raise NotFound("the reference has no tag")
    schemes = ("https", "http") if http_allowed(ref.api_host) else ("https",)
    headers = {"Accept": MANIFEST_TYPES, "User-Agent": USER_AGENT}
    last: Exception | None = None
    for scheme in schemes:
        url = f"{scheme}://{ref.api_host}/v2/{ref.repo}/manifests/{ref.tag}"
        try:
            resp = await _ask(http, "HEAD", url, headers)
            try:
                _raise_for(resp)
                digest = resp.headers.get("Docker-Content-Digest")
            finally:
                resp.release()
            if digest:
                return digest
            # A registry that doesn't name the digest in a HEAD answer: the manifest's own sha256.
            resp = await _ask(http, "GET", url, headers)
            try:
                _raise_for(resp)
                return resp.headers.get("Docker-Content-Digest") or "sha256:" + hashlib.sha256(await resp.read()).hexdigest()
            finally:
                resp.release()
        except RegistryError:
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError) as e:
            last = e
    raise Unreachable(str(last) or type(last).__name__)
