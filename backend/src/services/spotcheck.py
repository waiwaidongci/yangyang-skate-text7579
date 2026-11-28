"""Persist and advance a closed-shift spot check with idempotent retries."""

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from src.constants.workflow import Decision, RunStatus
from src.domain.spotcheck import (
    ESTIMATED,
    NO_DISPATCH,
    REASONS,
    STATION_ORDER,
    ReturnConflict,
    apply_returns,
    create_state,
    quota_feasible,
)
from src.domain.settings import STATIONS
from src.models.review import Review
from src.models.run import Run
from src.models.spotcheck import SpotCheck
from src.services.audit import record
from src.utils.time import utc_stamp


def dispatched_tickets(run) -> list[dict]:
    """Signed-off direct dispatches from a completed run's handoff table."""

    if not run.result:
        return []
    for table in run.result.get('tables', ()):
        if table.get('key') != 'pending_routes':
            continue
        return [
            {'id': row['id'], 'station': row['predicted_label'],
             'predicted_label': row['predicted_label'], 'shift_id': row.get('shift_id')}
            for row in table.get('rows', ()) if row.get('route') == 'auto'
        ]
    return []


def signed_run(session, run_id: int) -> Run:
    run = session.get(Run, run_id)
    if run is None:
        raise LookupError('找不到运行')
    if run.status != RunStatus.COMPLETED:
        raise HTTPException(409, '运行尚未成功完成，不能开始抽查')
    review = session.get(Review, run_id)
    if review is None or review.decision != Decision.APPROVED:
        raise HTTPException(409, '仅可对已签核通过的运行开展抽查')
    return run


def _info(check: SpotCheck) -> dict:
    state = check.state
    estimate = state.get('estimate')
    return {
        'id': check.id,
        'run_id': check.run_id,
        'status': check.status,
        'reason': REASONS.get(check.status, ''),
        'created_at': check.created_at,
        'updated_at': check.updated_at,
        'first_sample_size': check.first_sample_size,
        'extra_quota': check.extra_quota,
        'seed': check.seed,
        'note': check.note,
        'first_sample': state.get('first_sample', {}),
        'allocation': state.get('allocation'),
        'second_sample': state.get('second_sample'),
        'first_returns': state.get('first_returns', {}),
        'second_returns': state.get('second_returns', {}),
        'estimate': estimate,
        'estimated_misroutes': estimate.get('total_rounded') if estimate else None,
        'estimated_misroutes_exact': estimate.get('total') if estimate else None,
        'signable': check.status == ESTIMATED,
        'estimate_available': check.status == ESTIMATED,
        'quota_feasible': quota_feasible(state),
        'stations': _station_plan(state),
        'samples': _sample_list(state),
    }


def _sample_list(state: dict) -> list[dict]:
    """Every sampled ticket with its round, station and return result."""

    labels = state.get('labels', {})
    first_returns = state.get('first_returns') or {}
    second_returns = state.get('second_returns') or {}
    rows = []
    for round_no, key, returns in ((1, 'first_sample', first_returns),
                                   (2, 'second_sample', second_returns)):
        for station, tickets in (state.get(key) or {}).items():
            for ticket in tickets:
                rows.append({
                    'round': round_no,
                    'station': station,
                    'ticket_id': ticket,
                    'predicted_label': labels.get(ticket),
                    'returned': ticket in returns,
                    'misrouted': returns.get(ticket),
                })
    return rows


def _station_plan(state: dict) -> list[dict]:
    """Per-station progress that is visible at every status."""

    pools = state.get('pools', {})
    first = state.get('first_sample', {})
    second = state.get('second_sample') or {}
    allocation = state.get('allocation') or {}
    first_returns = state.get('first_returns') or {}
    rows = []
    for station in STATION_ORDER:
        sample = first.get(station, ())
        confirmed = sum(bool(first_returns.get(ticket)) for ticket in sample)
        rows.append({
            'station': station,
            'station_name': STATIONS[station],
            'dispatched': len(pools.get(station, ())),
            'first_sample': len(sample),
            'first_returned': sum(ticket in first_returns for ticket in sample),
            'first_misroutes': confirmed,
            'first_rate': round(confirmed / len(sample), 6) if sample else None,
            'remaining_after_first': len(pools.get(station, ())) - len(sample),
            'additional_allocated': allocation.get(station),
            'additional_sample': len(second.get(station, ())),
        })
    return rows


def _state_counts(state: dict) -> dict:
    first = sum(len(sample) for sample in state.get('first_sample', {}).values())
    second = sum(len(sample) for sample in (state.get('second_sample') or {}).values())
    first_done = len(state.get('first_returns') or {})
    second_done = len(state.get('second_returns') or {})
    return {'first_total': first, 'first_returned': first_done,
            'additional_total': second, 'additional_returned': second_done}


def _store(check: SpotCheck, state: dict) -> None:
    check.state = state
    check.status = state['status']
    check.updated_at = utc_stamp()


def get_check(session, check_id: int) -> SpotCheck:
    check = session.get(SpotCheck, check_id)
    if check is None:
        raise LookupError('找不到抽查')
    return check


def check_for_run(session, run_id: int) -> SpotCheck:
    check = session.scalar(select(SpotCheck).where(SpotCheck.run_id == run_id))
    if check is None:
        raise LookupError('该运行尚未开展抽查')
    return check


def open_check(session, payload, actor) -> dict:
    """Open the check for a run, or return the one already frozen for it.

    The unique ``run_id`` plus a retry-safe insert mean concurrent or repeated
    open requests never produce a second first-batch list.
    """

    if payload.run_id is None:
        raise ValueError('须提供运行编号。')
    run = signed_run(session, payload.run_id)
    existing = session.scalar(select(SpotCheck).where(SpotCheck.run_id == run.id))
    if existing is not None:
        return overview(existing)
    dispatched = dispatched_tickets(run)
    seed = payload.seed if payload.seed is not None else run.id
    extra_quota = payload.extra_quota
    if extra_quota is None and payload.total_quota is not None:
        first_draws = sum(
            min(payload.first_sample_size,
                sum(1 for ticket in dispatched if ticket['station'] == station))
            for station in STATION_ORDER)
        extra_quota = max(0, payload.total_quota - first_draws)
    state = create_state(dispatched, payload.first_sample_size, extra_quota, seed)
    now = utc_stamp()
    check = SpotCheck(run_id=run.id, created_by=actor.id, created_at=now, updated_at=now,
                      status=NO_DISPATCH if not dispatched else state['status'],
                      first_sample_size=state['first_sample_size'],
                      extra_quota=state['extra_quota'], seed=state['seed'], state=state,
                      note=payload.note)
    session.add(check)
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        existing = session.scalar(select(SpotCheck).where(SpotCheck.run_id == run.id))
        if existing is None:
            raise
        return overview(existing)
    record(session, 'spotcheck.opened', check.id, actor.id)
    session.commit()
    return overview(check)


def submit_returns(session, check_id: int, payload, actor) -> dict:
    """Record return slips under a row lock so the extra list opens only once.

    The row lock serialises concurrent submissions.  A retried submission hits
    the recorded results and is either a no-op or a conflict; it never triggers
    a second additional sample.
    """

    check = session.scalar(select(SpotCheck).where(SpotCheck.id == check_id).with_for_update())
    if check is None:
        raise LookupError('找不到抽查')
    state = check.state
    try:
        updated = apply_returns(state, _round_blocks(payload))
    except ReturnConflict as error:
        raise HTTPException(409, str(error)) from error
    _store(check, updated)
    record(session, 'spotcheck.returns', check.id, actor.id)
    session.commit()
    return overview(check)


def _round_blocks(payload) -> list[tuple[int | None, object]]:
    """Flatten a return-slip payload into ``(round, entries)`` blocks."""

    blocks = []
    for round_no, entries in payload.rounds():
        if hasattr(entries, 'model_dump'):
            entries = entries.model_dump()
        elif isinstance(entries, list):
            entries = [entry.model_dump() if hasattr(entry, 'model_dump') else entry
                       for entry in entries]
        blocks.append((round_no, entries))
    return blocks


def submit_returns_for_run(session, run_id: int, payload, actor) -> dict:
    check = session.scalar(select(SpotCheck).where(SpotCheck.run_id == run_id))
    if check is None:
        raise LookupError('该运行尚未开展抽查')
    return submit_returns(session, check.id, payload, actor)


def overview(check: SpotCheck) -> dict:
    info = _info(check)
    info['counts'] = _state_counts(check.state)
    if info['estimate']:
        estimates = {row['station']: row for row in info['estimate']['stations']}
        for row in info['stations']:
            detail = estimates.get(row['station'], {})
            row['estimated_misroutes'] = detail.get('estimated_misroutes')
            row['additional_misroutes'] = detail.get('additional_misroutes')
            row['additional_rate'] = detail.get('additional_rate')
    return info


ESTIMATE_COLUMNS = {
    'station': '工位代码',
    'station_name': '交接工位',
    'dispatched': '已签直派数',
    'first_sample': '首批抽查数',
    'first_misroutes': '首批查实错派数',
    'first_rate': '首批错派率',
    'remaining_after_first': '首批后余下鞋数',
    'additional_allocated': '追加名额',
    'additional_sample': '追加抽查数',
    'additional_misroutes': '追加查实错派数',
    'additional_rate': '追加错派率',
    'estimated_misroutes': '折算错派数',
}


def estimate_table(check: SpotCheck) -> dict:
    """Flatten the estimate into the project's table/CSV shape."""

    info = overview(check)
    rows = [
        {key: row.get(key) for key in ESTIMATE_COLUMNS}
        for row in info['stations']
    ]
    return {
        'key': 'spot_check_estimate',
        'title': '闭馆抽查整批错派数估算',
        'columns': list(ESTIMATE_COLUMNS),
        'labels': ESTIMATE_COLUMNS,
        'rows': rows,
        'summary': {
            'status': info['status'],
            'reason': info['reason'],
            'estimated_misroutes': info['estimated_misroutes'],
            'first_round_misroutes': (info['estimate'] or {}).get('first_round_misroutes'),
            'observed_misroutes': (info['estimate'] or {}).get('observed_misroutes'),
        },
    }
