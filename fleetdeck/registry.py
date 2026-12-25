"""Asks image registries whether a tag now points at something other than what a machine has, without pulling.

Runs inside the dashboard's container, never on a machine. For ``registry/repo:tag`` it sends
``HEAD /v2/<repo>/manifests/<tag>`` and reads ``Docker-Content-Digest``, which is the digest of the manifest
list (or manifest) that ``docker pull`` would store in the image's RepoDigests. If that digest is among the
machine's RepoDigests the image is current, otherwise a newer one exists.

Only answers it can stand behind: images pinned by digest, images built on the machine (no RepoDigests),
registries that need a login and network errors are "unknown", never "update". The caller then falls back to
pulling where that makes sense.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlencode

import httpx

log = logging.getLogger(__name__)

ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
DOCKER_HUB = "registry-1.docker.io"
_HUB_NAMES = {"docker.io", "index.docker.io", "registry-1.docker.io", "registry.hub.docker.com"}
TIMEOUT = 15.0
# Waits before the 2nd, 3rd and 4th try of a request that got 429 or a 5xx.
RETRY_DELAYS = (1.0, 5.0, 15.0)
RESULT_TTL = 300.0  # the same tag asked about by several machines is looked up once
MAX_PARALLEL = 8
_PARAMS = re.compile(r'(\w+)="([^"]*)"')
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")

Reason = Literal["", "pinned", "local", "auth", "error"]


@dataclass(frozen=True)
class Verdict:
    status: Literal["current", "update", "unknown"]
    # Why it is unknown: pinned (by digest), local (no registry digest), auth (private or not found),
    # error (network, rate limit, odd answer).
    reason: Reason = ""
    note: str = ""

    @property
    def can_pull_instead(self) -> bool:
        """Pulling on the machine may settle it (it has the machine's own registry login and network)."""
        return self.status == "unknown" and self.reason in ("auth", "error")


class RegistryError(Exception):
    def __init__(self, reason: Reason, note: str):
        super().__init__(note)
        self.reason, self.note = reason, note


def parse_ref(image: str) -> tuple[str, str, str | None, str | None]:
    """(registry host, repository, tag, pinned digest) of an image reference. Docker Hub gets ``library/`` for
    official images. No tag means ``latest``."""
    ref, _, pinned = image.partition("@")
    first, sep, rest = ref.partition("/")
    if sep and ("." in first or ":" in first or first == "localhost"):
        host, path = first, rest
    else:
        host, path = "docker.io", ref
    name, tag = path, "latest"
    last = path.rsplit("/", 1)[-1]
    if ":" in last:
        name, tag = path.rsplit(":", 1)
    if host in _HUB_NAMES:
        host = DOCKER_HUB
        if "/" not in name:
            name = f"library/{name}"
    return host, name, tag, pinned or None


class RegistryClient:
    def __init__(self, client: httpx.AsyncClient | None = None):
        self.client = client or httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True)
        self._tokens: dict[tuple[str, str, str], tuple[str, float]] = {}
        self._results: dict[tuple[str, str, str], tuple[str, float]] = {}
        self._manifests: dict[tuple[str, str, str], tuple[set[str], float]] = {}
        self._configs: dict[tuple[str, str, str], tuple[set[str] | None, float]] = {}
        self._sem = asyncio.Semaphore(MAX_PARALLEL)

    async def aclose(self) -> None:
        await self.client.aclose()

    async def check(
        self,
        image: str,
        repo_digests: list[str],
        image_id: str = "",
        platform: str = "",
        container_id: str = "",
        manifest_id: str = "",
    ) -> Verdict:
        """Is what the machine runs current (``repo_digests``: the tag's RepoDigests)?

        ``image_id`` and ``platform`` (``os/arch[/variant]``) are the tag's local image ID and platform. They let a
        digest mismatch be settled the way Watchtower and What's Up Docker do: by comparing the image itself (its
        config digest) with the registry's manifest for this platform, which no image store can disagree about.

        ``container_id`` is the image ID the **running container** was made from. When given, the answer is about
        that image, not merely about the tag: a pulled-but-not-recreated container stays an update, while an image
        store that records the index or platform digest in a different place still counts as current.

        ``manifest_id`` is the platform manifest that container was made from (containerd store). If the tag still
        lists it, the content is the same even though the index moved, and Compose will not recreate it."""
        host, repo, tag, pinned = parse_ref(image)
        if pinned:
            return Verdict("unknown", "pinned", "pinned by digest: the tag is not followed")
        tag_ids = {d.partition("@")[2] for d in repo_digests if "@" in d}
        if not tag_ids:
            return Verdict("unknown", "local", "built on the machine or not from a registry: no digest to compare")
        # The tag's RepoDigests describe the tag; the container can be older than it. Prefer the container's
        # own ID when the caller has it, so we answer the question the badge asks.
        local = {container_id} if container_id else tag_ids
        if manifest_id:
            local.add(manifest_id)
        try:
            remote = await self.remote_digest(host, repo, tag)
        except RegistryError as e:
            return Verdict("unknown", e.reason, e.note)
        if remote in local:
            return Verdict("current")
        # A multi-platform tag's HEAD digest is the index. Some image stores put only the platform
        # manifest digest in RepoDigests, which made every current multi-platform image look behind.
        if local & await self.platform_digests(host, repo, tag):
            return Verdict("current")
        compare = container_id or image_id
        if not compare:
            return Verdict("update")
        # Still different: compare the image content. Anything unclear is "unknown", which pulls on the machine
        # (authoritative) instead of raising a false "update available" that no update can clear.
        try:
            same = await self._same_image(host, repo, tag, compare, platform)
        except RegistryError as e:
            return Verdict("unknown", e.reason, e.note)
        if same is None:
            return Verdict("unknown", "error", "could not match the registry's image to this machine's platform")
        return Verdict("current") if same else Verdict("update")

    async def _same_image(self, host: str, repo: str, tag: str, image_id: str, platform: str) -> bool | None:
        """Does the registry's image for ``platform`` have the local ``image_id``? ``None``: cannot tell."""
        key = (host, repo, f"{tag}|{platform}")
        cached = self._configs.get(key)
        if cached and time.monotonic() - cached[1] < RESULT_TTL:
            ids = cached[0]
        else:
            ids = await self._platform_ids(host, repo, tag, platform)
            self._configs[key] = (ids, time.monotonic())
        if ids is None:
            return None
        return image_id in ids

    async def _get_json(self, host: str, repo: str, ref: str) -> tuple[dict, str]:
        url = f"https://{host}/v2/{repo}/manifests/{ref}"
        headers = {"Accept": ACCEPT}
        r = await self._request(url, headers, "GET")
        if r.status_code == 401:
            token = await self._token(host, repo, r.headers.get("www-authenticate", ""))
            r = await self._request(url, {**headers, "Authorization": f"Bearer {token}"}, "GET")
        if r.status_code != 200 or len(r.content) > 2_000_000:
            raise RegistryError("error", f"{host} answered {r.status_code} for a manifest")
        try:
            data = r.json()
        except ValueError:
            raise RegistryError("error", f"{host} sent an unreadable manifest") from None
        if not isinstance(data, dict):
            raise RegistryError("error", f"{host} sent an unreadable manifest")
        return data, r.headers.get("docker-content-digest", "")

    async def _platform_ids(self, host: str, repo: str, tag: str, platform: str) -> set[str] | None:
        """Every ID the registry's image for ``platform`` can have locally: its config digest (classic image
        store) and its manifest digest (containerd store). ``None`` when the platform is not found."""
        data, header = await self._get_json(host, repo, tag)
        ids: set[str] = set()
        manifest = data
        manifest_digest = header if _DIGEST.match(header) else ""
        manifests = data.get("manifests")
        if isinstance(manifests, list):
            want = platform.split("/")
            chosen = None
            for item in manifests[:100]:
                p = item.get("platform") if isinstance(item, dict) else None
                if not isinstance(p, dict) or not isinstance(item.get("digest"), str):
                    continue
                if not _DIGEST.match(item["digest"]):
                    continue
                if len(want) >= 2 and (p.get("os"), p.get("architecture")) == (want[0], want[1]):
                    variant = want[2] if len(want) > 2 else ""
                    if not variant or not p.get("variant") or p.get("variant") == variant:
                        chosen = item["digest"]
                        break
            if chosen is None:
                return None
            manifest_digest = chosen
            manifest, _ = await self._get_json(host, repo, chosen)
        if manifest_digest:
            ids.add(manifest_digest)
        config = manifest.get("config")
        digest = config.get("digest") if isinstance(config, dict) else None
        if isinstance(digest, str) and _DIGEST.match(digest):
            ids.add(digest)
        return ids or None

    async def platform_digests(self, host: str, repo: str, tag: str) -> set[str]:
        """The platform manifest digests listed by a multi-platform tag; empty for a single manifest."""
        key = (host, repo, tag)
        cached = self._manifests.get(key)
        if cached and time.monotonic() - cached[1] < RESULT_TTL:
            return cached[0]
        try:
            digests = await self._manifest_digests(host, repo, tag)
        except RegistryError:
            return set()
        self._manifests[key] = (digests, time.monotonic())
        return digests

    async def _manifest_digests(self, host: str, repo: str, tag: str) -> set[str]:
        url = f"https://{host}/v2/{repo}/manifests/{tag}"
        headers = {"Accept": ACCEPT}
        r = await self._request(url, headers, "GET")
        if r.status_code == 401:
            token = await self._token(host, repo, r.headers.get("www-authenticate", ""))
            r = await self._request(url, {**headers, "Authorization": f"Bearer {token}"}, "GET")
        if r.status_code != 200 or len(r.content) > 2_000_000:
            return set()
        try:
            data = r.json()
        except ValueError:
            return set()
        manifests = data.get("manifests") if isinstance(data, dict) else None
        if not isinstance(manifests, list):
            return set()
        found = {
            item["digest"]
            for item in manifests[:100]
            if isinstance(item, dict) and isinstance(item.get("digest"), str) and _DIGEST.match(item["digest"])
        }
        # Some registries answer HEAD with a platform manifest but GET with the index. The header
        # digest lets a local index digest match that case too.
        header = r.headers.get("docker-content-digest", "")
        if _DIGEST.match(header):
            found.add(header)
        return found

    async def remote_digest(self, host: str, repo: str, tag: str) -> str:
        key = (host, repo, tag)
        cached = self._results.get(key)
        if cached and time.monotonic() - cached[1] < RESULT_TTL:
            return cached[0]
        async with self._sem:
            digest = await self._head(host, repo, tag)
        self._results[key] = (digest, time.monotonic())
        return digest

    async def _head(self, host: str, repo: str, tag: str) -> str:
        url = f"https://{host}/v2/{repo}/manifests/{tag}"
        headers = {"Accept": ACCEPT}
        r = await self._request(url, headers)
        if r.status_code == 401:
            token = await self._token(host, repo, r.headers.get("www-authenticate", ""))
            r = await self._request(url, {**headers, "Authorization": f"Bearer {token}"})
        if r.status_code in (401, 403, 404):
            raise RegistryError("auth", f"{host} says {r.status_code}: private, needs a login, or not found")
        if r.status_code != 200:
            raise RegistryError("error", f"{host} answered {r.status_code}")
        digest = r.headers.get("docker-content-digest", "")
        if not _DIGEST.match(digest):
            raise RegistryError("error", f"{host} did not give a manifest digest")
        return digest

    async def _request(self, url: str, headers: dict[str, str], method: str = "HEAD") -> httpx.Response:
        """One request, tried again after 1, 5 and 15 s while the registry says 429 or 5xx."""
        for attempt in range(len(RETRY_DELAYS) + 1):
            try:
                r = await self.client.request(method, url, headers=headers)
            except httpx.HTTPError as e:
                raise RegistryError("error", f"could not reach the registry: {str(e) or type(e).__name__}") from None
            if (r.status_code == 429 or r.status_code >= 500) and attempt < len(RETRY_DELAYS):
                await asyncio.sleep(RETRY_DELAYS[attempt])
                continue
            return r
        raise AssertionError("unreachable")  # pragma: no cover

    async def _token(self, host: str, repo: str, challenge: str) -> str:
        scheme, _, params = challenge.partition(" ")
        if scheme.lower() != "bearer":
            raise RegistryError("auth", f"{host} wants a login")
        p = dict(_PARAMS.findall(params))
        realm = p.get("realm", "")
        if not realm.startswith("https://"):
            raise RegistryError("error", f"{host} sent an unusable token address")
        service, scope = p.get("service", ""), p.get("scope") or f"repository:{repo}:pull"
        key = (realm, service, scope)
        cached = self._tokens.get(key)
        if cached and cached[1] > time.monotonic():
            return cached[0]
        query = urlencode([(k, v) for k, v in (("service", service), ("scope", scope)) if v])
        r = await self._request(f"{realm}?{query}", {}, "GET")
        if r.status_code in (401, 403):
            raise RegistryError("auth", f"{host} wants a login")
        if r.status_code != 200:
            raise RegistryError("error", f"{host} token service answered {r.status_code}")
        try:
            body = r.json()
            token = body.get("token") or body["access_token"]
            ttl = float(body.get("expires_in") or 60)
        except (ValueError, KeyError, AttributeError, TypeError):
            raise RegistryError("error", f"{host} token service gave an unusable answer") from None
        self._tokens[key] = (token, time.monotonic() + max(ttl - 10, 5))
        return token
