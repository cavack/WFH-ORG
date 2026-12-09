#!/usr/bin/env python3
"""Print portable config digests for the CI-tested images from a docker-save bundle.

CI must record the CONFIG digest of each tested image, not Docker's image ID.
With BuildKit provenance attestations the built image is an OCI index, so
``docker image inspect --format '{{.Id}}'`` returns the index digest, which
never matches the config digest the deploy verifier pins
(``scripts/verify_ci_image_bundle.py`` requires the tar manifest's Config
entry to be the expected digest and hashes the config bytes). Deriving the
digests from the saved tar's ``manifest.json`` Config entries makes the
recorded value agree with the verifier by construction.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tarfile
from pathlib import Path

TESTED_IMAGES = (
    ("waterfallhunter-waterfall-backend", "backend"),
    ("waterfallhunter-frontend", "frontend"),
    ("waterfallhunter-watchdog", "watchdog"),
)

_CONFIG_NAME_RE = re.compile(r"^(?:blobs/sha256/)?([0-9a-f]{64})(?:\.json)?$")


def config_digests(bundle: Path) -> dict[str, str]:
    """Return {short name: sha256:<config digest>} for the tested images."""
    wanted = {f"{image}:latest": name for image, name in TESTED_IMAGES}
    digests: dict[str, str] = {}
    with tarfile.open(bundle, "r") as archive:
        manifest_file = archive.extractfile("manifest.json")
        if manifest_file is None:
            raise ValueError("bundle manifest.json missing")
        manifest = json.load(manifest_file)
        if not isinstance(manifest, list):
            raise ValueError("bundle manifest is invalid")
        for item in manifest:
            if not isinstance(item, dict):
                raise ValueError("bundle manifest is invalid")
            for tag in item.get("RepoTags") or []:
                name = wanted.get(tag)
                if name is None:
                    continue
                if name in digests:
                    raise ValueError(f"bundle repository tag duplicated: {tag}")
                config = str(item.get("Config") or "")
                match = _CONFIG_NAME_RE.fullmatch(config)
                if match is None:
                    raise ValueError(f"bundle config name invalid for {tag}")
                digests[name] = f"sha256:{match.group(1)}"
    missing = sorted({name for _, name in TESTED_IMAGES} - set(digests))
    if missing:
        raise ValueError(f"bundle config digest missing for: {','.join(missing)}")
    return digests


def main(argv: list[str] | None = None) -> int:
    """Print backend, frontend, and watchdog config digests in that order."""
    parser = argparse.ArgumentParser(
        description="Print config digests for the CI-tested images."
    )
    parser.add_argument("--bundle", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        digests = config_digests(args.bundle)
    except (OSError, tarfile.TarError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    print(digests["backend"], digests["frontend"], digests["watchdog"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
