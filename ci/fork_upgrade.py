#!/usr/bin/env python3
"""Mechanical helper for upgrading this fork to a new Firefox release.

Automates the repeatable non-patch steps documented in
docs/fork-upgrade-runbook.md without duplicating ci/release.py or
browser/scripts/:

    python3 -m ci.fork_upgrade check
    python3 -m ci.fork_upgrade upstream-check [--limit 15]
    python3 -m ci.fork_upgrade bump 162.0 [--release beta.36] [--pin]
    python3 -m ci.fork_upgrade refresh-manifest [--version 162.0]
    python3 -m ci.fork_upgrade audit-patches --source browser/camoufox-162.0-beta.36
    python3 -m ci.fork_upgrade verify-pristine --tarball browser/firefox-162.0.source.tar.xz --source browser/camoufox-162.0-beta.36
    python3 -m ci.fork_upgrade verify-package --zip <archive.zip> --staged <dir>
    python3 -m ci.fork_upgrade stamp --tag v162.0-beta.36 [--manifest out/manifest.json]
    python3 -m ci.fork_upgrade release-plan --tag v162.0-beta.36 --dist browser/dist
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from ._util import BROWSER_ROOT, REPO_ROOT, die, gh_headers, http_json, parse_version, read_upstream_sh
from .browser_inputs import source_digest
from .release import PIN_PATHS, manifest as build_manifest

MOZILLA_VERSIONS_URL = "https://product-details.mozilla.org/1.0/firefox_versions.json"
DEFAULT_FORK_REPO = "icefire555/camoufox"
DEFAULT_FORK_NAME = "Icefire"
DEFAULT_UPSTREAM_BROWSER_REPO = "daijro/camoucat"
DEFAULT_UPSTREAM_CORE_REPO = "CamouBrowser/camoucore"

_RELEASE_RE = re.compile(r"^([a-z]+)\.(\d+)$")
_TAG_RE = re.compile(r"^v(?P<version>\d+\.\d+(?:\.\d+)?)-(?P<build>[a-z]+\.\d+)$")
_PATCH_PATH_RE = re.compile(r"^(?:diff --git a/|--- a/|\+\+\+ b/)(\S+)", re.M)


def normalize_lf(path: Path) -> None:
    """Rewrite a UTF-8 text file with LF line endings if it contains CRLF."""
    data = path.read_bytes()
    if b"\r\n" in data:
        path.write_bytes(data.replace(b"\r\n", b"\n"))


def patch_touched_paths(patches: Sequence[Path]) -> List[str]:
    """Collect every repo-relative Firefox path referenced across `patches`."""
    paths = {
        name
        for patch in patches
        for name in _PATCH_PATH_RE.findall(patch.read_text(encoding="utf-8"))
        if name != "/dev/null"
    }
    return sorted(paths)


def audit_patches(
    source_dir: Path,
    patches_dir: Path,
    *,
    patch_exe: str = "patch",
) -> Tuple[List[str], List[Tuple[int, str, List[str]]]]:
    """Non-destructively test-apply every patch in order against `source_dir`.

    Copies only the files referenced by patches into a temporary directory so
    `source_dir` is never mutated. Returns (clean_names, failures) where each
    failure is (1-based index, relative_patch_name, list_of_rej_paths).
    """
    if not source_dir.is_dir():
        raise ValueError(f"source directory not found: {source_dir}")
    patches = sorted(patches_dir.rglob("*.patch"), key=lambda p: p.name)
    if not patches:
        raise ValueError(f"no .patch files found under {patches_dir}")

    paths = patch_touched_paths(patches)
    clean: List[str] = []
    failed: List[Tuple[int, str, List[str]]] = []

    with tempfile.TemporaryDirectory(prefix="camoufox-audit-") as tmp:
        work = Path(tmp)
        for rel in paths:
            src = source_dir / rel
            if src.is_file():
                dst = work / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)

        for idx, patch_file in enumerate(patches, 1):
            rel_name = patch_file.relative_to(patches_dir).as_posix()
            res = subprocess.run(
                [patch_exe, "--batch", "--forward", "--binary", "-l", "-p1", "-i", str(patch_file)],
                cwd=work,
                capture_output=True,
                text=True,
            )
            rejs = sorted(r.relative_to(work).as_posix() for r in work.rglob("*.rej"))
            if res.returncode == 0 and not rejs:
                clean.append(rel_name)
            else:
                failed.append((idx, rel_name, rejs))
                for leftover in list(work.rglob("*.rej")) + list(work.rglob("*.orig")):
                    leftover.unlink()

    return clean, failed


def verify_pristine_patches(
    tarball_path: Path,
    source_dir: Path,
    patches_dir: Path,
    *,
    additions_dir: Optional[Path] = None,
    settings_dir: Optional[Path] = None,
    version: Optional[str] = None,
    patch_exe: str = "patch",
) -> Tuple[int, int]:
    """Verify all patches apply to pristine upstream source and match `source_dir`.

    Extracts only patch-referenced files from `tarball_path`, overlays
    additions/settings and canonical version files, applies every patch in
    filename order, and compares every touched path against `source_dir`.
    Returns (patch_count, path_count). Raises ValueError on any failure/drift.
    """
    if not tarball_path.is_file():
        raise ValueError(f"Firefox source tarball not found: {tarball_path}")
    if not source_dir.is_dir():
        raise ValueError(f"compiled source directory not found: {source_dir}")
    patches = sorted(patches_dir.rglob("*.patch"), key=lambda p: p.name)
    if not patches:
        raise ValueError(f"no .patch files found under {patches_dir}")

    paths = set(patch_touched_paths(patches))
    additions = additions_dir or (BROWSER_ROOT / "additions")
    settings = settings_dir or (BROWSER_ROOT / "settings")
    ver = version or read_upstream_sh()["version"]

    with tempfile.TemporaryDirectory(prefix="camoufox-pristine-") as tmp:
        fresh = Path(tmp)
        mode = "r|xz" if tarball_path.name.endswith(".xz") else "r:*"
        with tarfile.open(tarball_path, mode) as archive:
            for member in archive:
                parts = Path(member.name).parts
                if len(parts) < 2 or not member.isfile():
                    continue
                rel = Path(*parts[1:]).as_posix()
                if rel not in paths:
                    continue
                dest = fresh / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as src, dest.open("wb") as out:
                    if src is not None:
                        shutil.copyfileobj(src, out)

        if additions.is_dir():
            shutil.copytree(additions, fresh, dirs_exist_ok=True)
        if settings.is_dir():
            lw = fresh / "lw"
            lw.mkdir(exist_ok=True)
            for rel in ("camoufox.cfg", "defaults/pref/local-settings.js", "properties.json"):
                src = settings / rel
                if src.is_file():
                    shutil.copyfile(src, lw / Path(rel).name)
            (lw / "moz.build").touch()

        cfg_dir = fresh / "browser" / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        for name in ("version.txt", "version_display.txt"):
            (cfg_dir / name).write_text(f"{ver}\n", encoding="utf-8", newline="\n")

        for idx, patch_file in enumerate(patches, 1):
            rel_name = patch_file.relative_to(patches_dir).as_posix()
            res = subprocess.run(
                [patch_exe, "--batch", "--forward", "--binary", "-l", "-p1", "-i", str(patch_file)],
                cwd=fresh,
                capture_output=True,
                text=True,
            )
            rejs = sorted(r.relative_to(fresh).as_posix() for r in fresh.rglob("*.rej"))
            if res.returncode != 0 or rejs:
                detail = (res.stdout + "\n" + res.stderr).strip()
                raise ValueError(
                    f"patch [{idx}/{len(patches)}] {rel_name} failed on pristine source"
                    + (f" (rejects: {rejs})" if rejs else "")
                    + (f":\n{detail}" if detail else "")
                )

        mismatches = []
        for rel in sorted(paths):
            actual, expected = source_dir / rel, fresh / rel
            if actual.exists() != expected.exists():
                mismatches.append(rel)
            elif actual.is_file() and actual.read_bytes() != expected.read_bytes():
                mismatches.append(rel)
        if mismatches:
            raise ValueError(
                f"build tree differs from pristine patched output at {len(mismatches)} path(s): "
                + ", ".join(mismatches[:10])
            )

    return len(patches), len(paths)


def parse_upstream_sh_text(text: str) -> Dict[str, str]:
    """Parse key=value lines from browser/upstream.sh text."""
    out: Dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def summarize_commit_list(commits: Sequence[dict]) -> List[Dict[str, str]]:
    """Extract sha, date, and title from GitHub API commit objects."""
    out: List[Dict[str, str]] = []
    for item in commits:
        commit = item.get("commit") or {}
        committer = commit.get("committer") or commit.get("author") or {}
        title = (commit.get("message") or "").splitlines()[0] if commit.get("message") else ""
        out.append(
            {
                "sha": (item.get("sha") or "")[:7],
                "date": (committer.get("date") or "")[:10],
                "title": title,
            }
        )
    return out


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


def cmd_upstream_check(args: argparse.Namespace) -> int:
    headers = gh_headers()
    up_meta = http_json(
        f"https://api.github.com/repos/{args.browser_repo}/contents/browser/upstream.sh",
        headers=headers,
    )
    up_text = base64.b64decode(up_meta["content"]).decode("utf-8", errors="replace")
    up_sh = parse_upstream_sh_text(up_text)

    if args.browser_base:
        b_cmp = http_json(
            f"https://api.github.com/repos/{args.browser_repo}/compare/{args.browser_base}...main",
            headers=headers,
        )
        browser_commits = summarize_commit_list(list(reversed(b_cmp.get("commits") or []))[: args.limit])
        browser_ahead = b_cmp.get("ahead_by")
    else:
        b_list = http_json(
            f"https://api.github.com/repos/{args.browser_repo}/commits?sha=main&per_page={args.limit}",
            headers=headers,
        )
        browser_commits = summarize_commit_list(b_list)
        browser_ahead = None

    if args.core_base:
        c_cmp = http_json(
            f"https://api.github.com/repos/{args.core_repo}/compare/{args.core_base}...main",
            headers=headers,
        )
        core_commits = summarize_commit_list(list(reversed(c_cmp.get("commits") or []))[: args.limit])
        core_ahead = c_cmp.get("ahead_by")
    else:
        c_list = http_json(
            f"https://api.github.com/repos/{args.core_repo}/commits?sha=main&per_page={args.limit}",
            headers=headers,
        )
        core_commits = summarize_commit_list(c_list)
        core_ahead = None

    payload = {
        "upstream_browser_repo": args.browser_repo,
        "upstream_firefox": up_sh,
        "browser_ahead_by": browser_ahead,
        "browser_recent": browser_commits,
        "upstream_core_repo": args.core_repo,
        "core_ahead_by": core_ahead,
        "core_recent": core_commits,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
        return 0

    print(
        f"Upstream browser ({args.browser_repo}): Firefox {up_sh.get('version', '?')} ({up_sh.get('release', '?')})"
        + (f" | ahead_by={browser_ahead}" if browser_ahead is not None else "")
    )
    for row in browser_commits:
        print(f"  {row['date']} {row['sha']} {row['title']}")
    print(
        f"Upstream core    ({args.core_repo})"
        + (f": ahead_by={core_ahead}" if core_ahead is not None else "")
    )
    for row in core_commits:
        print(f"  {row['date']} {row['sha']} {row['title']}")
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
        for json_file in (BROWSER_ROOT / "scripts" / "data").glob("*.json"):
            normalize_lf(json_file)
    return 0


def cmd_refresh_manifest(args: argparse.Namespace) -> int:
    up = read_upstream_sh()
    version = args.version or up["version"]
    url = f"https://archive.mozilla.org/pub/firefox/releases/{version}/linux-x86_64/en-US/firefox-{version}.tar.xz"
    print(f"Fetching stock Firefox {version} from {url}...")
    with tempfile.TemporaryDirectory(prefix="stock-ff-") as tmp:
        archive_path = Path(tmp) / f"firefox-{version}.tar.xz"
        req = urllib.request.Request(url, headers={"User-Agent": "camoufox-harness"})
        with urllib.request.urlopen(req, timeout=180) as resp, archive_path.open("wb") as out:  # noqa: S310
            shutil.copyfileobj(resp, out)
        with tarfile.open(archive_path, "r:xz") as tf:
            tf.extractall(tmp, filter="data")
        proc = subprocess.run(
            [sys.executable, "scripts/gen-contentaccessible-manifest.py", str(Path(tmp) / "firefox")],
            cwd=BROWSER_ROOT,
        )
        if proc.returncode != 0:
            die(f"gen-contentaccessible-manifest.py exited {proc.returncode}")
    normalize_lf(BROWSER_ROOT / "scripts" / "data" / "contentaccessible-manifest.json")
    return 0


def cmd_audit_patches(args: argparse.Namespace) -> int:
    up = read_upstream_sh()
    source_dir = Path(args.source) if args.source else BROWSER_ROOT / f"camoufox-{up['version']}-{up['release']}"
    patches_dir = Path(args.patches) if args.patches else BROWSER_ROOT / "patches"
    try:
        clean, failed = audit_patches(source_dir, patches_dir)
    except (ValueError, FileNotFoundError) as err:
        die(str(err))
    total = len(clean) + len(failed)
    print(f"Total patches: {total} | Clean: {len(clean)} | Failed: {len(failed)}")
    for idx, name, rejs in failed:
        print(f"  [{idx:02d}] {name} -> {rejs}")
    return 1 if failed else 0


def cmd_verify_pristine(args: argparse.Namespace) -> int:
    up = read_upstream_sh()
    version = args.version or up["version"]
    tarball = Path(args.tarball) if args.tarball else BROWSER_ROOT / f"firefox-{version}.source.tar.xz"
    source_dir = Path(args.source) if args.source else BROWSER_ROOT / f"camoufox-{version}-{up['release']}"
    patches_dir = Path(args.patches) if args.patches else BROWSER_ROOT / "patches"
    try:
        n_patches, n_paths = verify_pristine_patches(tarball, source_dir, patches_dir, version=version)
    except ValueError as err:
        die(str(err))
    print(f"PASS: all {n_patches} patches apply to pristine Firefox {version}; all {n_paths} patched paths match {source_dir}")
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

    p_up = sub.add_parser("upstream-check", help="Inspect upstream camoucat and camoucore commits and Firefox pin.")
    p_up.add_argument("--browser-repo", default=DEFAULT_UPSTREAM_BROWSER_REPO)
    p_up.add_argument("--core-repo", default=DEFAULT_UPSTREAM_CORE_REPO)
    p_up.add_argument("--browser-base", help="Optional base SHA to compare against main.")
    p_up.add_argument("--core-base", help="Optional base SHA to compare against camoucore main.")
    p_up.add_argument("--limit", type=int, default=15)
    p_up.add_argument("--json", action="store_true")
    p_up.set_defaults(fn=cmd_upstream_check)

    p_bump = sub.add_parser("bump", help="Update browser/upstream.sh and optionally refresh PGO/Remote Settings pins.")
    p_bump.add_argument("version", help="Target Firefox version, e.g. 162.0 or 161.0.1.")
    p_bump.add_argument("--release", help="Package release label, e.g. beta.36 (defaults to current + 1).")
    p_bump.add_argument("--pin", action="store_true", help="Also run pgo.py pin and remote_settings.py pin.")
    p_bump.set_defaults(fn=cmd_bump)

    p_man = sub.add_parser("refresh-manifest", help="Download stock Linux Firefox and refresh contentaccessible-manifest.json.")
    p_man.add_argument("--version", help="Firefox version (defaults to browser/upstream.sh).")
    p_man.set_defaults(fn=cmd_refresh_manifest)

    p_audit = sub.add_parser("audit-patches", help="Non-destructively test-apply all patches and report rejects.")
    p_audit.add_argument("--source", help="Unpatched Firefox source directory (defaults to browser/camoufox-<ver>-<rel>).")
    p_audit.add_argument("--patches", help="Patches directory (defaults to browser/patches).")
    p_audit.set_defaults(fn=cmd_audit_patches)

    p_pristine = sub.add_parser("verify-pristine", help="Apply all patches to pristine tarball files and verify build tree equivalence.")
    p_pristine.add_argument("--tarball", help="Path to firefox-<ver>.source.tar.xz.")
    p_pristine.add_argument("--source", help="Path to patched build source dir.")
    p_pristine.add_argument("--patches", help="Patches directory (defaults to browser/patches).")
    p_pristine.add_argument("--version", help="Canonical Firefox version (defaults to browser/upstream.sh).")
    p_pristine.set_defaults(fn=cmd_verify_pristine)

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
