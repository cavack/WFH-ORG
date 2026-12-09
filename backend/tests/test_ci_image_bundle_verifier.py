from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VERIFIER = ROOT / "scripts/verify_ci_image_bundle.py"
DIGEST_HELPER = ROOT / "scripts/ci_tested_image_digests.py"
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"

TESTED_TAGS = (
    "waterfallhunter-waterfall-backend",
    "waterfallhunter-frontend",
    "waterfallhunter-watchdog",
)


def _config(revision: str) -> bytes:
    """Build a minimal OCI config carrying the requested revision label."""
    return json.dumps(
        {"config": {"Labels": {"org.opencontainers.image.revision": revision}}},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def _bundle(path: Path, revision: str) -> tuple[str, str]:
    """Create a minimal docker-save style bundle for verifier tests."""
    config = _config(revision)
    digest = hashlib.sha256(config).hexdigest()
    config_name = f"blobs/sha256/{digest}"
    manifest = [{"Config": config_name, "RepoTags": ["waterfallhunter-waterfall-backend:latest"], "Layers": []}]
    with tarfile.open(path, "w") as archive:
        info = tarfile.TarInfo(config_name)
        info.size = len(config)
        archive.addfile(info, io.BytesIO(config))
        payload = json.dumps(manifest, separators=(",", ":")).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    return "waterfallhunter-waterfall-backend", f"sha256:{digest}"


def _run(bundle: Path, revision: str, image: str, digest: str) -> subprocess.CompletedProcess[str]:
    """Run the verifier with the bundle parent as the authorized root."""
    return subprocess.run(
        [
            sys.executable, str(VERIFIER),
            "--allowed-root", str(bundle.parent),
            "--bundle", str(bundle),
            "--revision", revision,
            "--image", f"{image}={digest}",
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )


def _run_many(bundle: Path, revision: str, expected: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run the verifier with one --image argument per tested image."""
    command = [
        sys.executable, str(VERIFIER),
        "--allowed-root", str(bundle.parent),
        "--bundle", str(bundle),
        "--revision", revision,
    ]
    for image, digest in expected.items():
        command += ["--image", f"{image}={digest}"]
    return subprocess.run(
        command, cwd=ROOT, text=True, capture_output=True, check=False,
    )


def _bundle_three(path: Path, revision: str) -> tuple[dict[str, str], str]:
    """Create a three-image bundle and a fake OCI index digest.

    Returns ({image name: config digest}, index digest). The index digest is
    the sha256 of an OCI index document referencing the real manifests plus a
    provenance attestation manifest — the value Docker's image ID
    (``{{.Id}}``) records when BuildKit provenance attestations are present.
    """
    manifest: list[dict[str, object]] = []
    digests: dict[str, str] = {}
    index_manifests: list[dict[str, object]] = []
    with tarfile.open(path, "w") as archive:
        for image in TESTED_TAGS:
            config = _config(revision)
            digest = hashlib.sha256(config).hexdigest()
            config_name = f"blobs/sha256/{digest}"
            info = tarfile.TarInfo(config_name)
            info.size = len(config)
            archive.addfile(info, io.BytesIO(config))
            manifest.append(
                {"Config": config_name, "RepoTags": [f"{image}:latest"], "Layers": []}
            )
            digests[image] = f"sha256:{digest}"
            index_manifests.append(
                {"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": f"sha256:{digest}", "size": len(config)}
            )
        index_manifests.append(
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": "sha256:" + "d" * 64,
                "size": 856,
                "platform": {"architecture": "unknown", "os": "unknown"},
                "annotations": {"vnd.docker.reference.type": "attestation-manifest"},
            }
        )
        payload = json.dumps(manifest, separators=(",", ":")).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    index = json.dumps(
        {"mediaType": "application/vnd.oci.image.index.v1+json", "manifests": index_manifests},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return digests, f"sha256:{hashlib.sha256(index).hexdigest()}"


def test_ci_records_portable_config_digests_from_saved_bundle(tmp_path: Path) -> None:
    """Derive config digests from the tar and verify the bundle with them."""
    revision = "a" * 40
    bundle = tmp_path / "images.tar"
    expected, index_digest = _bundle_three(bundle, revision)
    result = subprocess.run(
        [sys.executable, str(DIGEST_HELPER), "--bundle", str(bundle)],
        cwd=ROOT, text=True, capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    recorded = result.stdout.split()
    assert recorded == [expected[image] for image in TESTED_TAGS]
    assert index_digest not in recorded
    verified = _run_many(bundle, revision, expected)
    assert verified.returncode == 0, verified.stderr + verified.stdout


def test_bundle_verifier_rejects_oci_index_digest(tmp_path: Path) -> None:
    """Reject the image-ID/index digest CI used to record before this fix."""
    revision = "a" * 40
    bundle = tmp_path / "images.tar"
    expected, index_digest = _bundle_three(bundle, revision)
    assert index_digest != expected["waterfallhunter-waterfall-backend"]
    result = _run(bundle, revision, "waterfallhunter-waterfall-backend", index_digest)
    assert result.returncode != 0
    assert "bundle config digest mismatch" in result.stdout


def test_ci_recording_step_derives_digests_from_saved_bundle_not_image_id() -> None:
    """Guard the exact regression: CI must not record Docker's image ID."""
    container_job = CI_WORKFLOW.read_text(encoding="utf-8").split(
        "\n  container-validation:\n", maxsplit=1
    )[1].split("\n  repository-hygiene:\n", maxsplit=1)[0]
    assert "scripts/ci_tested_image_digests.py" in container_job
    assert "{{.Id}}" not in container_job
    assert container_job.index("docker save") < container_job.index(
        "ci_tested_image_digests.py"
    )


def test_ci_verifies_image_healthcheck_prerequisites() -> None:
    """Guard the frontend healthcheck: wget must exist in the built image."""
    frontend_dockerfile = (ROOT / "frontend" / "Dockerfile").read_text(encoding="utf-8")
    assert "apt-get install -y --no-install-recommends wget" in frontend_dockerfile
    container_job = CI_WORKFLOW.read_text(encoding="utf-8").split(
        "\n  container-validation:\n", maxsplit=1
    )[1].split("\n  repository-hygiene:\n", maxsplit=1)[0]
    assert "docker run --rm waterfallhunter-frontend which wget" in container_job
    assert (
        'docker run --rm waterfallhunter-waterfall-backend /opt/venv/bin/python -c "import urllib.request"'
        in container_job
    )


def test_bundle_verifier_accepts_portable_config_digest_and_revision(tmp_path: Path) -> None:
    """Accept a bundle whose config digest and revision match CI evidence."""
    revision = "a" * 40
    bundle = tmp_path / "images.tar"
    image, digest = _bundle(bundle, revision)
    result = _run(bundle, revision, image, digest)
    assert result.returncode == 0, result.stderr + result.stdout


def test_bundle_verifier_rejects_digest_or_revision_mismatch(tmp_path: Path) -> None:
    """Reject digest and revision evidence that does not match the bundle."""
    revision = "a" * 40
    bundle = tmp_path / "images.tar"
    image, digest = _bundle(bundle, revision)
    assert _run(bundle, revision, image, "sha256:" + "b" * 64).returncode != 0
    assert _run(bundle, "c" * 40, image, digest).returncode != 0


def test_bundle_verifier_rejects_bundle_outside_allowed_root(tmp_path: Path) -> None:
    """Reject CLI-controlled bundle paths that escape the authorized directory."""
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    bundle = tmp_path / "outside.tar"
    revision = "a" * 40
    image, digest = _bundle(bundle, revision)
    result = subprocess.run(
        [
            sys.executable, str(VERIFIER),
            "--allowed-root", str(allowed),
            "--bundle", str(bundle),
            "--revision", revision,
            "--image", f"{image}={digest}",
        ],
        cwd=ROOT, text=True, capture_output=True, check=False,
    )
    assert result.returncode == 2
    assert "outside allowed root" in result.stdout


def test_bundle_verifier_rejects_non_object_nested_config_without_traceback(tmp_path: Path) -> None:
    """Return the stable failure status for malformed nested config objects."""
    revision = "a" * 40
    bundle = tmp_path / "malformed.tar"
    config = json.dumps({"config": "invalid"}, sort_keys=True, separators=(",", ":")).encode()
    digest = hashlib.sha256(config).hexdigest()
    config_name = f"blobs/sha256/{digest}"
    manifest = [{"Config": config_name, "RepoTags": ["waterfallhunter-waterfall-backend:latest"], "Layers": []}]
    with tarfile.open(bundle, "w") as archive:
        info = tarfile.TarInfo(config_name)
        info.size = len(config)
        archive.addfile(info, io.BytesIO(config))
        payload = json.dumps(manifest, separators=(",", ":")).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    result = _run(bundle, revision, "waterfallhunter-waterfall-backend", f"sha256:{digest}")
    assert result.returncode == 2
    assert "bundle_verification=FAIL" in result.stdout
    assert "Traceback" not in result.stderr
