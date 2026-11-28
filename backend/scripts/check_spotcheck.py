"""Independent recomputation of the closed-shift misdispatch estimate.

Run from the project root with the backend on ``PYTHONPATH``.  The script
reads the project's real domain entry points, but recomputes the allocation and
the estimate with plain arithmetic instead of calling the private helpers, so a
regression in ``spotcheck.py`` is caught rather than mirrored.

    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=backend \
      python backend/scripts/check_spotcheck.py
"""

import sys

from src.domain.spotcheck import (
    ESTIMATED,
    NO_DISPATCH,
    create_state,
    apply_returns,
    station_pools,
)
from src.domain.settings import STATIONS


def sample_rows():
    rows = []
    for index in range(9):
        rows.append({'id': f'SR-A{index:02d}', 'station': 'blade', 'predicted_label': 'blade'})
    for index in range(6):
        rows.append({'id': f'SR-B{index:02d}', 'station': 'boot', 'predicted_label': 'boot'})
    for index in range(3):
        rows.append({'id': f'SR-C{index:02d}', 'station': 'fastener', 'predicted_label': 'fastener'})
    return rows


def manual_estimate(pools, first, second, misrouted):
    """Recompute the estimate without the domain helpers."""

    total = 0
    checked = 0
    for station in STATIONS:
        pool = pools[station]
        first_sample = first.get(station, [])
        second_sample = second.get(station, [])
        first_bad = sum(misrouted.get(ticket, False) for ticket in first_sample)
        second_bad = sum(misrouted.get(ticket, False) for ticket in second_sample)
        remaining = len(pool) - len(first_sample)
        if remaining == 0:
            total += first_bad
        else:
            assert second_sample, f'{station} 需要有追加抽查才能折算'
            total += first_bad + (second_bad / len(second_sample)) * remaining
        checked += first_bad + second_bad
    return total, checked


def main() -> int:
    rows = sample_rows()
    state = create_state(rows, 2, 6, seed=11)
    assert state['status'] != NO_DISPATCH
    # First round: only blade is bad.
    first = state['first_sample']
    first_slips = [{'ticket_id': t, 'misrouted': t.startswith('SR-A')}
                   for sample in first.values() for t in sample]
    state = apply_returns(state, first_slips)

    pools = station_pools(rows)
    rates = {}
    for station in STATIONS:
        sample = first.get(station, [])
        rates[station] = (sum(t.startswith('SR-A') for t in sample) / len(sample)) if sample else 0

    # Manual allocation: one reserved per unchecked station, rest by descending rate.
    remaining = {s: len(pools[s]) - len(first[s]) for s in STATIONS}
    candidates = [s for s in STATIONS if remaining[s] > 0]
    expected = {s: 0 for s in STATIONS}
    assert 6 >= len(candidates)
    for station in candidates:
        expected[station] = 1
    leftover = 6 - len(candidates)
    for station in sorted(candidates, key=lambda s: (-rates[s], list(STATIONS).index(s))):
        take = min(leftover, remaining[station] - expected[station])
        expected[station] += take
        leftover -= take
    assert state['allocation'] == expected, (state['allocation'], expected)

    second = state['second_sample']
    for station in STATIONS:
        assert set(second[station]) <= set(pools[station]) - set(first[station])

    # Second round: every additional blade skate is bad, everything else is fine.
    second_slips = [{'ticket_id': t, 'misrouted': t.startswith('SR-A')}
                    for sample in second.values() for t in sample]
    state = apply_returns(state, second_slips)
    assert state['status'] == ESTIMATED

    misrouted = {t: t.startswith('SR-A') for sample in first.values() for t in sample}
    misrouted.update({t: t.startswith('SR-A') for sample in second.values() for t in sample})
    total, checked = manual_estimate(pools, first, second, misrouted)
    assert abs(state['estimate']['total'] - total) < 1e-9, (state['estimate']['total'], total)
    assert state['estimate']['observed_misroutes'] == checked

    # Retrying the same slips must not redraw anything.
    again = apply_returns(state, first_slips + second_slips)
    assert again['second_sample'] == second
    assert again['estimate'] == state['estimate']

    # Insufficient budget yields no estimate.
    starved = create_state(rows, 1, 2, seed=11)
    slips = [{'ticket_id': t, 'misrouted': False}
             for sample in starved['first_sample'].values() for t in sample]
    starved = apply_returns(starved, slips)
    assert starved['status'] == 'insufficient_quota'
    assert starved['estimate'] is None

    print(f'ok total={total:.6f} observed={checked} allocation={expected}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
