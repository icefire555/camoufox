"""Focused unit tests for ci/fork_upgrade.py."""

from __future__ import annotations

import json
import zipfile

import pytest

from ci import fork_upgrade


@pytest.mark.parametrize(
    "current, latest, expected",
    [
        ("161.0", "161.0", "up-to-date"),
        ("161.0", "161.0.1", "point"),
        ("161.0.1", "162.0", "major"),
        ("161.0", "162.0", "major"),
        ("162.0", "161.0.1", "ahead"),
    ],
)
def test_classify_update(current, latest, expected):
    assert fork_upgrade.classify_update(current, latest) == expected


def test_next_release_label():
    assert fork_upgrade.next_release_label("beta.35") == "beta.36"
    assert fork_upgrade.next_release_label("alpha.9") == "alpha.10"
    with pytest.raises(ValueError):
        fork_upgrade.next_release_label("35")


def test_write_upstream_sh(tmp_path):
    (tmp_path / "browser").mkdir()
    out = fork_upgrade.write_upstream_sh("162.0", "beta.36", root=tmp_path)
    assert out.read_bytes() == b"version=162.0\nrelease=beta.36\n"


def test_stamp_fork_pins_writes_both_identically(tmp_path):
    (tmp_path / "camoufox_pin").mkdir()
    (tmp_path / "npm" / "camoufox_pin").mkdir(parents=True)
    written = fork_upgrade.stamp_fork_pins("v162.0-beta.36", root=tmp_path)
    assert len(written) == 2
    first = json.loads((tmp_path / "camoufox_pin" / "browser-pin.json").read_text(encoding="utf-8"))
    second = json.loads((tmp_path / "npm" / "camoufox_pin" / "browser-pin.json").read_text(encoding="utf-8"))
    assert first == second == {
        "tag": "v162.0-beta.36",
        "repo": "icefire555/camoufox",
        "repo_name": "Icefire",
        "version": "162.0",
        "build": "beta.36",
    }


@pytest.mark.parametrize("launcher, engine", [("camoufox.exe", "xul.dll"), ("camoufox-bin", "libxul.so")])
def test_verify_package_binaries_accepts_matching_and_rejects_stale(tmp_path, launcher, engine):
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / launcher).write_bytes(b"new-launcher")
    (staged / engine).write_bytes(b"new-engine")

    good_zip = tmp_path / "good.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr(launcher, b"new-launcher")
        zf.writestr(engine, b"new-engine")

    verified = fork_upgrade.verify_package_binaries(good_zip, staged)
    assert [name for name, _ in verified] == [launcher, engine]

    stale_zip = tmp_path / "stale.zip"
    with zipfile.ZipFile(stale_zip, "w") as zf:
        zf.writestr(launcher, b"old-launcher")
        zf.writestr(engine, b"new-engine")

    with pytest.raises(ValueError, match="stale or mismatched"):
        fork_upgrade.verify_package_binaries(stale_zip, staged)


def test_normalize_lf_and_patch_touched_paths(tmp_path):
    f = tmp_path / "data.json"
    f.write_bytes(b"{\r\n  \"a\": 1\r\n}\r\n")
    fork_upgrade.normalize_lf(f)
    assert f.read_bytes() == b'{\n  "a": 1\n}\n'

    p = tmp_path / "sample.patch"
    p.write_text(
        "diff --git a/dom/a.cpp b/dom/a.cpp\n"
        "--- a/dom/a.cpp\n"
        "+++ b/dom/a.cpp\n"
        "--- /dev/null\n"
        "+++ b/dom/new.cpp\n",
        encoding="utf-8",
    )
    assert fork_upgrade.patch_touched_paths([p]) == ["dom/a.cpp", "dom/new.cpp"]


def test_parse_upstream_sh_and_summarize_commits():
    parsed = fork_upgrade.parse_upstream_sh_text("# comment\nversion=159.0\nrelease=beta.51\n")
    assert parsed == {"version": "159.0", "release": "beta.51"}
    rows = fork_upgrade.summarize_commit_list(
        [{"sha": "abcdef123456", "commit": {"message": "Fix bug\n\nBody", "committer": {"date": "2026-12-20T01:02:03Z"}}}]
    )
    assert rows == [{"sha": "abcdef1", "date": "2026-12-20", "title": "Fix bug"}]


def test_verify_pristine_patches_roundtrip(tmp_path):
    import shutil
    import tarfile

    if not shutil.which("patch"):
        pytest.skip("patch binary required")

    tar_path = tmp_path / "firefox-162.0.1.source.tar"
    orig_dir = tmp_path / "orig" / "firefox-162.0.1" / "dom"
    orig_dir.mkdir(parents=True)
    (orig_dir / "hello.txt").write_text("line1\nline2\n", encoding="utf-8", newline="\n")
    with tarfile.open(tar_path, "w") as tf:
        tf.add(tmp_path / "orig" / "firefox-162.0.1", arcname="firefox-162.0.1")

    patches_dir = tmp_path / "patches"
    patches_dir.mkdir()
    (patches_dir / "01-test.patch").write_text(
        "diff --git a/dom/hello.txt b/dom/hello.txt\n"
        "--- a/dom/hello.txt\n"
        "+++ b/dom/hello.txt\n"
        "@@ -1,2 +1,3 @@\n"
        " line1\n"
        "+patched\n"
        " line2\n",
        encoding="utf-8",
        newline="\n",
    )

    build_src = tmp_path / "build"
    (build_src / "dom").mkdir(parents=True)
    (build_src / "dom" / "hello.txt").write_text("line1\npatched\nline2\n", encoding="utf-8", newline="\n")

    n_patches, n_paths = fork_upgrade.verify_pristine_patches(
        tar_path,
        build_src,
        patches_dir,
        additions_dir=tmp_path / "no-additions",
        settings_dir=tmp_path / "no-settings",
        version="162.0.1",
    )
    assert (n_patches, n_paths) == (1, 1)

    (build_src / "dom" / "hello.txt").write_text("line1\ndrifted\nline2\n", encoding="utf-8", newline="\n")
    with pytest.raises(ValueError, match="build tree differs"):
        fork_upgrade.verify_pristine_patches(
            tar_path,
            build_src,
            patches_dir,
            additions_dir=tmp_path / "no-additions",
            settings_dir=tmp_path / "no-settings",
            version="162.0.1",
        )
