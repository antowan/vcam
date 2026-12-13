"""Camera model v2 phase 3a: media roots, asset listing and probe (/api/v2/assets)."""

import json
import os
import sys
from fractions import Fraction
from pathlib import Path

import pytest

from vcam import assets
from vcam.config import parse_stack_text
from vcam.errors import ConfigError, ProbeError, SupervisorError
from vcam.probe import MediaInfo
from vcam.reconcile import plan_changes
from vcam.synchronized import CopySource, SourceRejected


def _tree(tmp_path: Path) -> Path:
    media = tmp_path / "media"
    (media / "day1").mkdir(parents=True)
    for name in ("gate.mp4", "b.MOV", "lane.pcapng", "notes.txt", ".hidden.mp4", "a\\b.mp4"):
        (media / "day1" / name).write_bytes(b"x" * 3)
    (media / ".cache").mkdir()
    (media / "top.mkv").write_bytes(b"")
    return media


def _roots(tmp_path: Path, *names: str) -> list[assets.MediaRoot]:
    return assets.media_roots(list(names or ("media",)), tmp_path)


def _error(call, *args) -> tuple[int, str]:
    with pytest.raises(assets.AssetError) as caught:
        call(*args)
    return caught.value.status, caught.value.code


def test_roots_resolve_next_to_the_config_and_report_availability(tmp_path: Path) -> None:
    _tree(tmp_path)
    roots = _roots(tmp_path, "media", "missing", str(tmp_path / "media" / "day1"))
    assert assets.list_roots(roots) == {
        "roots": [
            {"root": "media", "available": True, "readable": True},
            {"root": "missing", "available": False, "readable": False},
            {"root": str(tmp_path / "media" / "day1"), "available": True, "readable": True},
        ]
    }
    assert assets.list_roots([]) == {"roots": []}


def test_listing_shows_directories_and_media_files_with_the_source_to_use(
    tmp_path: Path,
) -> None:
    _tree(tmp_path)
    top = assets.list_directory(_roots(tmp_path), "media")
    assert top["path"] == "" and not top["truncated"]
    assert [(e["name"], e["kind"]) for e in top["entries"]] == [
        ("day1", "directory"),
        ("top.mkv", "video"),
    ]
    day = assets.list_directory(_roots(tmp_path), "media", "day1")
    entries = {e["name"]: e for e in day["entries"]}
    assert list(entries) == ["b.MOV", "gate.mp4", "lane.pcapng"]
    gate = entries["gate.mp4"]
    assert gate["kind"] == "video" and gate["path"] == "day1/gate.mp4" and gate["size"] == 3
    assert gate["source"] == "media/day1/gate.mp4"
    assert gate["modified"].endswith("Z")
    assert entries["lane.pcapng"]["kind"] == "capture"
    # The source resolves to the same file the way a camera source does.
    config = tmp_path / "cameras.yaml"
    stack = parse_stack_text(
        f"cameras: [{{name: gate, source: {gate['source']}}}]\n", config, allow_empty=True
    )
    assert stack.cameras[0].source == (tmp_path / "media" / "day1" / "gate.mp4").resolve()

    absolute = str(tmp_path / "media")
    listed = assets.list_directory(_roots(tmp_path, absolute), absolute, "day1")
    assert listed["entries"][1]["source"] == f"{absolute}/day1/gate.mp4"


@pytest.mark.parametrize(
    "path", ["../media", "day1/../day1", "/etc", ".cache", "day1/.hidden.mp4", "a//b", "a\\b"]
)
def test_paths_must_stay_plain_and_relative(tmp_path: Path, path: str) -> None:
    _tree(tmp_path)
    assert _error(assets.list_directory, _roots(tmp_path), "media", path) == (
        422,
        "invalid_asset_path",
    )


def test_unknown_roots_and_missing_or_escaping_paths_are_not_found(tmp_path: Path) -> None:
    media = _tree(tmp_path)
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "key.mp4").write_bytes(b"")
    os.symlink(secret, media / "escape")
    os.symlink(secret / "key.mp4", media / "day1" / "link.mp4")
    os.symlink(media / "day1" / "gate.mp4", media / "inside.mp4")
    roots = _roots(tmp_path)
    assert _error(assets.list_directory, roots, "other") == (404, "asset_root_not_found")
    assert _error(assets.list_directory, roots, "media", "nope") == (404, "asset_not_found")
    assert _error(assets.list_directory, roots, "media", "escape") == (404, "asset_not_found")
    assert _error(assets.list_directory, roots, "media", "top.mkv") == (404, "asset_not_found")
    missing = _roots(tmp_path, "missing")
    assert _error(assets.list_directory, missing, "missing") == (404, "asset_not_found")
    names = [e["name"] for e in assets.list_directory(roots, "media")["entries"]]
    assert "escape" not in names and "inside.mp4" in names
    names = [e["name"] for e in assets.list_directory(roots, "media", "day1")["entries"]]
    assert "link.mp4" not in names
    with pytest.raises(assets.AssetError) as caught:
        assets.probe_asset(roots, "media", "day1/link.mp4", "ffprobe")
    assert caught.value.code == "asset_not_found" and str(secret) not in caught.value.message


def test_listing_is_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _tree(tmp_path)
    monkeypatch.setattr(assets, "MAX_ENTRIES", 2)
    listed = assets.list_directory(_roots(tmp_path), "media", "day1")
    assert len(listed["entries"]) == 2 and listed["truncated"]


def _deep(tmp_path: Path) -> Path:
    """media/site-a with clips two levels down, a link back up and one outside the root."""
    site = tmp_path / "media" / "site-a"
    (site / "north" / "day1").mkdir(parents=True)
    (site / "south").mkdir()
    (site / ".trash").mkdir()
    (site / "gate.mp4").write_bytes(b"x")
    (site / "north" / "lane.pcap").write_bytes(b"x")
    (site / "north" / "day1" / "dawn.mov").write_bytes(b"x")
    (site / "north" / "day1" / "notes.txt").write_bytes(b"x")
    (site / ".trash" / "old.mp4").write_bytes(b"x")
    outside = tmp_path / "secret"
    outside.mkdir()
    (outside / "leak.mp4").write_bytes(b"x")
    (site / "south" / "leak").symlink_to(outside, target_is_directory=True)
    (site / "south" / "loop").symlink_to(site, target_is_directory=True)
    return site


def _paths(listed: dict) -> list[str]:
    return [e["path"] for e in listed["entries"]]


def test_a_listing_goes_down_to_the_depth_asked(tmp_path: Path) -> None:
    _deep(tmp_path)
    roots = _roots(tmp_path)
    assert _paths(assets.list_directory(roots, "media", "site-a")) == [
        "site-a/gate.mp4",
        "site-a/north",
        "site-a/south",
    ]
    assert _paths(assets.list_directory(roots, "media", "site-a", 0)) == _paths(
        assets.list_directory(roots, "media", "site-a")
    )
    assert _paths(assets.list_directory(roots, "media", "site-a", 1)) == [
        "site-a/gate.mp4",
        "site-a/north",
        "site-a/south",
        "site-a/north/day1",
        "site-a/north/lane.pcap",
        # south/loop is site-a itself, read already: listed, not walked again.
        "site-a/south/loop",
    ]
    whole = assets.list_directory(roots, "media", "site-a", None)
    assert _paths(whole) == [
        "site-a/gate.mp4",
        "site-a/north",
        "site-a/south",
        "site-a/north/day1",
        "site-a/north/lane.pcap",
        "site-a/south/loop",
        "site-a/north/day1/dawn.mov",
    ]
    assert not whole["truncated"] and whole["path"] == "site-a"
    dawn = whole["entries"][-1]
    assert (dawn["name"], dawn["kind"], dawn["source"]) == (
        "dawn.mov",
        "video",
        "media/site-a/north/day1/dawn.mov",
    )
    # Hidden folders and links that leave the root stay out at every depth.
    assert not any(".trash" in p or "leak" in p for p in _paths(whole))
    from_root = assets.list_directory(roots, "media", "", None)
    assert "site-a/north/day1/dawn.mov" in _paths(from_root)
    assert _paths(assets.list_directory(roots, "media", "site-a/north", 5)) == [
        "site-a/north/day1",
        "site-a/north/lane.pcap",
        "site-a/north/day1/dawn.mov",
    ]


def test_a_deep_listing_is_capped_in_all_and_keeps_the_nearest_levels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _deep(tmp_path)
    monkeypatch.setattr(assets, "MAX_ENTRIES", 4)
    listed = assets.list_directory(_roots(tmp_path), "media", "site-a", None)
    assert listed["truncated"] and _paths(listed) == [
        "site-a/gate.mp4",
        "site-a/north",
        "site-a/south",
        "site-a/north/day1",
    ]
    monkeypatch.setattr(assets, "MAX_ENTRIES", 7)
    assert not assets.list_directory(_roots(tmp_path), "media", "site-a", None)["truncated"]


def test_a_deep_listing_walks_folders_where_they_are_not_through_links(tmp_path: Path) -> None:
    site = _deep(tmp_path)
    (site / "a-link").symlink_to(site / "south", target_is_directory=True)
    (site / "south" / "noon.mp4").write_bytes(b"x")
    paths = _paths(assets.list_directory(_roots(tmp_path), "media", "site-a", None))
    assert "site-a/a-link" in paths and "site-a/south/noon.mp4" in paths
    assert not any(p.startswith("site-a/a-link/") for p in paths)
    # Listed alone, a link to a folder lists what is in it.
    alone = assets.list_directory(_roots(tmp_path), "media", "site-a/a-link")
    assert "site-a/a-link/noon.mp4" in _paths(alone)


def test_a_deep_listing_stops_after_reading_too_many_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _deep(tmp_path)
    for n in range(20):
        (site / "north" / f"sidecar-{n}.txt").write_bytes(b"")
    monkeypatch.setattr(assets, "MAX_NAMES", 10)
    listed = assets.list_directory(_roots(tmp_path), "media", "site-a", None)
    assert listed["truncated"]
    assert _paths(listed) == ["site-a/gate.mp4", "site-a/north", "site-a/south"]
    # The directory itself is not bounded by it: a one-directory listing is as before.
    alone = assets.list_directory(_roots(tmp_path), "media", "site-a/north")
    assert not alone["truncated"]


def test_a_subfolder_the_engine_may_not_read_is_listed_empty_in_a_deep_listing(
    tmp_path: Path,
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads every folder")
    site = _deep(tmp_path)
    north = site / "north"
    mode = north.stat().st_mode
    north.chmod(0)
    try:
        listed = assets.list_directory(_roots(tmp_path), "media", "site-a", None)
        assert "site-a/north" in _paths(listed)
        assert not any(p.startswith("site-a/north/") for p in _paths(listed))
        assert _error(assets.list_directory, _roots(tmp_path), "media", "site-a/north") == (
            403,
            "asset_access_denied",
        )
    finally:
        north.chmod(mode)


@pytest.fixture
def probed(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    calls: list[Path] = []

    def fake_probe(path: Path, **_: object) -> MediaInfo:
        calls.append(path)
        return MediaInfo(path=path, codec="h264", width=320, height=240, fps=25.0)

    monkeypatch.setattr(assets, "probe", fake_probe)
    monkeypatch.setattr("vcam.synchronized.media_backend", lambda: object())
    return calls


def test_probe_reports_media_and_scene_eligibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probed: list[Path]
) -> None:
    media = _tree(tmp_path)
    monkeypatch.setattr(
        "vcam.synchronized.admit_source",
        lambda path: CopySource(path, Fraction(25), (), (0,), 1, "x"),
    )
    result = assets.probe_asset(_roots(tmp_path), "media", "day1/gate.mp4", "ffprobe")
    assert probed == [(media / "day1" / "gate.mp4").resolve()]
    assert result["source"] == "media/day1/gate.mp4" and result["kind"] == "video"
    assert result["media"]["codec"] == "h264" and "path" not in result["media"]
    assert result["scene"] == {"eligible": True, "fps": 25.0, "frame_count": 0}

    def rejected(path: Path) -> CopySource:
        raise SourceRejected("open_gop", "closed GOPs are required", f"{path} is open")

    monkeypatch.setattr("vcam.synchronized.admit_source", rejected)
    result = assets.probe_asset(_roots(tmp_path), "media", "day1/gate.mp4", "ffprobe")
    assert result["scene"] == {
        "eligible": False,
        "code": "open_gop",
        "reason": "closed GOPs are required",
    }

    def no_pyav() -> object:
        raise SupervisorError("PyAV missing")

    monkeypatch.setattr("vcam.synchronized.media_backend", no_pyav)
    assert assets.probe_asset(_roots(tmp_path), "media", "top.mkv", "ffprobe")["scene"] is None


needs_permissions = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="file permissions do not bind root"
)


@pytest.fixture
def locked(tmp_path: Path):
    """Takes every permission from a path, and gives them back after the test."""
    taken: list[tuple[Path, int]] = []

    def lock(path: Path) -> None:
        taken.append((path, path.stat().st_mode))
        path.chmod(0)

    yield lock
    for path, mode in reversed(taken):
        path.chmod(mode)


@needs_permissions
def test_a_root_the_engine_may_not_read_is_refused_not_missing(tmp_path: Path, locked) -> None:
    media = _tree(tmp_path)
    roots = _roots(tmp_path)
    locked(media)  # Gives EACCES, as macOS privacy gives EPERM: both are PermissionError.
    assert assets.list_roots(roots)["roots"] == [
        {"root": "media", "available": True, "readable": False}
    ]
    for path in ("", "day1"):
        with pytest.raises(assets.AssetError) as caught:
            assets.list_directory(roots, "media", path)
        refused = caught.value
        assert (refused.status, refused.code) == (403, "asset_access_denied")
        assert "Privacy & Security" in refused.message and str(tmp_path) not in refused.message
    assert _error(assets.probe_asset, roots, "media", "day1/gate.mp4", "ffprobe") == (
        403,
        "asset_access_denied",
    )
    assert _error(assets.media_file, roots, "media", "top.mkv") == (403, "asset_access_denied")
    # A missing root is still missing.
    assert _error(assets.list_directory, _roots(tmp_path, "gone"), "gone") == (
        404,
        "asset_not_found",
    )


@needs_permissions
def test_a_refused_folder_or_file_under_a_readable_root(tmp_path: Path, locked) -> None:
    media = _tree(tmp_path)
    roots = _roots(tmp_path)
    locked(media / "day1" / "gate.mp4")
    assert _error(assets.probe_asset, roots, "media", "day1/gate.mp4", "ffprobe") == (
        403,
        "asset_access_denied",
    )
    locked(media / "day1")
    assert _error(assets.list_directory, roots, "media", "day1") == (403, "asset_access_denied")
    # The root itself can still be read, and still lists the folder.
    assert assets.list_roots(roots)["roots"][0]["readable"] is True
    names = [e["name"] for e in assets.list_directory(roots, "media")["entries"]]
    assert names == ["day1", "top.mkv"]


def test_a_refusal_macos_gives_only_on_reading_is_remembered_until_a_read_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    media = _tree(tmp_path)
    refusals = assets.Refusals()
    real_scandir = os.scandir
    refusing = True

    def scandir(path):  # type: ignore[no-untyped-def]
        # macOS privacy: the folder's permissions allow it, reading it does not.
        if refusing and Path(path) == media:
            raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
        return real_scandir(path)

    monkeypatch.setattr(assets.os, "scandir", scandir)
    roots = assets.media_roots(["media"], tmp_path, refusals)
    # Not read yet: the engine does not know, and reading would ask the user.
    assert assets.list_roots(roots)["roots"][0]["readable"] is True
    assert _error(assets.list_directory, roots, "media") == (403, "asset_access_denied")
    # Requests build their roots anew; the refusal is kept with the engine.
    roots = assets.media_roots(["media"], tmp_path, refusals)
    assert assets.list_roots(roots)["roots"][0]["readable"] is False
    # Allowed in System Settings: listing the roots reads a refused root again,
    # which asks nothing once refused, and sees access given back.
    refusing = False
    assert assets.list_roots(roots)["roots"][0]["readable"] is True
    # A read under the root clears a refusal too.
    refusing = True
    assert _error(assets.list_directory, roots, "media") == (403, "asset_access_denied")
    refusing = False
    assert assets.list_directory(roots, "media", "day1")["entries"]
    assert "readable" in assets.list_roots(roots)["roots"][0]
    assert media not in refusals


def test_a_file_macos_refuses_to_open_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    _tree(tmp_path)
    real_open = Path.open

    def refused_open(self: Path, *args, **kwargs):  # type: ignore[no-untyped-def]
        if self.name == "gate.mp4":
            raise PermissionError(errno.EPERM, "Operation not permitted", str(self))
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", refused_open)
    assert _error(assets.media_file, _roots(tmp_path), "media", "day1/gate.mp4") == (
        403,
        "asset_access_denied",
    )


def test_an_acl_can_grant_what_the_mode_bits_refuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tree(tmp_path)
    monkeypatch.setattr(assets, "_mode_permits", lambda info, wanted: False)
    assert assets.list_roots(_roots(tmp_path))["roots"][0]["readable"] is True


@needs_permissions
def test_a_root_inside_a_refused_folder_is_listed_as_refused(tmp_path: Path, locked) -> None:
    _tree(tmp_path)
    roots = _roots(tmp_path, "media/day1")
    locked(tmp_path / "media")
    # The root cannot even be looked up: it may exist, and cannot be read.
    assert assets.list_roots(roots)["roots"] == [
        {"root": "media/day1", "available": True, "readable": False}
    ]
    assert _error(assets.list_directory, roots, "media/day1") == (403, "asset_access_denied")


def test_probe_refuses_directories_other_files_and_unreadable_media(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probed: list[Path]
) -> None:
    _tree(tmp_path)
    roots = _roots(tmp_path)
    for path in ("day1", "day1/notes.txt"):
        assert _error(assets.probe_asset, roots, "media", path, "ffprobe") == (
            422,
            "unsupported_asset",
        )
    assert not probed
    with pytest.raises(assets.AssetError) as caught:
        assets.probe_asset(roots, "media", "day1/lane.pcapng", "ffprobe")
    assert caught.value.code == "probe_failed" and str(tmp_path) not in caught.value.message

    def broken(path: Path, **_: object) -> MediaInfo:
        raise ProbeError(f"ffprobe failed on {path}: invalid data")

    monkeypatch.setattr(assets, "probe", broken)
    with pytest.raises(assets.AssetError) as caught:
        assets.probe_asset(roots, "media", "day1/gate.mp4", "ffprobe")
    assert caught.value.code == "probe_failed" and str(tmp_path) not in caught.value.message


def test_media_roots_config_is_validated_and_needs_no_restart(tmp_path: Path) -> None:
    config = tmp_path / "cameras.yaml"

    def stack(control: str):
        return parse_stack_text(f"control: {control}\ncameras: []\n", config, allow_empty=True)

    before = stack("{enabled: true}")
    after = stack("{enabled: true, media_roots: [media/, ~/clips]}")
    assert after.control.media_roots == ["media", "~/clips"]
    assert plan_changes(before, after).restart_required == ()
    assert plan_changes(before, stack("{enabled: true, port: 1}")).restart_required
    with pytest.raises(ConfigError, match="listed twice"):
        stack("{media_roots: [media, media/]}")
    with pytest.raises(ConfigError):
        stack("{media_roots: ['']}")
    v2 = parse_stack_text(
        "version: 2\ncontrol: {media_roots: [media]}\ncameras: []\n", config, allow_empty=True
    )
    assert v2.control.media_roots == ["media"]


def test_listing_skips_names_that_are_not_utf8_and_files_that_vanish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    media = _tree(tmp_path)
    try:
        (Path(os.fsdecode(bytes(media / "day1") + b"/caf\xe9.mp4"))).write_bytes(b"x")
    except OSError:
        # Filesystems that store names as Unicode (APFS) refuse such a name.
        assert not sys.platform.startswith("linux")
    original = Path.stat

    def stat(self: Path, *args, **kwargs):
        if self.name == "b.MOV":
            raise FileNotFoundError(self)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    listed = assets.list_directory(_roots(tmp_path), "media", "day1")
    names = [e["name"] for e in listed["entries"]]
    assert names == ["gate.mp4", "lane.pcapng"]
    json.dumps(listed).encode("utf-8")  # What the API sends must encode.


pytest.importorskip("fastapi")


def test_api_lists_and_probes_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probed: list[Path]
) -> None:
    from test_control_v2_writes import _client, _owner

    _tree(tmp_path)
    owner = _owner(
        tmp_path,
        monkeypatch,
        "version: 2\ncontrol: {enabled: true, port: 0, media_roots: [media, gone]}\ncameras: []\n",
    )
    monkeypatch.setattr(
        "vcam.synchronized.admit_source",
        lambda path: CopySource(path, Fraction(25), (), (0,), 1, "x"),
    )
    with _client(owner) as client:
        assert "assets" in client.get("status").json()["capabilities"]
        assert client.get("assets").json() == {
            "roots": [
                {"root": "media", "available": True, "readable": True},
                {"root": "gone", "available": False, "readable": False},
            ]
        }
        listed = client.get("assets", params={"root": "media", "path": "day1"}).json()
        assert [e["name"] for e in listed["entries"]] == ["b.MOV", "gate.mp4", "lane.pcapng"]
        assert "asset-depth" in client.get("status").json()["capabilities"]
        for depth, expected in (("0", ["day1", "top.mkv"]), ("1", None), ("all", None)):
            deep = client.get("assets", params={"root": "media", "depth": depth})
            assert deep.status_code == 200, deep.json()
            names = [e["path"] for e in deep.json()["entries"]]
            assert names == (
                expected or ["day1", "top.mkv", "day1/b.MOV", "day1/gate.mp4", "day1/lane.pcapng"]
            )
        result = client.post("assets/probe", json={"root": "media", "path": "day1/gate.mp4"})
        assert result.status_code == 200, result.json()
        assert result.json()["scene"]["eligible"] and result.json()["media"]["width"] == 320

        def error(response) -> tuple[int, str]:
            return response.status_code, response.json()["error"]["code"]

        assert error(client.get("assets", params={"root": "nope"})) == (
            404,
            "asset_root_not_found",
        )
        assert error(client.get("assets", params={"root": "media", "path": "../x"})) == (
            422,
            "invalid_asset_path",
        )
        assert error(client.get("assets", params={"depth": "all"})) == (422, "invalid_request")
        assert client.get("assets", params={"depth": "0"}).status_code == 200
        for depth in ("-1", "deep", "100", "1.5", ""):
            bad = client.get("assets", params={"root": "media", "depth": depth})
            assert error(bad) == (422, "invalid_request"), depth
        assert error(client.post("assets/probe", json={"root": "media", "path": "day1"})) == (
            422,
            "unsupported_asset",
        )
        assert error(client.post("assets/probe", json={"root": "media", "extra": 1})) == (
            422,
            "invalid_request",
        )
        if os.geteuid() != 0:
            mode = (tmp_path / "media").stat().st_mode
            (tmp_path / "media").chmod(0)
            try:
                refused = client.get("assets", params={"root": "media", "path": "day1"})
                assert error(refused) == (403, "asset_access_denied")
                assert client.get("assets").json()["roots"][0]["readable"] is False
            finally:
                (tmp_path / "media").chmod(mode)
        taken = 0
        while owner.media_slots.acquire(blocking=False):
            taken += 1
        try:
            busy = client.post("assets/probe", json={"root": "media", "path": "top.mkv"})
            assert error(busy) == (429, "diagnostics_busy")
        finally:
            for _ in range(taken):
                owner.media_slots.release()


def test_api_applies_a_media_roots_change_without_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_control_v2_writes import _applied, _client, _owner

    _tree(tmp_path)
    text = "version: 2\ncontrol: {enabled: true, port: 0}\ncameras: []\n"
    owner = _owner(tmp_path, monkeypatch, text)
    with _client(owner) as client:
        assert client.get("assets").json() == {"roots": []}
        roots = text.replace("port: 0}", "port: 0, media_roots: [media]}")
        plan = client.post("config/plan", json={"text": roots}).json()
        assert plan["restart_required"] == [], plan
        _applied(owner, client, client.post("config/apply", json={"plan_id": plan["plan_id"]}))
        assert client.get("assets").json() == {
            "roots": [{"root": "media", "available": True, "readable": True}]
        }
        # Other control settings still only take effect on the next `vcam run`.
        moved = roots.replace("port: 0", "port: 1")
        assert client.post("config/plan", json={"text": moved}).json()["restart_required"]


ROOTS_FILE = (
    "version: 2\n"
    "control:\n"
    "  enabled: true  # the console connects here\n"
    "  port: 0\n"
    "cameras:\n"
    "  - id: gate\n"
    "    sensors: [{id: cam, source: media/day1/gate.mp4}]\n"
    "    streams: [{name: main, sensor: cam}]\n"
)


def _fail(response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


def test_api_replaces_the_media_roots_and_restarts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_control_v2_writes import _applied, _client, _owner

    _tree(tmp_path)
    monkeypatch.setattr("vcam.reconcile.probe", lambda p, **kw: MediaInfo(path=p, codec="h264"))
    owner = _owner(tmp_path, monkeypatch, ROOTS_FILE)
    config = owner.config_path
    assert config is not None
    with _client(owner) as client:
        assert "asset-roots" in client.get("status").json()["capabilities"]
        clips = str(tmp_path / "media" / "day1")

        # A dry run answers with the plan and changes nothing.
        preview = client.put(
            "assets/roots", params={"dry_run": True}, json={"roots": ["media/", clips]}
        )
        assert preview.status_code == 200, preview.json()
        plan = preview.json()
        assert not plan["disruptive"] and plan["restart_required"] == []
        assert plan["cameras"] == [{"id": "gate", "effect": "none"}]
        assert config.read_text() == ROOTS_FILE
        assert client.get("assets").json() == {"roots": []}

        _applied(owner, client, client.put("assets/roots", json={"roots": ["media/", clips]}))
        assert client.get("assets").json() == {
            "roots": [
                {"root": "media", "available": True, "readable": True},
                {"root": clips, "available": True, "readable": True},
            ]
        }
        text = config.read_text()
        assert "# the console connects here" in text
        stored = parse_stack_text(text, config, allow_empty=True)
        assert stored.control.media_roots == ["media", clips]
        assert stored.control.enabled and stored.cameras == owner.target_stack.cameras

        # Removing a root changes what is listed, not what plays.
        removed = client.put("assets/roots", params={"dry_run": True}, json={"roots": [clips]})
        assert removed.json()["cameras"] == [{"id": "gate", "effect": "none"}]
        _applied(owner, client, client.put("assets/roots", json={"roots": []}))
        assert client.get("assets").json() == {"roots": []}
        assert parse_stack_text(config.read_text(), config, allow_empty=True).cameras


def test_api_adds_the_control_section_only_when_there_are_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_control_v2_writes import _applied, _client, _owner

    text = "version: 2\n# cameras are added from the console\ncameras: []\n"
    owner = _owner(tmp_path, monkeypatch, text)
    config = owner.config_path
    assert config is not None
    with _client(owner) as client:
        _applied(owner, client, client.put("assets/roots", json={"roots": []}))
        assert config.read_text() == text
        _applied(owner, client, client.put("assets/roots", json={"roots": ["media"]}))
        written = config.read_text()
        assert written.index("control:") < written.index("cameras:")
        assert "# cameras are added from the console" in written
        assert client.get("assets").json() == {
            "roots": [{"root": "media", "available": False, "readable": False}]
        }


@pytest.mark.parametrize(
    ("body", "path", "code"),
    [
        ({}, "roots", "missing"),
        ({"roots": ["media"], "recursive": True}, "recursive", "extra_forbidden"),
        ({"roots": "media"}, "roots", "list_type"),
        ({"roots": [7]}, "roots.0", "string_type"),
        ({"roots": [" "]}, "roots", "value_error"),
        ({"roots": ["media", "media/"]}, "roots", "value_error"),
        ({"roots": ["a\\b"]}, "roots", "value_error"),
        ({"roots": [f"r{n}" for n in range(65)]}, "roots", "too_long"),
        ({"roots": ["x" * 1025]}, "roots.0", "string_too_long"),
    ],
)
def test_api_refuses_invalid_media_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: dict, path: str, code: str
) -> None:
    from test_control_v2_writes import _client, _owner

    text = "version: 2\ncontrol: {enabled: true, port: 0}\ncameras: []\n"
    owner = _owner(tmp_path, monkeypatch, text)
    with _client(owner) as client:
        response = client.put("assets/roots", json=body)
        assert _fail(response) == (422, "validation_failed"), response.json()
        errors = response.json()["error"]["details"]["errors"]
        assert (errors[0]["path"], errors[0]["code"]) == (path, code)
        assert owner.config_path is not None and owner.config_path.read_text() == text


def test_api_guards_a_roots_change_like_any_other_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_control_v2_writes import _client, _owner

    owner = _owner(
        tmp_path, monkeypatch, "version: 2\ncontrol: {enabled: true, port: 0}\ncameras: []\n"
    )
    with _client(owner) as client:
        body = {"roots": ["media"]}
        stale = client.put("assets/roots", json=body, headers={"If-Match": "0" * 64})
        assert _fail(stale) == (412, "revision_mismatch")
        del client.headers["If-Match"]
        assert client.put("assets/roots", json={"roots": ["media"]}).status_code == 428
        assert client.get("assets").json() == {"roots": []}


def test_api_changes_roots_only_in_a_version_2_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_control_v2_writes import _client, _owner

    owner = _owner(tmp_path, monkeypatch, "control: {enabled: true, port: 0}\ncameras: []\n")
    with _client(owner) as client:
        refused = client.put("assets/roots", json={"roots": ["media"]})
        assert _fail(refused) == (409, "config_version_mismatch")
