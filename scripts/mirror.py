#!/usr/bin/env python3
"""Check and mirror the images listed in images.yaml.

Usage:
    scripts/mirror.py validate          check images.yaml offline
    scripts/mirror.py check             also compare each pinned digest with upstream
    scripts/mirror.py sync              also verify signatures and copy to the mirror

`sync` needs crane and cosign on PATH and a login to ghcr.io with write
access to the mirror packages. For each image it:

  1. resolves the upstream tag and stops, copying nothing, when the digest
     differs from images.yaml (drift);
  2. verifies upstream's signature on source@digest against the identity
     pinned under `signers`, when the image has a signer;
  3. copies source@digest to <mirror>/<source>:<tag> with crane, which
     copies the index and every platform verbatim, so the digest is kept.
     A copy that GHCR answers with DENIED is retried after 10 s and 30 s:
     GHCR creates a new package on the first push, but may not yet let the
     workflow token write its first manifest;
  4. resolves the mirrored tag anonymously, which proves the package is
     public and serves the pinned digest.

An image that fails a step is reported and skipped; the others go on. The
exit status is 1 if any image failed. With --report FILE, a Markdown table
of the results is written to FILE (and appended to $GITHUB_STEP_SUMMARY when
that is set).
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import digest as registry  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MIRROR = "ghcr.io/origincloudhq/mirror"
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
SOURCE_RE = re.compile(r"^[a-z0-9.-]+\.[a-z]{2,}(:[0-9]+)?(/[a-z0-9]+([._-][a-z0-9]+)*)+$")
TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
SIGNER_FIELDS = {
    "format",
    "issuer",
    "identity",
    "identity-regexp",
    "key",
    "signature-digest-algorithm",
    "ignore-tlog",
}
# Waits before the retries of a copy that the registry denied.
COPY_RETRY_DELAYS = (10, 30)
DENIED_RE = re.compile(r"\bDENIED\b")


class ConfigError(Exception):
    pass


@dataclass
class Image:
    source: str
    tag: str
    digest: str
    signer: str | None

    @property
    def ref(self) -> str:
        return f"{self.source}:{self.tag}"

    @property
    def pinned(self) -> str:
        return f"{self.source}@{self.digest}"

    def target(self, mirror: str) -> str:
        return f"{mirror}/{self.source}:{self.tag}"


@dataclass
class Result:
    image: Image
    status: str = "ok"
    detail: str = ""
    failed: bool = False

    def fail(self, status: str, detail: str) -> "Result":
        self.status, self.detail, self.failed = status, detail, True
        return self


@dataclass
class Config:
    signers: dict[str, dict] = field(default_factory=dict)
    images: list[Image] = field(default_factory=list)


def load(path: Path) -> Config:
    """Read images.yaml and reject anything the workflow must not act on."""
    data = yaml.safe_load(path.read_text())
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a mapping")
    errors: list[str] = []

    signers = data.get("signers") or {}
    for name, signer in signers.items():
        where = f"signers.{name}"
        unknown = set(signer) - SIGNER_FIELDS
        if unknown:
            errors.append(f"{where}: unknown fields {sorted(unknown)}")
        if signer.get("format") not in ("legacy", "bundle"):
            errors.append(f"{where}: format must be legacy or bundle")
        if "key" in signer:
            if not (ROOT / signer["key"]).is_file():
                errors.append(f"{where}: key {signer['key']} not found")
        else:
            if not signer.get("issuer"):
                errors.append(f"{where}: keyless signer needs issuer")
            if bool(signer.get("identity")) == bool(signer.get("identity-regexp")):
                errors.append(f"{where}: give exactly one of identity, identity-regexp")

    images: list[Image] = []
    seen: set[str] = set()
    for i, entry in enumerate(data.get("images") or []):
        where = f"images[{i}]"
        unknown = set(entry) - {"source", "tag", "digest", "signer"}
        if unknown:
            errors.append(f"{where}: unknown fields {sorted(unknown)}")
        source = str(entry.get("source", ""))
        tag = str(entry.get("tag", ""))
        dgst = str(entry.get("digest", ""))
        signer = entry.get("signer")
        where = f"{where} ({source}:{tag})"
        if not SOURCE_RE.match(source):
            errors.append(f"{where}: source must be registry/repository, without tag or digest")
        if not TAG_RE.match(tag):
            errors.append(f"{where}: missing or invalid tag")
        elif tag == "latest":
            errors.append(f"{where}: `latest` is not a pin")
        if not DIGEST_RE.match(dgst):
            errors.append(f"{where}: digest must be sha256:<64 hex>")
        if signer is not None and signer not in signers:
            errors.append(f"{where}: unknown signer {signer!r}")
        if f"{source}:{tag}" in seen:
            errors.append(f"{where}: listed twice")
        seen.add(f"{source}:{tag}")
        images.append(Image(source, tag, dgst, signer))

    if not images:
        errors.append("no images listed")
    if errors:
        raise ConfigError("\n".join(errors))
    return Config(signers, images)


def check_upstream(image: Image, result: Result) -> bool:
    """Compare the upstream tag with the pin. False when the image must not be copied."""
    try:
        upstream, amd64 = registry.digest(image.ref)
    except (registry.RegistryError, OSError) as err:
        result.fail("upstream error", str(err))
        return False
    if upstream != image.digest:
        result.fail("drift", f"upstream {image.ref} is now {upstream}, pinned {image.digest}")
        return False
    if not amd64:
        result.fail("no amd64", f"{image.pinned} has no linux/amd64 image")
        return False
    return True


def cosign_args(signer: dict) -> list[str]:
    args = ["cosign", "verify", "--output", "text"]
    args.append(f"--new-bundle-format={'true' if signer['format'] == 'bundle' else 'false'}")
    if "key" in signer:
        args += ["--key", str(ROOT / signer["key"])]
    else:
        args += ["--certificate-oidc-issuer", signer["issuer"]]
        if signer.get("identity"):
            args += ["--certificate-identity", signer["identity"]]
        else:
            args += ["--certificate-identity-regexp", signer["identity-regexp"]]
    if signer.get("signature-digest-algorithm"):
        args += ["--signature-digest-algorithm", signer["signature-digest-algorithm"]]
    if signer.get("ignore-tlog"):
        args.append("--insecure-ignore-tlog=true")
    return args


def run(args: list[str]) -> tuple[bool, str]:
    proc = subprocess.run(args, capture_output=True, text=True)
    out = (proc.stderr or proc.stdout).strip().splitlines()
    return proc.returncode == 0, out[-1] if out else ""


def retryable(out: str) -> bool:
    """Whether a failed copy is worth retrying.

    Only the registry's DENIED error is: GHCR creates a package when its first
    blobs are pushed, but may not yet grant the workflow token write access
    for the first manifest PUT. Anything else (a digest mismatch, a network
    error) fails the image at once.
    """
    return bool(DENIED_RE.search(out))


def copy(
    image: Image,
    target: str,
    delays: tuple[int, ...] = COPY_RETRY_DELAYS,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    """crane copy source@digest to target, retrying a denied push after each of delays."""
    args = ["crane", "copy", image.pinned, target]
    attempts = len(delays) + 1
    for attempt, wait in enumerate(delays, start=1):
        ok, out = run(args)
        if ok or not retryable(out):
            return ok, out
        print(f"retry {image.ref} attempt {attempt + 1}/{attempts} in {wait}s: {out}", flush=True)
        sleep(wait)
    return run(args)


def mirrored_digest(target: str) -> str | None:
    """The digest the mirror serves anonymously, or None if it serves nothing."""
    try:
        return registry.digest(target)[0]
    except (registry.RegistryError, OSError):
        return None


def sync(cfg: Config, image: Image, result: Result, mirror: str) -> None:
    if not check_upstream(image, result):
        return
    if image.signer:
        ok, out = run(cosign_args(cfg.signers[image.signer]) + [image.pinned])
        if not ok:
            result.fail("signature", f"cosign verify failed: {out}")
            return
    target = image.target(mirror)
    if mirrored_digest(target) == image.digest:
        result.detail = "already mirrored"
        return
    ok, out = copy(image, target)
    if not ok:
        result.fail("copy failed", out)
        return
    served = mirrored_digest(target)
    if served is None:
        package = image.source.replace("/", "%2F")
        result.fail(
            "not public",
            f"copied, but {target} is not readable anonymously: make the package "
            f"public at https://github.com/orgs/origincloudhq/packages/container/"
            f"mirror%2F{package}/settings",
        )
    elif served != image.digest:
        result.fail("copy failed", f"{target} serves {served}, expected {image.digest}")
    else:
        result.status, result.detail = "copied", ""


def report(results: list[Result], mode: str) -> str:
    failed = [r for r in results if r.failed]
    lines = [
        f"## Image mirror: {mode}",
        "",
        f"{len(results)} images, {len(failed)} failed.",
        "",
        "| Image | Status | Detail |",
        "|---|---|---|",
    ]
    for r in sorted(results, key=lambda r: (not r.failed, r.image.ref)):
        detail = r.detail.replace("|", "\\|")
        lines.append(f"| `{r.image.ref}` | {'**' + r.status + '**' if r.failed else r.status} | {detail} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=["validate", "check", "sync"])
    parser.add_argument("--file", type=Path, default=ROOT / "images.yaml")
    parser.add_argument("--mirror", default=os.environ.get("MIRROR", DEFAULT_MIRROR))
    parser.add_argument("--report", type=Path, help="write a Markdown report here")
    args = parser.parse_args(argv)

    try:
        cfg = load(args.file)
    except ConfigError as err:
        print(f"{args.file}:\n{err}", file=sys.stderr)
        return 1
    if args.mode == "validate":
        print(f"{len(cfg.images)} images, {len(cfg.signers)} signers: ok")
        return 0

    results = []
    for image in cfg.images:
        result = Result(image)
        if args.mode == "check":
            check_upstream(image, result)
        else:
            sync(cfg, image, result, args.mirror)
        mark = "FAIL" if result.failed else "ok  "
        print(f"{mark} {image.ref} {result.status} {result.detail}".rstrip(), flush=True)
        results.append(result)

    text = report(results, args.mode)
    if args.report:
        args.report.write_text(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write(text)
    return 1 if any(r.failed for r in results) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
