"""The fault stage between a server and one reader, packet by packet."""

from __future__ import annotations

import itertools
import threading
import time

import pytest
from pydantic import ValidationError

from vcam.netfaults import FaultStage, NetworkFaults, Outage, OutageMode, outage_down


def stage(**values: object) -> FaultStage[int]:
    return FaultStage.build(NetworkFaults.model_validate({"seed": 7, **values}))


def run(faults: FaultStage[int], count: int, *, gap: float = 0.001, size: int = 100) -> list[int]:
    """Push ``count`` packets ``gap`` seconds apart, then collect everything due."""
    for index in range(count):
        faults.push(index, size, index * gap)
    return faults.pop_due(float("inf"))


# -- values --------------------------------------------------------------------


def test_no_fault_is_the_default() -> None:
    faults = NetworkFaults()
    assert not faults.shapes_packets
    assert faults.outage is None


@pytest.mark.parametrize(
    ("written", "bits"),
    [(2_000_000, 2_000_000), ("2M", 2_000_000), ("800k", 800_000), ("1.5m", 1_500_000)],
)
def test_rate_is_written_as_a_bitrate(written: object, bits: int) -> None:
    assert NetworkFaults.model_validate({"rate": written}).rate == bits


@pytest.mark.parametrize(
    "values",
    [
        {"loss": 101},
        {"loss": -1},
        {"delay_ms": 10_001},
        {"reorder_gap": 0},
        {"rate": 0},
        {"rate": "fast"},
        {"delay_ms": 10, "jitter_ms": 20},
        {"outage": {"mode": "stall", "interval": 0, "duration": 5}},
        {"outage": {"mode": "unplug", "interval": 10, "duration": 5}},
        {"lose": 2},
    ],
)
def test_values_out_of_bounds_are_refused(values: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        NetworkFaults.model_validate(values)


# -- per packet ------------------------------------------------------------------


def test_without_faults_every_packet_leaves_in_order_at_once() -> None:
    faults = stage()
    for index in range(5):
        faults.push(index, 100, index * 0.01)
        assert faults.next_due() == pytest.approx(index * 0.01)
        assert faults.pop_due(index * 0.01) == [index]
    assert faults.counters.sent == faults.counters.received == 5


def test_loss_drops_about_the_share_asked_for() -> None:
    faults = stage(loss=10)
    sent = run(faults, 20_000)
    assert faults.counters.lost == 20_000 - len(sent)
    assert 0.09 < faults.counters.lost / 20_000 < 0.11


def test_the_same_seed_loses_the_same_packets() -> None:
    assert run(stage(loss=10), 2_000) == run(stage(loss=10), 2_000)
    assert run(stage(loss=10), 2_000) != run(stage(loss=10, seed=8), 2_000)


def test_burst_loss_keeps_the_share_and_loses_runs_of_packets() -> None:
    faults = stage(loss=5, loss_burst=4)
    sent = set(run(faults, 100_000))
    lost = [index for index in range(100_000) if index not in sent]
    runs, length = [], 1
    for previous, current in itertools.pairwise(lost):
        if current == previous + 1:
            length += 1
        else:
            runs.append(length)
            length = 1
    runs.append(length)
    assert 0.04 < len(lost) / 100_000 < 0.06
    assert 3.2 < sum(runs) / len(runs) < 4.8


def test_total_loss_loses_everything() -> None:
    assert run(stage(loss=100), 100) == []
    assert run(stage(loss=100, loss_burst=10), 100) == []


def test_duplicates_send_a_packet_twice_in_a_row() -> None:
    faults = stage(duplicate=10)
    sent = run(faults, 10_000)
    assert len(sent) == 10_000 + faults.counters.duplicated
    assert 0.08 < faults.counters.duplicated / 10_000 < 0.12
    assert sorted(sent) == sent, "a duplicate follows its original"


def test_a_reordered_packet_comes_after_the_gap() -> None:
    faults = stage(reorder=100, reorder_gap=2)
    faults.push(0, 100, 0.0)
    assert faults.pop_due(0.0) == [], "held behind the next two"
    faults.update(NetworkFaults())
    for index in (1, 2):
        faults.push(index, 100, index * 0.01)
    assert faults.pop_due(float("inf")) == [1, 2, 0]
    assert faults.counters.reordered == 1


def test_reordering_only_some_packets_puts_them_out_of_order() -> None:
    faults = stage(reorder=5, reorder_gap=3)
    sent = run(faults, 2_000)
    late = sum(1 for previous, current in itertools.pairwise(sent) if current < previous)
    assert late > 0
    assert len(set(sent)) == len(sent), "late, not lost or doubled"
    assert len(sent) + faults.queued == 2_000, "the last ones are still held"


def test_delay_moves_every_packet_later() -> None:
    faults = stage(delay_ms=200)
    faults.push(1, 100, 1.0)
    assert faults.next_due() == pytest.approx(1.2)
    assert faults.pop_due(1.19) == []
    assert faults.pop_due(1.2) == [1]


def test_jitter_spreads_arrival_but_keeps_order() -> None:
    faults = stage(delay_ms=100, jitter_ms=50)
    dues = []
    for index in range(1_000):
        faults.push(index, 100, index * 0.02)
        dues.append(faults.next_due())
        assert faults.pop_due(float("inf")) == [index]
    delays = [due - index * 0.02 for index, due in enumerate(dues) if due is not None]
    assert min(delays) >= 0.05 - 1e-9
    assert max(delays) <= 0.15 + 1e-9
    assert max(delays) - min(delays) > 0.05


def test_jitter_covers_its_range_without_crowding_the_top() -> None:
    faults = stage(delay_ms=300, jitter_ms=50)
    delays = []
    for index in range(20_000):
        now = index * 0.005  # 200 packets/s
        faults.push(index, 100, now)
        due = faults.next_due()
        assert due is not None
        delays.append((due - now) * 1000)
        faults.pop_due(float("inf"))
    delays.sort()
    assert 290 < delays[len(delays) // 2] < 310
    assert delays[len(delays) // 20] < 260 and delays[-len(delays) // 20] > 340
    assert delays[0] >= 250 - 1e-6 and delays[-1] <= 350 + 1e-6


def test_jitter_without_room_keeps_fifo_order() -> None:
    faults = stage(delay_ms=50, jitter_ms=50)
    sent = run(faults, 500, gap=0.0005)
    assert sent == sorted(sent)


def test_rate_spaces_packets_by_their_size() -> None:
    faults = stage(rate=80_000)  # 10 kB/s: a 100-byte packet takes 10 ms
    for index in range(3):
        faults.push(index, 100, 0.0)
    dues = []
    while (due := faults.next_due()) is not None:
        dues.append(due)
        faults.pop_due(due)
    assert dues == pytest.approx([0.01, 0.02, 0.03])


def test_a_full_queue_drops_the_newest_packets() -> None:
    faults = stage(rate=80_000, queue_ms=50)
    sent = run(faults, 20, gap=0.0)
    assert sent == list(range(6)), "50 ms of queue holds five packets behind the first"
    assert faults.counters.queue_drops == 14


def test_rtcp_is_never_lost_only_delayed() -> None:
    faults = stage(loss=100, delay_ms=500)
    faults.push(1, 100, 0.0, faulted=False)
    assert faults.pop_due(0.5) == [1]
    assert faults.counters.lost == 0


def test_new_values_apply_to_the_packets_to_come() -> None:
    faults = stage(delay_ms=100)
    faults.push(0, 100, 0.0)
    faults.update(NetworkFaults())
    faults.push(1, 100, 0.01)
    assert faults.pop_due(0.01) == [], "FIFO: the delayed packet still goes first"
    assert faults.pop_due(0.1) == [0, 1]


def test_clear_forgets_what_was_queued_and_held() -> None:
    faults = stage(delay_ms=100)
    faults.push(0, 100, 0.0)
    faults.push(1, 100, 0.0)
    assert faults.queued == 2
    assert faults.clear() == 2
    assert faults.next_due() is None
    assert faults.counters.outage_drops == 2


# -- outages ---------------------------------------------------------------------


def test_an_outage_follows_its_healthy_interval() -> None:
    outage = Outage(mode=OutageMode.STALL, interval=10, duration=2)
    assert [outage_down(outage, t) for t in (0, 9.9, 10, 11.9, 12, 21.9, 22)] == [
        False,
        False,
        True,
        True,
        False,
        False,
        True,
    ]
    assert not outage_down(None, 11)
    assert not outage_down(outage, -1)


def test_rtcp_takes_the_delay_and_keeps_its_place() -> None:
    faults = stage(delay_ms=80, loss=100)
    faults.update(NetworkFaults(delay_ms=80))
    faults.push(1, 100, 0.0)
    faults.push(2, 100, 0.001, faulted=False)
    assert faults.pop_due(0.05) == []
    assert faults.pop_due(0.1) == [1, 2]


def test_held_packets_go_out_when_the_stream_ends() -> None:
    faults = stage(reorder=100, reorder_gap=5)
    faults.push(1, 100, 0.0)
    assert faults.pop_due(1.0) == []
    faults.release_held()
    assert faults.pop_due(1.0) == [1]


def test_new_faults_start_their_own_pattern_and_the_same_ones_do_not() -> None:
    def lost(before: int, *, again: bool = False) -> list[int]:
        """The packets lost of 200 sent after ``before`` others, once the faults change."""
        stage: FaultStage[int] = FaultStage.build(NetworkFaults())
        for number in range(before):
            stage.push(number, 100, 0.0)
        seeded = NetworkFaults(loss=10, loss_burst=3, seed=42)
        stage.update(seeded)
        gone = []
        for number in range(200):
            if again and number == 100:
                stage.update(NetworkFaults(loss=10, loss_burst=3, seed=42))
            count = stage.counters.lost
            stage.push(number, 100, 1.0)
            if stage.counters.lost > count:
                gone.append(number)
        return gone

    assert lost(0) == lost(57) != []
    assert lost(0, again=True) == lost(0), "a reload that changes nothing leaves the pattern"


def test_faults_can_change_while_another_thread_sends() -> None:
    stage: FaultStage[int] = FaultStage.build(NetworkFaults(delay_ms=9, jitter_ms=5))
    stop, failures = threading.Event(), []

    def send() -> None:
        now = 0.0
        while not stop.is_set():
            now += 0.001
            try:
                stage.push(1, 100, now)
                stage.push(1, 100, now, faulted=False)
                stage.pop_due(now)
            except Exception as exc:
                failures.append(exc)
                return

    sender = threading.Thread(target=send)
    sender.start()
    faults = [NetworkFaults(delay_ms=9, jitter_ms=jitter) for jitter in (5, 6)]
    try:
        for number in range(20_000):
            stage.update(faults[number % 2])
            if number % 20 == 0:
                time.sleep(0)  # let the other thread in
    finally:
        stop.set()
        sender.join()
    assert failures == []
