#!/usr/bin/env python3
"""Mechanical helper for upgrading this fork to a new Firefox release.

Automates the repeatable non-patch steps documented in
docs/fork-upgrade-runbook.md without duplicating ci/release.py or
browser/scripts/:

    python3 -m ci.fork_upgrade check
    python3 -m ci.fork_upgrade bump 162.0 [--release beta.36] [--pin]
    python3 -m ci.fork_upgrade verify-package --zip <archive.zip> --staged <dir>
    python3 -m ci.fork_upgrade stamp --tag v162.0-beta.36 [--manifest out/manifest.json]
    python3 -m ci.fork_upgrade release-plan --tag v162.0-beta.36 --dist browser/dist
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ._util import BROWSER_ROOT, REPO_ROOT, die, http_json, parse_version, read_upstream_sh
from .browser_inputs import source_digest
from .release import PIN_PATHS, manifest as build_manifest

MOZILLA_VERSIONS_URL = "https://product-details.mozilla.org/1.0/firefox_versions.json"
DEFAULT_FORK_REPO = "icefire555/camoufox"
DEFAULT_FORK_NAME = "Icefire"

_RELEASE_RE = re.compile(r"^([a-z]+)\.(\d+)$")
_TAG_RE = re.compile(r"^v(?P<version>\d+\.\d+(?:\.\d+)?)-(?P<build>[a-z]+\.\d+)$")


def classify_update(current: str, latest: str) -> str:
    """Return 'up-to-date', 'point', 'major', or 'ahead' for two Firefox versions."""
    cur = parse_version(current)
    lat = parse_version(latest)
    if cur == lat:
        return "up-to-date"
    if cur > lat:
        return "ahead"
    return "major" if lat[0] > cur[0] else "point"


def next_release_label(current_release: str) -> str:
    """Increment the numeric suffix of a release label (e.g. beta.35 -> beta.36)."""
    m = _RELEASE_RE.match(current_release.strip())
    if not m:
        raise ValueError(f"unsupported release label: {current_release!r}")
    return f"{m.group(1)}.{int(m.group(2)) + 1}"


def write_upstream_sh(version: str, release: str, root: Path = REPO_ROOT) -> Path:
    """Write browser/upstream.sh with canonical LF line endings."""
    if not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", version):
        raise ValueError(f"invalid Firefox version: {version!r}")
    if not _RELEASE_RE.match(release):
        raise ValueError(f"invalid release label: {release!r}")
    path = root / "browser" / "upstream.sh"
    path.write_text(f"version={version}\nrelease={release}\n", encoding="utf-8", newline="\n")
    return path


def fork_pin_payload(tag: str, repo: str = DEFAULT_FORK_REPO, repo_name: str = DEFAULT_FORK_NAME) -> Dict[str, str]:
    """Build the browser-pin.json dict for a fork release tag."""
    m = _TAG_RE.match(tag)
    if not m:
        raise ValueError(f"{tag!r} is not a valid browser release tag (expected v<ver>-<prefix>.<n>)")
    return {
        "tag": tag,
        "repo": repo,
        "repo_name": repo_name,
        "version": m.group("version"),
        "build": m.group("build"),
    }


def stamp_fork_pins(
    tag: str,
    *,
    repo: str = DEFAULT_FORK_REPO,
    repo_name: str = DEFAULT_FORK_NAME,
    root: Path = REPO_ROOT,
) -> List[Path]:
    """Write identical browser-pin.json files for both Python and npm wrappers."""
    payload = json.dumps(fork_pin_payload(tag, repo=repo, repo_name=repo_name), indent=2) + "\n"
    written: List[Path] = []
    for rel in PIN_PATHS:
        target = root / rel
        target.write_text(payload, encoding="utf-8", newline="\n")
        written.append(target)
    return written


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_zip_member(zf: zipfile.ZipFile, member: str) -> str:
    h = hashlib.sha256()
    with zf.open(member) as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_package_binaries(zip_path: Path, staged_dir: Path) -> List[Tuple[str, str]]:
    """Verify packaged launcher and engine match compiled/staged build outputs.

    Pass obj.../dist/bin on Windows, or obj.../dist/camoufox (the stripped
    staging directory) on Linux. Raises ValueError on missing or stale binaries.
    """
    if not zip_path.is_file():
        raise ValueError(f"archive not found: {zip_path}")
    if not staged_dir.is_dir():
        raise ValueError(f"staged directory not found: {staged_dir}")

    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
        if "camoufox.exe" in names:
            targets = ("camoufox.exe", "xul.dll")
        elif "camoufox-bin" in names:
            targets = ("camoufox-bin", "libxul.so")
        else:
            raise ValueError(f"{zip_path.name} contains neither camoufox.exe nor camoufox-bin")

        verified: List[Tuple[str, str]] = []
        for name in targets:
            if name not in names:
                raise ValueError(f"{zip_path.name} is missing required binary {name}")
            staged = staged_dir / name
            if not staged.is_file():
                raise ValueError(f"staged binary missing: {staged}")
            zip_hash = sha256_zip_member(zf, name)
            staged_hash = sha256_file(staged)
            if zip_hash != staged_hash:
                raise ValueError(
                    f"stale or mismatched {name} in {zip_path.name}: "
                    f"archive={zip_hash[:16]}... staged={staged_hash[:16]}..."
                )
            verified.append((name, zip_hash))
    return verified


def cmd_check(args: argparse.Namespace) -> int:
    up = read_upstream_sh()
    data = http_json(MOZILLA_VERSIONS_URL)
    latest = data["LATEST_FIREFOX_VERSION"]
    kind = classify_update(up["version"], latest)
    report = {
        "current_version": up["version"],
        "current_release": up["release"],
        "latest_stable": latest,
        "update_type": kind,
        "next_release_label": next_release_label(up["release"]),
        "latest_beta": data.get("LATEST_FIREFOX_DEVEL_VERSION"),
        "last_release_date": data.get("LAST_RELEASE_DATE"),
        "next_release_date": data.get("NEXT_RELEASE_DATE"),
    }
    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    print(f"Current branch : Firefox {up['version']} ({up['release']})")
    print(f"Latest stable  : Firefox {latest}  [{kind}]")
    print(f"Latest beta    : Firefox {report['latest_beta']}")
    print(f"Release dates  : last={report['last_release_date']}  next={report['next_release_date']}")
    if kind in ("point", "major"):
        print(f"Suggested bump : python3 -m ci.fork_upgrade bump {latest} --release {report['next_release_label']} --pin")
    return 0


def cmd_bump(args: argparse.Namespace) -> int:
    up = read_upstream_sh()
    release = args.release or next_release_label(up["release"])
    try:
        path = write_upstream_sh(args.version, release)
    except ValueError as err:
        die(str(err))
    print(f"Updated {path.relative_to(REPO_ROOT)}: version={args.version}, release={release}")

    if args.pin:
        for script in ("scripts/pgo.py", "scripts/remote_settings.py"):
            cmd = [sys.executable, script, "pin"]
            print(f"Running {' '.join(cmd)} (cwd=browser)...")
            proc = subprocess.run(cmd, cwd=BROWSER_ROOT)
            if proc.returncode != 0:
                die(f"{script} pin exited {proc.returncode}")
    return 0


def cmd_verify_package(args: argparse.Namespace) -> int:
    try:
        verified = verify_package_binaries(Path(args.zip), Path(args.staged))
    except ValueError as err:
        die(str(err))
    zip_sha = sha256_file(Path(args.zip))
    print(f"PASS archive : {args.zip}  sha256={zip_sha}")
    for name, digest in verified:
        print(f"PASS binary  : {name}  sha256={digest}")
    return 0


def cmd_stamp(args: argparse.Namespace) -> int:
    try:
        written = stamp_fork_pins(args.tag, repo=args.repo, repo_name=args.repo_name)
    except ValueError as err:
        die(str(err))
    for path in written:
        print(f"Stamped {path.relative_to(REPO_ROOT)} -> {args.repo} {args.tag}")

    if args.manifest:
        commit = args.commit or subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True
        ).strip()
        ubo_path = BROWSER_ROOT / "scripts" / "data" / "ubo.json"
        ubo = json.loads(ubo_path.read_text(encoding="utf-8")) if ubo_path.is_file() else None
        out = build_manifest(args.tag, source_digest(), commit, ubo)
        dest = Path(args.manifest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8", newline="\n")
        print(f"Wrote manifest -> {dest}")
    return 0


def cmd_release_plan(args: argparse.Namespace) -> int:
    m = _TAG_RE.match(args.tag)
    if not m:
        die(f"{args.tag!r} is not a valid browser release tag")
    ver, build = m.group("version"), m.group("build")
    dist = Path(args.dist)
    assets = [
        dist / f"camoufox-{ver}-{build}-lin.x86_64.zip",
        dist / f"camoufox-{ver}-{build}-win.x86_64.zip",
    ]
    missing = [str(p) for p in assets if not p.is_file()]
    if missing:
        die("Missing built release asset(s): " + ", ".join(missing))

    print("### Asset SHA-256")
    for asset in assets:
        print(f"- `{asset.name}`: `{sha256_file(asset)}`")
    print()
    print("### Suggested publish command")
    print(
        f'gh release create {args.tag} manifest.json "{assets[0]}" "{assets[1]}" '
        f'--repo {args.repo} --title "Camoufox {ver}-{build} (Firefox {ver}, no telemetry)"'
    )
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Fork Firefox upgrade helper.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_check = sub.add_parser("check", help="Compare browser/upstream.sh with Mozilla's latest Firefox release.")
    p_check.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_check.set_defaults(fn=cmd_check)

    p_bump = sub.add_parser("bump", help="Update browser/upstream.sh and optionally refresh PGO/Remote Settings pins.")
    p_bump.add_argument("version", help="Target Firefox version, e.g. 162.0 or 161.0.1.")
    p_bump.add_argument("--release", help="Package release label, e.g. beta.36 (defaults to current + 1).")
    p_bump.add_argument("--pin", action="store_true", help="Also run pgo.py pin and remote_settings.py pin.")
    p_bump.set_defaults(fn=cmd_bump)

    p_ver = sub.add_parser("verify-package", help="Verify packaged ZIP binaries match compiled/staged build outputs.")
    p_ver.add_argument("--zip", required=True, help="Path to packaged camoufox-*.zip.")
    p_ver.add_argument("--staged", required=True, help="Path to obj.../dist/bin (Windows) or obj.../dist/camoufox (Linux).")
    p_ver.set_defaults(fn=cmd_verify_package)

    p_stamp = sub.add_parser("stamp", help="Stamp both browser-pin.json files (and optionally write manifest.json).")
    p_stamp.add_argument("--tag", required=True, help="Release tag, e.g. v162.0-beta.36.")
    p_stamp.add_argument("--repo", default=DEFAULT_FORK_REPO, help=f"GitHub repo (default: {DEFAULT_FORK_REPO}).")
    p_stamp.add_argument("--repo-name", default=DEFAULT_FORK_NAME, help=f"repos.yml source name (default: {DEFAULT_FORK_NAME}).")
    p_stamp.add_argument("--manifest", help="Optional output path for release manifest.json.")
    p_stamp.add_argument("--commit", help="Override commit SHA recorded in manifest.json (default: HEAD).")
    p_stamp.set_defaults(fn=cmd_stamp)

    p_rel = sub.add_parser("release-plan", help="Compute SHA-256 digests and print the gh release command.")
    p_rel.add_argument("--tag", required=True, help="Release tag, e.g. v162.0-beta.36.")
    p_rel.add_argument("--dist", default=str(BROWSER_ROOT / "dist"), help="Directory containing built ZIP assets.")
    p_rel.add_argument("--repo", default=DEFAULT_FORK_REPO, help=f"GitHub repo (default: {DEFAULT_FORK_REPO}).")
    p_rel.set_defaults(fn=cmd_release_plan)

    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
