#!/usr/bin/env python3
"""Print the digest an upstream registry serves for an image tag.

Usage:
    scripts/digest.py <registry>/<repository>:<tag> [...]
    scripts/digest.py --tags <registry>/<repository>

The digest printed is the one a pull by tag resolves to: for a multi-arch
image that is the index digest, which is what images.yaml pins. It also
warns when the image has no linux/amd64 variant.

Only the standard library is used, so the script runs anywhere Python 3.9+
does, without crane or docker. Anonymous pulls only: every image in
images.yaml is public upstream.
"""

from __future__ import annotations

import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)
INDEX_TYPES = {
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
}
# Docker Hub serves under a different API host than its image references.
API_HOST = {"docker.io": "registry-1.docker.io"}


class RegistryError(Exception):
    pass


def split_ref(ref: str) -> tuple[str, str, str | None]:
    """Split registry/repo[:tag] into its parts. The registry is required."""
    registry, _, rest = ref.partition("/")
    if not rest or "." not in registry:
        raise RegistryError(f"{ref}: give the full reference, registry included")
    repo, tag = rest, None
    if ":" in rest.rsplit("/", 1)[-1]:
        repo, _, tag = rest.rpartition(":")
    return registry, repo, tag


def _token(challenge: str) -> str | None:
    params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    realm = params.pop("realm", None)
    if not realm:
        return None
    url = realm + "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=30) as resp:
        body = json.load(resp)
    return body.get("token") or body.get("access_token")


def request(registry: str, path: str, method: str = "GET") -> urllib.request.Request:
    host = API_HOST.get(registry, registry)
    url = f"https://{host}/v2/{path}"
    req = urllib.request.Request(url, method=method, headers={"Accept": ACCEPT})
    try:
        return urllib.request.urlopen(req, timeout=30)
    except urllib.error.HTTPError as err:
        if err.code != 401:
            raise RegistryError(f"{url}: HTTP {err.code}") from None
        token = _token(err.headers.get("WWW-Authenticate", ""))
        if not token:
            raise RegistryError(f"{url}: unauthorized") from None
    req.add_header("Authorization", f"Bearer {token}")
    try:
        return urllib.request.urlopen(req, timeout=30)
    except urllib.error.HTTPError as err:
        raise RegistryError(f"{url}: HTTP {err.code}") from None


def digest(ref: str) -> tuple[str, bool]:
    """Return (digest, has_linux_amd64) for registry/repo:tag."""
    registry, repo, tag = split_ref(ref)
    if not tag:
        raise RegistryError(f"{ref}: no tag")
    with request(registry, f"{repo}/manifests/{tag}") as resp:
        body = resp.read()
        media_type = resp.headers.get("Content-Type", "").split(";")[0]
        dgst = resp.headers.get("Docker-Content-Digest")
    if not dgst:
        import hashlib

        dgst = "sha256:" + hashlib.sha256(body).hexdigest()
    manifest = json.loads(body)
    media_type = manifest.get("mediaType", media_type)
    if media_type in INDEX_TYPES:
        amd64 = any(
            m.get("platform", {}).get("os") == "linux"
            and m.get("platform", {}).get("architecture") == "amd64"
            for m in manifest.get("manifests", [])
        )
    else:
        # A single-platform image: assume amd64, as every upstream here builds it.
        amd64 = True
    return dgst, amd64


def tags(ref: str) -> list[str]:
    registry, repo, _ = split_ref(ref)
    out: list[str] = []
    path = f"{repo}/tags/list?n=1000"
    while path:
        with request(registry, path) as resp:
            out.extend(json.load(resp).get("tags") or [])
            link = resp.headers.get("Link", "")
        m = re.search(r"<([^>]+)>", link)
        path = m.group(1).removeprefix("/v2/") if m else ""
    return out


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0 if argv else 2
    if argv[0] == "--tags":
        for ref in argv[1:]:
            print("\n".join(tags(ref)))
        return 0
    failed = False
    for ref in argv:
        try:
            dgst, amd64 = digest(ref)
        except RegistryError as err:
            print(f"error: {err}", file=sys.stderr)
            failed = True
            continue
        print(f"{ref}@{dgst}" if len(argv) > 1 else dgst)
        if not amd64:
            print(f"warning: {ref} has no linux/amd64 image", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
