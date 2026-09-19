#!/usr/bin/env python3
"""Provision the exact AMT-APC source revision and verified APC checkpoint.

This script deliberately does not install Python dependencies. Install the
project's ``[amt_apc]`` extra first, then use this script from the Make target
or Dockerfile to place the non-packaged upstream source and its model asset in
one explicit location.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import tempfile
import urllib.request
from pathlib import Path

UPSTREAM_REPOSITORY = "https://github.com/310hz/amt-apc.git"
UPSTREAM_REVISION = "78c1afbbfc9460cf477b526bbd226e0b0a033f36"
CHECKPOINT_URL = "https://github.com/310hz/amt-apc/releases/download/beta/apc.pth"
CHECKPOINT_SHA256 = "78ebe9a28d65ec3849132adef6c38de599692abed0ae00191753a5032554fe7b"


def _run(*command: str, cwd: Path | None = None) -> str:
    return subprocess.run(
        command,
        cwd=cwd,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()


def _checkout_source(root: Path) -> None:
    if root.exists() and not (root / ".git").is_dir():
        raise RuntimeError(
            f"Refusing to overwrite non-git AMT-APC directory: {root}"
        )
    if not root.exists():
        root.parent.mkdir(parents=True, exist_ok=True)
        _run("git", "clone", "--no-checkout", UPSTREAM_REPOSITORY, str(root))

    _run("git", "fetch", "--depth", "1", "origin", UPSTREAM_REVISION, cwd=root)
    _run("git", "checkout", "--detach", UPSTREAM_REVISION, cwd=root)
    actual = _run("git", "rev-parse", "HEAD", cwd=root)
    if actual != UPSTREAM_REVISION:
        raise RuntimeError(
            f"AMT-APC revision mismatch: expected {UPSTREAM_REVISION}, got {actual}"
        )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _download_checkpoint(root: Path) -> Path:
    destination = root / "models" / "params" / "apc.pth"
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_file() and _sha256(destination) == CHECKPOINT_SHA256:
        print(f"AMT-APC checkpoint already verified: {destination}")
        return destination

    fd, tmp_name = tempfile.mkstemp(
        prefix="apc.", suffix=".pth", dir=destination.parent,
    )
    try:
        with (
            os.fdopen(fd, "wb") as target,
            urllib.request.urlopen(CHECKPOINT_URL, timeout=120) as response,
        ):
            while block := response.read(1024 * 1024):
                target.write(block)
        temporary = Path(tmp_name)
        actual = _sha256(temporary)
        if actual != CHECKPOINT_SHA256:
            raise RuntimeError(
                "AMT-APC checkpoint checksum mismatch: "
                f"expected {CHECKPOINT_SHA256}, got {actual}"
            )
        temporary.replace(destination)
    finally:
        Path(tmp_name).unlink(missing_ok=True)
    print(f"AMT-APC checkpoint verified: {destination}")
    return destination


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        required=True,
        help="directory in which to provision the upstream source and checkpoint",
    )
    args = parser.parse_args()
    root = args.root.expanduser().resolve()
    _checkout_source(root)
    _download_checkpoint(root)
    print(f"AMT-APC source revision verified: {UPSTREAM_REVISION}")
    print(f"Set OHSHEET_AMT_APC_ROOT={root} before starting Oh Sheet.")


if __name__ == "__main__":
    main()
