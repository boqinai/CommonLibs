#!/usr/bin/env python3
import argparse
import hashlib
import logging
import os
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlparse

UPDATE_CENTER = "https://api.boqinai.com/updatecenter"
APK_MIME = "application/vnd.android.package-archive"
LOGGER = logging.getLogger("release_tool")


@dataclass(frozen=True)
class ReleaseArtifact:
    apk: Path
    app_name: str
    version: str


@dataclass(frozen=True)
class PublishResult:
    publisher: str
    detail: str


class ProjectInspector:
    def __init__(self, project: Path):
        self.project = project.resolve()

    def version(self) -> str:
        return read_version(self.project)

    def app_name(self) -> str:
        return read_app_name(self.project)


class Builder(Protocol):
    def build(self, project: Path, app_name: str, version: str) -> Path: ...


class FlutterBuilder:
    def build(self, project: Path, app_name: str, version: str) -> Path:
        return build_apk(project, app_name, version)


class Publisher(Protocol):
    def prepare(self, artifact: ReleaseArtifact) -> None: ...

    def publish(self, artifact: ReleaseArtifact) -> PublishResult: ...


class GitHubPublisher:
    def __init__(self, repo: str, notes: str):
        self.repo = repo
        self.notes = notes

    def prepare(self, artifact: ReleaseArtifact) -> None:
        if not self.repo.strip():
            raise ValueError("GitHub repository must not be empty")
        if shutil.which("gh") is None:
            raise FileNotFoundError("gh")

    def publish(self, artifact: ReleaseArtifact) -> PublishResult:
        publish_github(artifact.apk, self.repo, artifact.version, self.notes)
        return PublishResult("github", self.repo)


class UpdateCenterPublisher:
    def __init__(self, args: argparse.Namespace, token: str):
        self.args = args
        self.token = token

    def prepare(self, artifact: ReleaseArtifact) -> None:
        validate_release_options(self.args)
        validate_token(self.token)
        if shutil.which("curl") is None:
            raise FileNotFoundError("curl")

    def publish(self, artifact: ReleaseArtifact) -> PublishResult:
        command, headers = update_center_request(
            artifact.apk,
            artifact.app_name,
            self.args,
            self.token,
            version=artifact.version,
        )
        subprocess.run(command, input=headers, text=True, check=True)
        return PublishResult("update_center", self.args.update_center)


class ReleasePipeline:
    def __init__(
        self,
        inspector: ProjectInspector,
        builder: Builder,
        publishers: list[Publisher],
    ):
        self.inspector = inspector
        self.builder = builder
        self.publishers = publishers
        self.results: list[PublishResult] = []

    def run(self, apk: Path | None = None, app_name: str | None = None) -> ReleaseArtifact:
        self.results = []
        version = self.inspector.version()
        resolved_name = app_name or self.inspector.app_name()
        artifact_path = apk or self.builder.build(
            self.inspector.project, resolved_name, version
        )
        if not artifact_path.is_file():
            raise FileNotFoundError(artifact_path)
        artifact = ReleaseArtifact(artifact_path, resolved_name, version)
        for publisher in self.publishers:
            publisher.prepare(artifact)
        for publisher in self.publishers:
            result = publisher.publish(artifact)
            self.results.append(result)
            LOGGER.info("Published to %s (%s)", result.publisher, result.detail)
        return artifact


def validate_release_options(args: argparse.Namespace) -> None:
    uri = urlparse(args.update_center)
    loopback = uri.hostname in {"localhost", "127.0.0.1", "::1"}
    if not uri.hostname or (uri.scheme != "https" and not (uri.scheme == "http" and loopback)):
        raise ValueError("update center must use HTTPS (HTTP is allowed only for localhost)")
    if not 0 <= args.rollout <= 100:
        raise ValueError("rollout must be between 0 and 100")
    if args.min_version < 0:
        raise ValueError("min-version must be non-negative")


def read_version(project: Path) -> str:
    match = re.search(
        r"^version:\s*([^\s]+)\s*$",
        (project / "pubspec.yaml").read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    if not match:
        raise ValueError("pubspec.yaml does not contain a version")
    return match.group(1).strip("'\"")


def read_app_name(project: Path) -> str:
    manifest = project / "android/app/src/main/AndroidManifest.xml"
    application = ET.parse(manifest).getroot().find("application")
    if application is None:
        raise ValueError("AndroidManifest.xml does not contain an application")
    label = application.get("{http://schemas.android.com/apk/res/android}label")
    if label and label.startswith("@string/"):
        resource_name = label.removeprefix("@string/")
        strings_file = project / "android/app/src/main/res/values/strings.xml"
        if strings_file.is_file():
            root = ET.parse(strings_file).getroot()
            resource = root.find(f"string[@name='{resource_name}']")
            if resource is not None and resource.text and resource.text.strip():
                return resource.text.strip()
    if not label or label.startswith("@"):
        raise ValueError("pass --app-name when the manifest label is a resource")
    return label


def build_apk(project: Path, app_name: str, version: str) -> Path:
    subprocess.run(
        [
            "flutter",
            "build",
            "apk",
            "--release",
            "--split-per-abi",
            "--target-platform",
            "android-arm64",
        ],
        cwd=project,
        check=True,
    )
    source = project / "build/app/outputs/flutter-apk/app-arm64-v8a-release.apk"
    safe_name = re.sub(r"[^\w.-]+", "_", app_name).strip("_") or "app"
    target = source.with_name(f"{safe_name}-{version}.apk")
    shutil.copy2(source, target)
    return target


def publish_github(apk: Path, repo: str, version: str, notes: str) -> None:
    normalized_version = version.lstrip("vV")
    tag = f"v{normalized_version}"
    exists = subprocess.run(
        ["gh", "release", "view", tag, "--repo", repo],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    ).returncode == 0
    if exists:
        command = [
            "gh",
            "release",
            "upload",
            tag,
            str(apk),
            "--repo",
            repo,
            "--clobber",
        ]
    else:
        command = [
            "gh",
            "release",
            "create",
            tag,
            str(apk),
            "--repo",
            repo,
            "--title",
            f"Version {normalized_version}",
            "--notes",
            notes or f"Release v{normalized_version}",
        ]
    subprocess.run(command, check=True)


def update_center_request(
    apk: Path,
    app_name: str,
    args: argparse.Namespace,
    token: str,
    *,
    version: str | None = None,
) -> tuple[list[str], str]:
    validate_release_options(args)
    endpoint = f"{args.update_center.rstrip('/')}/api/v1/releases"
    command = [
        "curl",
        "--fail-with-body",
        "--silent",
        "--show-error",
        "-H",
        "@-",
        "-X",
        "POST",
        endpoint,
        "-F",
        f"apk=@{apk};type={APK_MIME}",
        "--form-string",
        f"channel={args.channel}",
        "--form-string",
        f"release_notes={args.notes}",
        "--form-string",
        f"force_update={str(args.force).lower()}",
        "--form-string",
        f"rollout_percent={args.rollout}",
        "--form-string",
        f"min_supported_version_code={args.min_version}",
        "--form-string",
        f"publish={str(args.publish).lower()}",
        "--form-string",
        f"app_name={app_name}",
        "--form-string",
        f"app={app_name}",
    ]
    token = validate_token(token)
    idempotency_source = f"{app_name}:{version or apk.name}:{args.channel}"
    idempotency_key = hashlib.sha256(idempotency_source.encode("utf-8")).hexdigest()
    return command, (
        f"Authorization: Bearer {token}\n"
        f"Idempotency-Key: {idempotency_key}\n"
    )


def validate_token(token: str) -> str:
    if "\r" in token or "\n" in token:
        raise ValueError("UPDATE_CENTER_TOKEN must not contain newlines")
    token = token.strip()
    if not token:
        raise ValueError("UPDATE_CENTER_TOKEN must not be empty")
    return token


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Build and publish a Flutter APK")
    result.add_argument("apk", nargs="?", help="Existing APK; omit to build arm64")
    result.add_argument("--project", default=".", help="Flutter project directory")
    result.add_argument("--repo", help="GitHub owner/repository")
    result.add_argument("--app-name")
    result.add_argument("--channel", default="stable")
    result.add_argument("--notes", default="")
    result.add_argument("--force", action="store_true")
    result.add_argument("--rollout", type=int, default=100)
    result.add_argument("--min-version", type=int, default=0)
    result.add_argument("--publish", action="store_true")
    result.add_argument(
        "--update-center",
        default=os.environ.get("UPDATE_CENTER_URL", UPDATE_CENTER),
    )
    result.add_argument("--no-update-center", action="store_true")
    result.add_argument("-v", "--verbose", action="store_true")
    return result


def main() -> int:
    args = parser().parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
    )
    token = os.environ.get("UPDATE_CENTER_TOKEN")
    if not args.repo and (args.no_update_center or not token):
        parser().error("provide --repo or UPDATE_CENTER_TOKEN")
    publishers: list[Publisher] = []
    if args.repo:
        publishers.append(GitHubPublisher(args.repo, args.notes))
    if token and not args.no_update_center:
        publishers.append(UpdateCenterPublisher(args, token))
    pipeline = ReleasePipeline(
        ProjectInspector(Path(args.project).resolve()),
        FlutterBuilder(),
        publishers,
    )
    artifact = pipeline.run(
        Path(args.apk).resolve() if args.apk else None,
        args.app_name,
    )
    LOGGER.info("Published %s (%s)", artifact.apk.name, artifact.version)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        logging.basicConfig(level=logging.ERROR, format="%(levelname)s: %(message)s")
        LOGGER.error("release failed: %s", error)
        raise SystemExit(1)
