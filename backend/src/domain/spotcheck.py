"""Closed-shift spot checks and whole-batch misdispatch estimation.

Only signed-off direct dispatches are ever sampled.  Each station first draws
an equal-size random batch.  The remaining quota is handed out only after every
first-batch return slip is in: stations whose first batch showed a higher
misdispatch rate go first, while every station that still has unchecked skates
keeps at least one slot.  Stations then draw their extra sample from the skates
that have not been checked yet.

The estimate for one station is the confirmed first-batch misdispatches plus
the extra-batch misdispatch rate multiplied by the number of skates that were
left after the first batch (that remaining pool includes the extra sample
itself, so the rate is applied to the whole rest of the batch).  When the
quota cannot reserve one slot for every station with unchecked skates, no
estimate is produced.

``create_state`` opens a check and freezes the first sample; ``apply_returns``
records return slips and advances the state.  Both are deterministic: the same
seed, pools and returns always yield the same sample lists, and the additional
sample is drawn at most once.  Callers persist the returned dictionary and hand
it back unchanged to make retries idempotent.  ``run_check`` is a one-call
helper for the whole flow.
"""

from decimal import ROUND_HALF_UP, Decimal
from hashlib import sha256
from random import Random

from .settings import STATIONS

STATION_ORDER = tuple(STATIONS)

AWAITING_FIRST_RETURNS = "awaiting_first_returns"
AWAITING_ADDITIONAL_RETURNS = "awaiting_additional_returns"
ESTIMATED = "estimated"
INSUFFICIENT_QUOTA = "insufficient_quota"
NO_DISPATCH = "no_dispatch"

REASONS = {
    AWAITING_FIRST_RETURNS: "首批回单未齐，等待原单，暂不分配余下名额。",
    AWAITING_ADDITIONAL_RETURNS: "追加抽查回单未齐，等待原单。",
    ESTIMATED: "首批与追加抽查回单已齐，已给出整批错派数估算。",
    INSUFFICIENT_QUOTA: "余下名额不足以覆盖每个仍有未查鞋的工位，暂不估算。",
    NO_DISPATCH: "该运行没有已签直派工单，无需抽查。",
}


class ReturnConflict(ValueError):
    """A retried return slip disagrees with the result already on file."""


def station_pools(tickets: list[dict]) -> dict[str, list[str]]:
    """Group dispatched ticket ids by station, keeping a stable order."""

    pools = {station: [] for station in STATION_ORDER}
    for ticket in tickets:
        station = ticket.get("station")
        if station in pools:
            pools[station].append(str(ticket["id"]))
    for pool in pools.values():
        pool.sort()
    return pools


def _rng(seed, parts: tuple, pool: list[str]) -> Random:
    material = "|".join((str(seed), *map(str, parts), ",".join(pool)))
    return Random(int(sha256(material.encode("utf-8")).hexdigest(), 16))


def draw(pool: list[str], size: int, seed, *parts) -> list[str]:
    """Draw a reproducible random subset of a sorted pool."""

    size = min(max(int(size), 0), len(pool))
    if size <= 0:
        return []
    if size >= len(pool):
        return list(pool)
    chosen = _rng(seed, parts, list(pool)).sample(list(pool), size)
    return sorted(chosen)


def first_round(pools: dict[str, list[str]], initial_sample: int, seed) -> dict[str, list[str]]:
    return {
        station: draw(pool, initial_sample, seed, "round", 1, station)
        for station, pool in pools.items()
    }


def second_round(pools: dict[str, list[str]], first_samples: dict[str, list[str]],
                 allocation: dict[str, int], seed) -> dict[str, list[str]]:
    samples = {}
    for station in STATION_ORDER:
        checked = set(first_samples.get(station, ()))
        remaining = [ticket for ticket in pools.get(station, ()) if ticket not in checked]
        samples[station] = draw(remaining, int(allocation.get(station, 0)), seed, "round", 2, station)
    return samples


def first_rates(pools: dict[str, list[str]], first_samples: dict[str, list[str]],
                returns: dict[str, bool]) -> dict[str, float]:
    rates = {}
    for station in STATION_ORDER:
        sample = first_samples.get(station, ())
        confirmed = sum(bool(returns.get(ticket)) for ticket in sample)
        rates[station] = confirmed / len(sample) if sample else 0.0
    return rates


def unchecked_stations(pools: dict[str, list[str]], first_samples: dict[str, list[str]]) -> list[str]:
    return [
        station for station in STATION_ORDER
        if len(pools.get(station, ())) - len(first_samples.get(station, ())) > 0
    ]


def allocate_extra(pools: dict[str, list[str]], first_samples: dict[str, list[str]],
                   returns: dict[str, bool], extra_quota: int) -> tuple[dict[str, int], str]:
    """Reserve one slot per unchecked station, then follow the first-batch rate.

    The returned outcome is ``"ok"`` or ``"insufficient"``.  The priority order
    is descending first-batch misdispatch rate, ties broken by station order.
    """

    remaining = {
        station: len(pools.get(station, ())) - len(first_samples.get(station, ()))
        for station in STATION_ORDER
    }
    candidates = [station for station in STATION_ORDER if remaining[station] > 0]
    allocation = {station: 0 for station in STATION_ORDER}
    extra_quota = max(int(extra_quota), 0)
    if extra_quota < len(candidates):
        return allocation, "insufficient"
    for station in candidates:
        allocation[station] = 1
    leftover = extra_quota - len(candidates)
    rates = first_rates(pools, first_samples, returns)
    priority = sorted(
        candidates,
        key=lambda station: (-rates[station], STATION_ORDER.index(station)),
    )
    for station in priority:
        if leftover <= 0:
            break
        take = min(leftover, remaining[station] - allocation[station])
        allocation[station] += take
        leftover -= take
    return allocation, "ok"


def _complete(samples: dict[str, list[str]], returns: dict[str, bool]) -> bool:
    return all(ticket in returns for sample in samples.values() for ticket in sample)


def _estimate(pools: dict[str, list[str]], first_samples: dict[str, list[str]],
              second_samples: dict[str, list[str]], returns: dict[str, bool]) -> dict:
    station_rows = []
    total = 0.0
    first_round_misroutes = 0
    observed_misroutes = 0
    usable = True
    for station in STATION_ORDER:
        pool = pools.get(station, ())
        first = first_samples.get(station, ())
        second = second_samples.get(station, ())
        first_misroutes = sum(bool(returns.get(ticket)) for ticket in first)
        second_misroutes = sum(bool(returns.get(ticket)) for ticket in second)
        first_round_misroutes += first_misroutes
        observed_misroutes += first_misroutes + second_misroutes
        remaining = len(pool) - len(first)
        if remaining == 0:
            estimated = float(first_misroutes)
        elif not second:
            usable = False
            estimated = None
        else:
            estimated = first_misroutes + (second_misroutes / len(second)) * remaining
        if estimated is not None:
            total += estimated
        station_rows.append({
            "station": station,
            "station_name": STATIONS[station],
            "dispatched": len(pool),
            "first_sample": len(first),
            "first_misroutes": first_misroutes,
            "first_rate": round(first_misroutes / len(first), 6) if first else None,
            "remaining_after_first": remaining,
            "additional_allocated": len(second),
            "additional_sample": len(second),
            "additional_misroutes": second_misroutes,
            "additional_rate": round(second_misroutes / len(second), 6) if second else None,
            "estimated_misroutes": round(estimated, 6) if estimated is not None else None,
        })
    return {
        "usable": usable,
        "total": round(total, 6),
        "total_rounded": int(Decimal(repr(total)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
        "first_round_misroutes": first_round_misroutes,
        "observed_misroutes": observed_misroutes,
        "stations": station_rows,
    }


def create_state(dispatched: list[dict], first_sample_size: int, extra_quota: int | None,
                 seed: int | None = None) -> dict:
    """Open a spot check and freeze its first random sample."""

    pools = station_pools(dispatched)
    labels = {
        str(ticket["id"]): ticket.get("predicted_label")
        for ticket in dispatched if ticket.get("station") in STATION_ORDER
    }
    seed = 0 if seed is None else int(seed)
    first_samples = first_round(pools, first_sample_size, seed)
    state = {
        "seed": seed,
        "first_sample_size": max(int(first_sample_size), 0),
        "extra_quota": None if extra_quota is None else max(int(extra_quota), 0),
        "pools": pools,
        "labels": labels,
        "first_sample": first_samples,
        "second_sample": None,
        "allocation": None,
        "first_returns": {},
        "second_returns": {},
        "estimate": None,
        "status": NO_DISPATCH if not any(pools.values()) else AWAITING_FIRST_RETURNS,
    }
    return advance(state)


def _allocation_quota(state: dict) -> int:
    quota = state.get("extra_quota")
    if quota is None:
        return len(unchecked_stations(state["pools"], state["first_sample"]))
    return int(quota)


def quota_feasible(state: dict) -> bool:
    """Whether the remaining budget can reserve one slot per unchecked station."""

    return _allocation_quota(state) >= len(
        unchecked_stations(state.get("pools", {}), state.get("first_sample", {})))


def advance(state: dict) -> dict:
    """Move a state forward using the returns already on file."""

    state = dict(state)
    state["first_returns"] = dict(state.get("first_returns") or {})
    state["second_returns"] = dict(state.get("second_returns") or {})
    status = state.get("status")
    # ``no_dispatch`` and ``insufficient_quota`` are terminal: no extra draw can
    # ever happen, so later returns cannot change the conclusion.  ``estimated``
    # re-runs below so a corrected or replayed return still yields the same
    # estimate from the same frozen lists.
    if status in (NO_DISPATCH, INSUFFICIENT_QUOTA):
        return state
    if not _complete(state["first_sample"], state["first_returns"]):
        state["status"] = AWAITING_FIRST_RETURNS
        return state
    second = state.get("second_sample")
    if second is None:
        allocation, outcome = allocate_extra(
            state["pools"], state["first_sample"], state["first_returns"], _allocation_quota(state))
        state["allocation"] = allocation
        if outcome == "insufficient":
            state["status"] = INSUFFICIENT_QUOTA
            state["estimate"] = None
            return state
        state["second_sample"] = second_round(
            state["pools"], state["first_sample"], allocation, state["seed"])
        second = state["second_sample"]
        if not any(second.values()):
            estimate = _estimate(
                state["pools"], state["first_sample"], second, state["first_returns"])
            if not estimate["usable"]:
                state["status"] = INSUFFICIENT_QUOTA
                state["estimate"] = None
                return state
            state["estimate"] = estimate
            state["status"] = ESTIMATED
            return state
    if not _complete(second, state["second_returns"]):
        state["status"] = AWAITING_ADDITIONAL_RETURNS
        return state
    estimate = _estimate(
        state["pools"], state["first_sample"], second,
        {**state["first_returns"], **state["second_returns"]})
    if not estimate["usable"]:
        state["status"] = INSUFFICIENT_QUOTA
        state["estimate"] = None
        return state
    state["estimate"] = estimate
    state["status"] = ESTIMATED
    return state


def normalize_returns(entries) -> dict[str, bool]:
    """Turn several accepted return-slip shapes into ``ticket -> misrouted``."""

    if entries is None:
        return {}
    if isinstance(entries, dict) and set(entries) <= {"misrouted", "correct"} and any(
            isinstance(value, (list, tuple)) for value in entries.values()):
        combined = {ticket: True for ticket in (entries.get("misrouted") or ())}
        for ticket in entries.get("correct") or ():
            combined.setdefault(ticket, False)
        entries = combined
    if isinstance(entries, dict):
        entries = [{"ticket_id": key, "misrouted": value} for key, value in entries.items()]
    if not isinstance(entries, (list, tuple)):
        raise ValueError("回单须为记录列表或工单号到错派结果的映射。")
    resolved: dict[str, bool] = {}
    for entry in entries:
        if hasattr(entry, "model_dump"):
            entry = entry.model_dump()
        if not isinstance(entry, dict):
            raise ValueError("每条回单须为对象。")
        ticket = entry.get("ticket_id", entry.get("id"))
        if not isinstance(ticket, str) or not ticket.strip():
            raise ValueError("每条回单须写明报修单号。")
        ticket = ticket.strip().upper()
        value = None
        for key in ("misrouted", "misdispatch", "misroute", "is_misrouted", "wrong", "is_wrong"):
            if key in entry and entry[key] is not None:
                value = entry[key]
                break
        if value is None and "correct" in entry and entry["correct"] is not None:
            value = not bool(entry["correct"])
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in ("true", "1", "yes", "y", "是", "错派", "misrouted", "wrong"):
                value = True
            elif lowered in ("false", "0", "no", "n", "否", "正确", "ok", "correct"):
                value = False
        if isinstance(value, (int, float)) and value in (0, 1):
            value = bool(value)
        if not isinstance(value, bool):
            raise ValueError(f"回单 {ticket} 须给出是否错派。")
        if ticket in resolved and resolved[ticket] != value:
            raise ValueError(f"回单 {ticket} 在同一批中结果矛盾。")
        resolved[ticket] = value
    return resolved


def apply_returns(state: dict, entries, round_no: int | None = None) -> dict:
    """Record return slips and advance the check.

    ``entries`` may be one block or a list of ``(round, entries)`` blocks.
    Tickets belonging to the first sample always go to the first round and
    tickets belonging to the additional sample go to the additional round, so a
    retried or reordered submission can never create a second additional list.
    """

    state = dict(state)
    first_returns = dict(state.get("first_returns") or {})
    second_returns = dict(state.get("second_returns") or {})
    blocks = entries
    if isinstance(blocks, list) and blocks and isinstance(blocks[0], tuple) and len(blocks[0]) == 2:
        blocks = list(blocks)
    else:
        blocks = [(round_no, entries)]
    first_lookup = {
        ticket: station for station, tickets in state["first_sample"].items() for ticket in tickets
    }
    second_lookup = {
        ticket: station for station, tickets in (state.get("second_sample") or {}).items()
        for ticket in tickets
    }
    for block_no, block in blocks:
        returns = normalize_returns(block)
        for ticket, misrouted in returns.items():
            if ticket in first_lookup:
                target = first_returns
            elif ticket in second_lookup:
                target = second_returns
            else:
                raise ValueError(f"工单 {ticket} 不在本次抽查清单中。")
            if block_no == 1 and target is second_returns:
                raise ValueError(f"工单 {ticket} 属于追加抽查，不能按首批回单提交。")
            if block_no == 2 and target is first_returns:
                raise ValueError(f"工单 {ticket} 属于首批抽查，不能按追加回单提交。")
            if ticket in target and target[ticket] != misrouted:
                raise ReturnConflict(f"工单 {ticket} 的回单与已记录结果不一致。")
            target[ticket] = misrouted
    state["first_returns"] = first_returns
    state["second_returns"] = second_returns
    return advance(state)


open_spot_check = create_state
record_returns = apply_returns
estimate_misroutes = apply_returns


def run_check(dispatched: list[dict], first_sample_size: int, extra_quota: int | None,
              first_returns, second_returns=None, seed: int | None = None) -> dict:
    """One-call estimate from the dispatches and the return slips on file.

    The additional sample only exists after the first returns advance the check,
    so the two rounds are applied in sequence.
    """

    state = create_state(dispatched, first_sample_size, extra_quota, seed)
    state = apply_returns(state, [(1, first_returns)])
    if second_returns:
        state = apply_returns(state, [(2, second_returns)])
    return state
