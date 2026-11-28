import unittest
from types import SimpleNamespace

try:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from src import models  # noqa: F401  register every table before create_all
    from src.config.database import Base
    from src.domain import spotcheck as domain
    from src.models.account import Account
    from src.models.dataset import Dataset
    from src.models.review import Review
    from src.models.run import Run
    from src.services import spotcheck as service

    AVAILABLE = True
except ImportError:
    AVAILABLE = False


def dispatched():
    rows = []
    for index in range(10):
        rows.append({'id': f'SR-A{index:02d}', 'shift_id': 'SR-A',
                     'predicted_label': 'blade', 'station': 'blade'})
    for index in range(6):
        rows.append({'id': f'SR-B{index:02d}', 'shift_id': 'SR-B',
                     'predicted_label': 'boot', 'station': 'boot'})
    for index in range(4):
        rows.append({'id': f'SR-C{index:02d}', 'shift_id': 'SR-C',
                     'predicted_label': 'fastener', 'station': 'fastener'})
    return rows


def pending_table(rows, manual=()):
    table_rows = []
    for position, row in enumerate(rows, start=1):
        table_rows.append({
            'position': position, 'id': row['id'], 'shift_id': row['shift_id'],
            'message': '报修原文', 'predicted_label': row['predicted_label'],
            'confidence': 0.9, 'confidence_gap': 0.5, 'score_blade': 0.0,
            'score_boot': 0.0, 'score_fastener': 0.0, 'matched_ngrams': 3,
            'route': 'manual' if row['id'] in manual else 'auto',
            'station': '柜台人工分流' if row['id'] in manual else row['predicted_label'],
            'reason': '未达到自动分站置信线' if row['id'] in manual else '达到自动分站置信线',
        })
    return {'key': 'pending_routes', 'title': '待修冰鞋交接工位清单', 'columns': [], 'labels': {},
            'rows': table_rows}


class AllocationTest(unittest.TestCase):
    def test_first_round_is_equal_and_from_pool(self):
        pools = domain.station_pools(dispatched())
        samples = domain.first_round(pools, 2, 5)
        for station, sample in samples.items():
            self.assertEqual(len(sample), 2)
            self.assertTrue(set(sample) <= set(pools[station]))

    def test_extra_quota_reserves_one_then_prioritises_higher_rate(self):
        pools = domain.station_pools(dispatched())
        first = domain.first_round(pools, 2, 5)
        returns = {}
        for ticket in first['blade']:
            returns[ticket] = True
        for ticket in first['boot']:
            returns[ticket] = False
        for ticket in first['fastener']:
            returns[ticket] = False
        allocation, outcome = domain.allocate_extra(pools, first, returns, 6)
        self.assertEqual(outcome, 'ok')
        # one reserved each, remaining three all go to the highest first-batch rate
        self.assertEqual(allocation, {'blade': 4, 'boot': 1, 'fastener': 1})

    def test_insufficient_quota_never_draws(self):
        pools = domain.station_pools(dispatched())
        first = domain.first_round(pools, 1, 5)
        returns = {ticket: False for sample in first.values() for ticket in sample}
        allocation, outcome = domain.allocate_extra(pools, first, returns, 2)
        self.assertEqual(outcome, 'insufficient')
        self.assertEqual(allocation, {'blade': 0, 'boot': 0, 'fastener': 0})

    def test_station_with_nothing_left_does_not_take_a_slot(self):
        rows = [row for row in dispatched() if row['id'] != 'SR-C00']
        pools = domain.station_pools(rows)
        pools['fastener'] = pools['fastener'][:1]
        first = domain.first_round(pools, 1, 5)
        returns = {ticket: False for sample in first.values() for ticket in sample}
        allocation, outcome = domain.allocate_extra(pools, first, returns, 2)
        self.assertEqual(outcome, 'ok')
        self.assertEqual(allocation['fastener'], 0)
        self.assertGreaterEqual(allocation['blade'] + allocation['boot'], 2)


class StateMachineTest(unittest.TestCase):
    def first_round_returns(self, state, misrouted=()):
        return [{'ticket_id': ticket, 'misrouted': ticket in misrouted}
                for sample in state['first_sample'].values() for ticket in sample]

    def test_waits_for_first_returns_before_allocating(self):
        state = domain.create_state(dispatched(), 2, 6, seed=7)
        self.assertEqual(state['status'], domain.AWAITING_FIRST_RETURNS)
        self.assertIsNone(state['allocation'])
        self.assertIsNone(state['second_sample'])
        entries = self.first_round_returns(state)
        partial = domain.apply_returns(state, entries[:2])
        self.assertEqual(partial['status'], domain.AWAITING_FIRST_RETURNS)
        self.assertIsNone(partial['allocation'])
        full = domain.apply_returns(partial, entries[2:])
        self.assertEqual(full['status'], domain.AWAITING_ADDITIONAL_RETURNS)
        self.assertIsNotNone(full['second_sample'])

    def test_estimate_uses_first_confirmed_plus_rate_times_remainder(self):
        state = domain.create_state(dispatched(), 2, 6, seed=7)
        first = state['first_sample']
        misrouted = set(first['blade'])
        state = domain.apply_returns(state, self.first_round_returns(state, misrouted))
        second = state['second_sample']
        # every additional blade ticket is wrong; nothing else is wrong
        wrong = set(second['blade'])
        state = domain.apply_returns(state, [{'ticket_id': t, 'misrouted': t in wrong}
                                             for sample in second.values() for t in sample])
        self.assertEqual(state['status'], domain.ESTIMATED)
        blade = next(row for row in state['estimate']['stations'] if row['station'] == 'blade')
        # 2 confirmed in first + 4/4 rate * 8 remaining = 10
        self.assertEqual(blade['estimated_misroutes'], 10.0)
        # boot/fastener confirmed clean, extra sample clean -> 0
        self.assertEqual(state['estimate']['total'], 10.0)
        self.assertEqual(state['estimate']['total_rounded'], 10)

    def test_retry_is_idempotent_and_never_draws_again(self):
        state = domain.create_state(dispatched(), 2, 6, seed=7)
        entries = self.first_round_returns(state)
        once = domain.apply_returns(state, entries)
        twice = domain.apply_returns(once, entries)
        self.assertEqual(once, twice)
        self.assertEqual(once['second_sample'], twice['second_sample'])

    def test_conflicting_retry_is_rejected(self):
        state = domain.create_state(dispatched(), 2, 6, seed=7)
        entries = self.first_round_returns(state)
        state = domain.apply_returns(state, entries)
        ticket = entries[0]['ticket_id']
        with self.assertRaises(domain.ReturnConflict):
            domain.apply_returns(state, [{'ticket_id': ticket,
                                          'misrouted': not entries[0]['misrouted']}])

    def test_ticket_outside_check_is_rejected(self):
        state = domain.create_state(dispatched(), 2, 6, seed=7)
        with self.assertRaises(ValueError):
            domain.apply_returns(state, [{'ticket_id': 'SR-Z99', 'misrouted': False}])

    def test_same_seed_draws_same_sample(self):
        first = domain.create_state(dispatched(), 2, 6, seed=7)
        second = domain.create_state(dispatched(), 2, 6, seed=7)
        self.assertEqual(first['first_sample'], second['first_sample'])
        other = domain.create_state(dispatched(), 2, 6, seed=8)
        self.assertNotEqual(first['first_sample'], other['first_sample'])

    def test_round_tags_route_slips_to_the_right_sample(self):
        state = domain.create_state(dispatched(), 2, 6, seed=7)
        first = [{'ticket_id': ticket, 'misrouted': False}
                 for sample in state['first_sample'].values() for ticket in sample]
        state = domain.apply_returns(state, [(1, first)])
        second = [{'ticket_id': ticket, 'misrouted': False}
                  for sample in state['second_sample'].values() for ticket in sample]
        state = domain.apply_returns(state, [(2, second)])
        self.assertEqual(state['status'], domain.ESTIMATED)

    def test_misrouted_and_correct_lists_are_accepted(self):
        state = domain.create_state(dispatched(), 2, 6, seed=7)
        tickets = [ticket for sample in state['first_sample'].values() for ticket in sample]
        entries = [(1, [{'ticket_id': ticket, 'misrouted': ticket == tickets[0]}
                        for ticket in tickets])]
        state = domain.apply_returns(state, entries)
        self.assertEqual(state['status'], domain.AWAITING_ADDITIONAL_RETURNS)
        wrong = [ticket for ticket, value in state['first_returns'].items() if value]
        self.assertEqual(wrong, [tickets[0]])

    def test_no_dispatch_is_terminal(self):
        state = domain.create_state([], 1, 4, seed=7)
        self.assertEqual(state['status'], domain.NO_DISPATCH)
        self.assertIsNone(state['estimate'])
        again = domain.apply_returns(state, [])
        self.assertEqual(again['status'], domain.NO_DISPATCH)

    def test_zero_first_sample_with_no_quota_is_insufficient(self):
        state = domain.create_state(dispatched(), 0, 0, seed=7)
        # no first draw, but three stations still have unchecked skates and no budget
        self.assertEqual(state['status'], domain.INSUFFICIENT_QUOTA)
        self.assertIsNone(state['estimate'])
        self.assertEqual(state['first_sample'], {'blade': [], 'boot': [], 'fastener': []})

    def test_fully_covered_station_needs_no_additional_slot(self):
        rows = [row for row in dispatched() if row['id'].startswith('SR-B')]
        rows += [{'id': 'SR-A00', 'station': 'blade', 'predicted_label': 'blade'}]
        state = domain.create_state(rows, 5, 0, seed=7)
        # boot pool has 6 and first sample 5 leaves 1; blade leaves 0.
        self.assertEqual(state['status'], domain.AWAITING_FIRST_RETURNS)
        slips = [{'ticket_id': t, 'misrouted': False}
                 for sample in state['first_sample'].values() for t in sample]
        state = domain.apply_returns(state, slips)
        # only boot still has an unchecked skate and the quota is 0 -> short
        self.assertEqual(state['status'], domain.INSUFFICIENT_QUOTA)

    def test_estimate_exact_and_rounded(self):
        state = domain.create_state(dispatched(), 3, 5, seed=7)
        first = state['first_sample']
        slips = [{'ticket_id': t, 'misrouted': t.startswith('SR-A')}
                 for sample in first.values() for t in sample]
        state = domain.apply_returns(state, slips)
        second = state['second_sample']
        # make the additional blade rate 1/2 so the estimate is fractional
        blade = second['blade']
        slips = []
        for sample in second.values():
            for index, ticket in enumerate(sample):
                slips.append({'ticket_id': ticket,
                              'misrouted': ticket in blade and index % 2 == 0})
        state = domain.apply_returns(state, slips)
        self.assertEqual(state['status'], domain.ESTIMATED)
        estimate = state['estimate']
        self.assertIsInstance(estimate['total'], float)
        self.assertEqual(estimate['total_rounded'], int(round(estimate['total'])))
        blade_row = next(row for row in estimate['stations'] if row['station'] == 'blade')
        expected = blade_row['first_misroutes'] + \
            (blade_row['additional_misroutes'] / blade_row['additional_sample']) * \
            blade_row['remaining_after_first']
        self.assertAlmostEqual(blade_row['estimated_misroutes'], expected, places=6)

    def test_domain_normalizes_misrouted_and_correct_lists(self):
        resolved = domain.normalize_returns({'misrouted': ['A-1'], 'correct': ['A-2']})
        self.assertEqual(resolved, {'A-1': True, 'A-2': False})

    def test_insufficient_quota_gives_no_estimate(self):
        state = domain.create_state(dispatched(), 1, 2, seed=7)
        state = domain.apply_returns(state, self.first_round_returns(state))
        self.assertEqual(state['status'], domain.INSUFFICIENT_QUOTA)
        self.assertIsNone(state['estimate'])

    def test_first_round_complete_needs_returns_for_every_station(self):
        rows = [row for row in dispatched() if not row['id'].startswith('SR-C')]
        state = domain.create_state(rows, 2, 4, seed=7)
        entries = self.first_round_returns(state)
        state = domain.apply_returns(state, entries)
        # fastener pool empty, so no slot is needed for it
        self.assertEqual(state['status'], domain.AWAITING_ADDITIONAL_RETURNS)


@unittest.skipUnless(AVAILABLE, '需要完整后端依赖（fastapi、sqlalchemy、scikit-learn）')
class ServiceTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine('sqlite:///:memory:')
        Base.metadata.create_all(engine)
        self.session = sessionmaker(bind=engine, expire_on_commit=False)()
        self.actor = SimpleNamespace(id=1, role='admin')
        self.session.add(Account(id=1, email='admin@demo.local', password_hash='x', role='admin'))
        self.session.commit()

    def tearDown(self):
        self.session.rollback()
        self.session.close()

    def add_run(self, rows, approved=True, status='completed'):
        dataset = Dataset(name=f'ds-{id(rows)}', checksum='x', rows=[], created_by=1)
        self.session.add(dataset)
        self.session.flush()
        run = Run(label='run', dataset_id=dataset.id, created_by=1,
                  created_at='2026-11-27T20:00:00+00:00', status=status,
                  settings={'alpha': 1.0, 'confidence_threshold': 0.7},
                  result={'tables': [pending_table(rows, manual={'SR-A00'})]}, error=None)
        self.session.add(run)
        self.session.flush()
        if approved:
            self.session.add(Review(run_id=run.id, reviewer_id=1, decision='approved',
                                    note='ok', created_at='2026-11-27T21:00:00+00:00'))
        self.session.commit()
        return run

    def open(self, run, first=2, extra=6):
        payload = SimpleNamespace(run_id=run.id, first_sample_size=first,
                                  extra_quota=extra, seed=7, note=None)
        return service.open_check(self.session, payload, self.actor)

    def submit(self, check_id, entries, round_no=None):
        payload = SimpleNamespace(rounds=lambda: [(round_no, entries)])
        return service.submit_returns(self.session, check_id, payload, self.actor)

    def test_open_requires_approved_run(self):
        run = self.add_run(dispatched(), approved=False)
        with self.assertRaises(Exception):
            self.open(run)

    def test_open_is_idempotent_per_run(self):
        run = self.add_run(dispatched())
        first = self.open(run)
        second = self.open(run)
        self.assertEqual(first['id'], second['id'])
        self.assertEqual(first['first_sample'], second['first_sample'])

    def test_only_auto_routes_are_sampled(self):
        run = self.add_run(dispatched())
        info = self.open(run)
        sampled = {ticket for sample in info['first_sample'].values() for ticket in sample}
        self.assertNotIn('SR-A00', sampled)

    def test_full_flow_returns_estimate(self):
        run = self.add_run(dispatched())
        info = self.open(run)
        entries = [{'ticket_id': ticket, 'misrouted': ticket.startswith('SR-A')}
                   for sample in info['first_sample'].values() for ticket in sample]
        info = self.submit(info['id'], entries)
        self.assertEqual(info['status'], domain.AWAITING_ADDITIONAL_RETURNS)
        entries = [{'ticket_id': ticket, 'misrouted': False}
                   for sample in info['second_sample'].values() for ticket in sample]
        info = self.submit(info['id'], entries, round_no=2)
        self.assertEqual(info['status'], domain.ESTIMATED)
        self.assertTrue(info['estimate_available'])
        self.assertEqual(info['estimated_misroutes'], info['estimate']['total_rounded'])
        self.assertEqual(len(info['stations']), 3)

    def test_retried_submit_does_not_redraw(self):
        run = self.add_run(dispatched())
        info = self.open(run)
        entries = [{'ticket_id': ticket, 'misrouted': False}
                   for sample in info['first_sample'].values() for ticket in sample]
        once = self.submit(info['id'], entries)
        twice = self.submit(info['id'], entries)
        self.assertEqual(once['second_sample'], twice['second_sample'])
        self.assertEqual(once['allocation'], twice['allocation'])

    def test_conflicting_retry_returns_409(self):
        from fastapi import HTTPException
        run = self.add_run(dispatched())
        info = self.open(run)
        entries = [{'ticket_id': ticket, 'misrouted': False}
                   for sample in info['first_sample'].values() for ticket in sample]
        self.submit(info['id'], entries)
        flipped = [{'ticket_id': entries[0]['ticket_id'], 'misrouted': True}]
        with self.assertRaises(HTTPException) as error:
            self.submit(info['id'], flipped)
        self.assertEqual(error.exception.status_code, 409)


if __name__ == '__main__':
    unittest.main()
