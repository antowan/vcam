"""The analysis of the network-faults load harness (scripts/network_load.py)."""

from __future__ import annotations

import os

import pytest
from scripts.network_load import cpu_seconds, lateness, parse_cputime


@pytest.mark.parametrize(
    ("text", "seconds"), [("0:01.25\n", 1.25), ("12:03.50", 723.5), ("1:02:03", 3723)]
)
def test_ps_cpu_time_is_read_in_seconds(text: str, seconds: float) -> None:
    assert parse_cputime(text) == seconds


def test_this_process_has_used_cpu_time() -> None:
    assert cpu_seconds(os.getpid()) > 0


def test_lateness_is_counted_from_the_earliest_packet_in_any_loop() -> None:
    offsets = {"a": 0.0, "b": 1.0, "c": 3.9}
    # The third loop of a 4 s capture and the start of the fourth; b is 20 ms late.
    arrivals = [("a", 108.0), ("b", 109.02), ("c", 111.9), ("a", 112.005)]
    assert lateness(arrivals, offsets, 4.0) == pytest.approx([0, 20, 0, 5], abs=1e-6)


def test_packets_the_capture_repeats_are_left_out() -> None:
    assert lateness([("unknown", 5.0)], {"a": 0.0}, 4.0) == []
