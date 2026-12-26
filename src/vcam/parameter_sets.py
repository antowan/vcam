"""Profile and picture size of a video stream, from its sequence parameter set.

An H.264 or H.265 stream describes itself in its SPS, which the SDP carries.
Only the fields up to the picture size are read (ITU-T H.264 §7.3.2.1,
H.265 §7.3.2.2).
"""

from __future__ import annotations

from dataclasses import dataclass

_H264_SPS = 7
_H265_SPS = 33

_H264_PROFILES = {
    66: "Baseline",
    77: "Main",
    88: "Extended",
    100: "High",
    110: "High 10",
    122: "High 4:2:2",
    244: "High 4:4:4 Predictive",
}
#: Profiles whose SPS describes the chroma format and the scaling lists.
_H264_HIGH = frozenset({100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135})
_H265_PROFILES = {1: "Main", 2: "Main 10", 3: "Main Still Picture", 4: "Range Extensions"}


@dataclass(frozen=True, slots=True)
class Picture:
    profile: str | None
    width: int
    height: int


class _Bits:
    """Reads an SPS bit by bit, without its emulation prevention bytes."""

    def __init__(self, unit: bytes) -> None:
        self._data = unit.replace(b"\x00\x00\x03", b"\x00\x00")
        self._at = 0

    def bits(self, count: int) -> int:
        end = self._at + count
        if end > 8 * len(self._data):
            raise ValueError("the parameter set is cut short")
        value = int.from_bytes(self._data[self._at // 8 : (end + 7) // 8], "big")
        self._at = end
        return (value >> (-end % 8)) & ((1 << count) - 1)

    def ue(self) -> int:
        """An unsigned Exp-Golomb code."""
        zeros = 0
        while not self.bits(1):
            zeros += 1
            if zeros > 32:
                raise ValueError("not an Exp-Golomb code")
        return (1 << zeros) - 1 + self.bits(zeros)

    def se(self) -> int:
        code = self.ue()
        return (code + 1) // 2 if code & 1 else -(code // 2)


def describe(encoding: str, units: list[bytes]) -> Picture | None:
    """The picture that ``units`` (NAL units of ``encoding``) declare, or None."""
    for unit in units:
        try:
            if encoding == "H264" and unit[0] & 0x1F == _H264_SPS:
                return _h264(_Bits(unit[1:]))
            if encoding in {"H265", "HEVC"} and (unit[0] >> 1) & 0x3F == _H265_SPS:
                return _h265(_Bits(unit[2:]))
        except (IndexError, ValueError):
            return None
    return None


def _h264(read: _Bits) -> Picture:
    profile, constraints = read.bits(8), read.bits(8)
    read.bits(8)  # level
    read.ue()  # SPS id
    chroma = 1
    if profile in _H264_HIGH:
        chroma = read.ue()
        separate = read.bits(1) if chroma == 3 else 0
        read.ue(), read.ue(), read.bits(1)  # bit depths, transform bypass
        if read.bits(1):
            for index in range(8 if chroma != 3 else 12):
                if read.bits(1):
                    _skip_scaling_list(read, 16 if index < 6 else 64)
        if separate:
            chroma = 0
    read.ue()  # frame number length
    order = read.ue()
    if order == 0:
        read.ue()
    elif order == 1:
        read.bits(1), read.se(), read.se()
        for _ in range(read.ue()):
            read.se()
    read.ue(), read.bits(1)  # reference frames, gaps allowed
    width, units = 16 * (read.ue() + 1), read.ue() + 1
    fields = 1 if read.bits(1) else 2  # frames only, or fields too
    if fields == 2:
        read.bits(1)
    read.bits(1)  # direct inference
    height = 16 * units * fields
    if read.bits(1):
        across = 2 if chroma in {1, 2} else 1
        down = (2 if chroma == 1 else 1) * fields
        width -= across * (read.ue() + read.ue())
        height -= down * (read.ue() + read.ue())
    name = _H264_PROFILES.get(profile)
    if profile == 66 and constraints & 0x40:
        name = "Constrained Baseline"
    return Picture(name, width, height)


def _skip_scaling_list(read: _Bits, size: int) -> None:
    last = following = 8
    for _ in range(size):
        if following:
            following = (last + read.se()) % 256
        last = following or last


def _h265(read: _Bits) -> Picture:
    read.bits(4)  # VPS id
    layers = read.bits(3)
    read.bits(1)
    profile = read.bits(8) & 0x1F
    read.bits(32), read.bits(48), read.bits(8)  # compatibility, constraints, level
    if layers:
        present = [(read.bits(1), read.bits(1)) for _ in range(layers)]
        read.bits(2 * (8 - layers))
        for has_profile, has_level in present:
            read.bits(88 * has_profile + 8 * has_level)
    read.ue()  # SPS id
    chroma = read.ue()
    if chroma == 3 and read.bits(1):
        chroma = 0
    width, height = read.ue(), read.ue()
    if read.bits(1):
        width -= (2 if chroma in {1, 2} else 1) * (read.ue() + read.ue())
        height -= (2 if chroma == 1 else 1) * (read.ue() + read.ue())
    return Picture(_H265_PROFILES.get(profile), width, height)
