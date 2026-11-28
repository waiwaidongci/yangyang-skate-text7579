from fastapi import APIRouter
from fastapi.responses import Response

from src.controllers.dependencies import Actor, Db, Writer
from src.schemas.spotcheck import ReturnsSubmit, SpotCheckCreate
from src.services import spotcheck
from src.utils.csv_files import write_rows

router = APIRouter(prefix='/spot-checks')
run_router = APIRouter(prefix='/runs')


@router.post('', status_code=201)
def open_check(payload: SpotCheckCreate, session: Db, actor: Writer):
    return spotcheck.open_check(session, payload, actor)


# ``/by-run/...`` routes must come before ``/{check_id}`` so "by-run" is not
# parsed as a check id.
@router.get('/by-run/{run_id}')
def by_run(run_id: int, session: Db, actor: Actor):
    return spotcheck.overview(spotcheck.check_for_run(session, run_id))


@router.post('/by-run/{run_id}/returns')
def returns_by_run(run_id: int, payload: ReturnsSubmit, session: Db, actor: Writer):
    return spotcheck.submit_returns_for_run(session, run_id, payload, actor)


@router.get('/{check_id}')
def detail(check_id: int, session: Db, actor: Actor):
    return spotcheck.overview(spotcheck.get_check(session, check_id))


@router.post('/{check_id}/returns')
def submit_returns(check_id: int, payload: ReturnsSubmit, session: Db, actor: Writer):
    return spotcheck.submit_returns(session, check_id, payload, actor)


@router.get('/{check_id}/export/estimate')
def export_estimate(check_id: int, session: Db, actor: Actor):
    table = spotcheck.estimate_table(spotcheck.get_check(session, check_id))
    return Response(write_rows(table['columns'], table['rows']), media_type='text/csv',
                    headers={'Content-Disposition': f'attachment; filename="spot-check-{check_id}-estimate.csv"'})


# Run-scoped aliases so callers can work from a run id alone.
@run_router.post('/{run_id}/spot-check', status_code=201)
def open_for_run(run_id: int, payload: SpotCheckCreate, session: Db, actor: Writer):
    if payload.run_id != run_id:
        payload = payload.model_copy(update={'run_id': run_id})
    return spotcheck.open_check(session, payload, actor)


@run_router.get('/{run_id}/spot-check')
def read_for_run(run_id: int, session: Db, actor: Actor):
    return spotcheck.overview(spotcheck.check_for_run(session, run_id))


@run_router.post('/{run_id}/spot-check/returns')
def returns_for_run(run_id: int, payload: ReturnsSubmit, session: Db, actor: Writer):
    return spotcheck.submit_returns_for_run(session, run_id, payload, actor)
