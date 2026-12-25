"""Profile and size read from the SPS of real encoders (libx264, libx265, VideoToolbox)."""

from __future__ import annotations

import base64

import pytest

from vcam.parameter_sets import Picture, describe

SETS = [
    ("H264", "Z2QAKKzZQHgCJ+XARAAAAwAEAAADAMg8YMZY", Picture("High", 1920, 1080)),
    (
        "H264",
        "Z0LAHtkAoC/5cBEAAAMAAQAAAwAyDxYuSA==",
        Picture("Constrained Baseline", 640, 360),
    ),
    # Interlaced: cropped by field.
    ("H264", "Z2QAKKzZQHgET94CIAAAAwAgAAAGQ+LFssA=", Picture("High", 1920, 1080)),
    ("H264", "Z3oAILbNlAVgYebwEQAAAwABAAADADIPGDGW", Picture("High 4:2:2", 1366, 768)),
    # With scaling lists.
    ("H264", "Z/QAHpGbKBsHvF+AiAAAAwAIAAADAZB4sWyw", Picture("High 4:4:4 Predictive", 854, 480)),
    ("H264", "J2QAH6xWgFAFuQ==", Picture("High", 1280, 720)),
    (
        "H265",
        "QgEBAiAAAAMAkAAAAwAAAwB4oAPAgBDk2WVmkkyvAWgIAAADAAgAAAMAyEA=",
        Picture("Main 10", 1920, 1080),
    ),
    # Three temporal layers.
    (
        "H265",
        "QgEEAWAAAAMAkAAAAwAAAwB4AACgAqyAMB15ZWUrKVlkkyvAWgIAAAMAAgAAAwAyEA==",
        Picture("Main", 1366, 768),
    ),
    (
        "HEVC",
        "QgEBAWAAAAMAsAAAAwAAAwB4oAPAgBEHy4gXuRZFL/y5/E/rAWoEBAQB",
        Picture("Main", 1920, 1080),
    ),
]


@pytest.mark.parametrize(("encoding", "text", "picture"), SETS)
def test_the_profile_and_the_size(encoding: str, text: str, picture: Picture) -> None:
    other = b"\x68\xee\x3c\x80" if encoding == "H264" else b"\x40\x01\x0c\x01"
    assert describe(encoding, [other, base64.b64decode(text)]) == picture


@pytest.mark.parametrize(("encoding", "text", "picture"), SETS)
def test_a_cut_set_describes_nothing(encoding: str, text: str, picture: Picture) -> None:
    unit = base64.b64decode(text)
    for length in range(6):
        assert describe(encoding, [unit[:length]]) is None


def test_other_codecs_and_no_set() -> None:
    assert describe("JPEG", [b"\x67\x64"]) is None
    assert describe("H264", []) is None
