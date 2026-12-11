# Copyright 2016 Mellanox Technologies, Ltd
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

from datetime import datetime
from datetime import timedelta
import time
import unittest.mock as mock

from neutron.tests.unit import testlib_api
from neutron_lib import context
from neutron_lib.db import api as db_api
from oslo_db import exception
from sqlalchemy import func

from networking_mlnx.db import db
from networking_mlnx.db.models import sdn_journal_db
from networking_mlnx.db.models import sdn_maintenance_db
from networking_mlnx.plugins.ml2.drivers.sdn import constants as sdn_const


class DbTestCase(testlib_api.SqlTestCaseLight):

    UPDATE_ROW = [sdn_const.NETWORK, 'id', sdn_const.PUT,
                  {'test': 'data'}]

    def setUp(self):
        super(DbTestCase, self).setUp()
        self.db_context = context.get_admin_context()
        self.addCleanup(self._db_cleanup)

    def _db_cleanup(self):
        with db_api.CONTEXT_WRITER.using(self.db_context):
            self.db_context.session.query(
                sdn_journal_db.SdnJournal).delete()

    def _update_row(self, row):
        with db_api.CONTEXT_WRITER.using(self.db_context):
            self.db_context.session.merge(row)

    def _get_rows_in_order(self):
        return sorted(db.get_all_db_rows(self.db_context),
                      key=lambda row: (row.object_uuid, row.seqnum))

    def _test_validate_updates(self, rows, time_deltas, expected_validations,
                               seqnum=False):
        for row in rows:
            db.create_pending_row(self.db_context, *row)

        # update row created_at. Without seqnum, as for rows recorded before
        # it was added, the rows are ordered by created_at.
        rows = self._get_rows_in_order()
        now = datetime.now()
        for row, time_delta in zip(rows, time_deltas):
            row.created_at = now - timedelta(hours=time_delta)
            if not seqnum:
                row.seqnum = None
            self._update_row(row)

        # validate if there are older rows
        for row, expected_valid in zip(rows, expected_validations):
            valid = not db.check_for_older_ops(self.db_context, row)
            self.assertEqual(expected_valid, valid)

    def _test_retry_count(self, retry_num, max_retry,
                          expected_retry_count, expected_state):
        # add new pending row
        db.create_pending_row(self.db_context, *self.UPDATE_ROW)

        # update the row with the requested retry_num
        row = db.get_all_db_rows(self.db_context)[0]
        row.retry_count = retry_num - 1
        db.update_pending_db_row_retry(self.db_context, row, max_retry)

        # validate the state and the retry_count of the row
        row = db.get_all_db_rows(self.db_context)[0]
        self.assertEqual(expected_state, row.state)
        self.assertEqual(expected_retry_count, row.retry_count)

    def _test_update_row_state(self, from_state, to_state):
        # add new pending row
        db.create_pending_row(self.db_context, *self.UPDATE_ROW)

        row = db.get_all_db_rows(self.db_context)[0]
        for state in [from_state, to_state]:
            # update the row state
            db.update_db_row_state(self.db_context, row, state)

            # validate the new state
            row = db.get_all_db_rows(self.db_context)[0]
            self.assertEqual(state, row.state)

    def test_validate_updates_same_object_uuid(self):
        self._test_validate_updates(
            [self.UPDATE_ROW, self.UPDATE_ROW], [1, 0], [True, False])

    def test_validate_updates_same_created_time(self):
        self._test_validate_updates(
            [self.UPDATE_ROW, self.UPDATE_ROW], [0, 0], [True, True])

    def test_validate_updates_same_created_time_by_seqnum(self):
        self._test_validate_updates(
            [self.UPDATE_ROW, self.UPDATE_ROW], [0, 0], [True, False],
            seqnum=True)

    def test_validate_updates_seqnum_overrides_created_time(self):
        self._test_validate_updates(
            [self.UPDATE_ROW, self.UPDATE_ROW], [0, 1], [True, False],
            seqnum=True)

    def test_validate_updates_row_without_seqnum_is_older(self):
        for row in (self.UPDATE_ROW, self.UPDATE_ROW):
            db.create_pending_row(self.db_context, *row)
        old_row, new_row = self._get_rows_in_order()
        # The old row was recorded before seqnum was added, after the new
        # row by the clock.
        old_row.seqnum = None
        old_row.created_at = datetime.now() + timedelta(hours=1)
        self._update_row(old_row)

        self.assertTrue(db.check_for_older_ops(self.db_context, new_row))
        self.assertFalse(db.check_for_older_ops(self.db_context, old_row))
        self.assertFalse(db.check_for_newer_ops(
            self.db_context, new_row, sdn_const.PUT))
        self.assertTrue(db.check_for_newer_ops(
            self.db_context, old_row, sdn_const.PUT))

    def test_create_pending_row_numbers_rows_per_object(self):
        other_row = list(self.UPDATE_ROW)
        other_row[1] += 'a'
        for row in (self.UPDATE_ROW, self.UPDATE_ROW, other_row):
            db.create_pending_row(self.db_context, *row)

        self.assertEqual(
            [('id', 1), ('id', 2), ('ida', 1)],
            [(row.object_uuid, row.seqnum)
             for row in self._get_rows_in_order()])

    def test_create_pending_row_after_rows_without_seqnum(self):
        db.create_pending_row(self.db_context, *self.UPDATE_ROW)
        row = db.get_all_db_rows(self.db_context)[0]
        row.seqnum = None
        self._update_row(row)
        db.create_pending_row(self.db_context, *self.UPDATE_ROW)

        self.assertEqual([1, None], sorted(
            (row.seqnum for row in db.get_all_db_rows(self.db_context)),
            key=lambda seqnum: seqnum is None))

    def test_duplicate_seqnum_is_rejected(self):
        # Concurrent transactions that pick the same number for an object
        # fail, and are retried.
        db.create_pending_row(self.db_context, *self.UPDATE_ROW)

        def add_duplicate():
            with db_api.CONTEXT_WRITER.using(self.db_context):
                self.db_context.session.add(sdn_journal_db.SdnJournal(
                    object_type=sdn_const.NETWORK, object_uuid='id',
                    operation=sdn_const.PUT, data='{}', seqnum=1,
                    state=sdn_const.PENDING))

        self.assertRaises(exception.DBDuplicateEntry, add_duplicate)

    def test_newer_ops_by_seqnum(self):
        for row in (self.UPDATE_ROW, self.UPDATE_ROW):
            db.create_pending_row(self.db_context, *row)
        first, second = self._get_rows_in_order()

        self.assertTrue(db.check_for_newer_ops(
            self.db_context, first, sdn_const.PUT))
        self.assertFalse(db.check_for_newer_ops(
            self.db_context, second, sdn_const.PUT))

    def test_validate_updates_different_object_uuid(self):
        other_row = list(self.UPDATE_ROW)
        other_row[1] += 'a'
        self._test_validate_updates(
            [self.UPDATE_ROW, other_row], [1, 0], [True, True])

    def test_validate_updates_different_object_type(self):
        other_row = list(self.UPDATE_ROW)
        other_row[0] = sdn_const.PORT
        other_row[1] += 'a'
        self._test_validate_updates(
            [self.UPDATE_ROW, other_row], [1, 0], [True, True])

    def test_get_oldest_pending_row_none_when_no_rows(self):
        row = db.get_oldest_pending_db_row_with_lock(self.db_context)
        self.assertIsNone(row)

    def _test_get_oldest_pending_row_none(self, state):
        db.create_pending_row(self.db_context, *self.UPDATE_ROW)
        row = db.get_all_db_rows(self.db_context)[0]
        row.state = state
        self._update_row(row)

        row = db.get_oldest_pending_db_row_with_lock(self.db_context)
        self.assertIsNone(row)

    def test_get_oldest_pending_row_none_when_row_processing(self):
        self._test_get_oldest_pending_row_none(sdn_const.PROCESSING)

    def test_get_oldest_pending_row_none_when_row_failed(self):
        self._test_get_oldest_pending_row_none(sdn_const.FAILED)

    def test_get_oldest_pending_row_none_when_row_completed(self):
        self._test_get_oldest_pending_row_none(sdn_const.COMPLETED)

    def test_get_oldest_pending_row_none_when_row_monitoring(self):
        self._test_get_oldest_pending_row_none(sdn_const.MONITORING)

    def test_get_oldest_pending_row(self):
        db.create_pending_row(self.db_context, *self.UPDATE_ROW)
        row = db.get_oldest_pending_db_row_with_lock(self.db_context)
        self.assertIsNotNone(row)
        self.assertEqual(sdn_const.PROCESSING, row.state)

    def test_get_oldest_pending_row_order(self):
        db.create_pending_row(self.db_context, *self.UPDATE_ROW)
        older_row = db.get_all_db_rows(self.db_context)[0]
        older_row.last_retried -= timedelta(minutes=1)
        self._update_row(older_row)
        db.create_pending_row(self.db_context, *self.UPDATE_ROW)
        row = db.get_oldest_pending_db_row_with_lock(self.db_context)
        self.assertEqual(older_row.id, row.id)
        self.assertEqual(row.state, sdn_const.PROCESSING)

    def test_get_oldest_valid_pending_row_none_when_no_rows(self):
        validate = mock.Mock()
        row, valid = db.get_oldest_valid_pending_db_row_with_lock(
            self.db_context, validate)
        self.assertIsNone(row)
        self.assertFalse(valid)
        validate.assert_not_called()

    def test_get_oldest_valid_pending_row_valid(self):
        db.create_pending_row(self.db_context, *self.UPDATE_ROW)
        validate = mock.Mock(return_value=True)
        row, valid = db.get_oldest_valid_pending_db_row_with_lock(
            self.db_context, validate)
        self.assertTrue(valid)
        validate.assert_called_once_with(self.db_context, row)
        row = db.get_all_db_rows(self.db_context)[0]
        self.assertEqual(sdn_const.PROCESSING, row.state)

    def test_get_oldest_valid_pending_row_invalid_unchanged(self):
        db.create_pending_row(self.db_context, *self.UPDATE_ROW)
        old_row = db.get_all_db_rows(self.db_context)[0]
        old_row.last_retried -= timedelta(minutes=1)
        self._update_row(old_row)
        old_row = db.get_all_db_rows(self.db_context)[0]

        row, valid = db.get_oldest_valid_pending_db_row_with_lock(
            self.db_context, mock.Mock(return_value=False))
        self.assertFalse(valid)
        self.assertEqual(old_row.id, row.id)
        row = db.get_all_db_rows(self.db_context)[0]
        self.assertEqual(sdn_const.PENDING, row.state)
        self.assertEqual(old_row.last_retried, row.last_retried)

    @db_api.CONTEXT_WRITER
    def _set_retry(self, context, retry_count, seconds_ago):
        row = context.session.query(sdn_journal_db.SdnJournal).one()
        now = context.session.execute(func.now()).scalar()
        row.retry_count = retry_count
        row.last_retried = now - timedelta(seconds=seconds_ago)
        return row.id

    def _test_retry_due(self, retry_count, seconds_ago, retry_delays):
        self._db_cleanup()
        db.create_pending_row(self.db_context, *self.UPDATE_ROW)
        row_id = self._set_retry(self.db_context, retry_count, seconds_ago)
        row, _ = db.get_oldest_valid_pending_db_row_with_lock(
            self.db_context, mock.Mock(return_value=True),
            retry_delays=retry_delays)
        if row is None:
            return False
        self.assertEqual(row_id, row.id)
        return True

    def test_get_oldest_valid_pending_row_retry_due(self):
        delays = [30, 60, 120]
        self.assertTrue(self._test_retry_due(0, 0, delays))
        self.assertFalse(self._test_retry_due(1, 0, delays))
        self.assertTrue(self._test_retry_due(1, 40, delays))
        self.assertFalse(self._test_retry_due(2, 40, delays))
        self.assertTrue(self._test_retry_due(2, 70, delays))
        # The last delay applies from its own retry onwards.
        self.assertFalse(self._test_retry_due(3, 70, delays))
        self.assertTrue(self._test_retry_due(3, 130, delays))
        self.assertFalse(self._test_retry_due(5, 70, delays))
        self.assertTrue(self._test_retry_due(5, 130, delays))

    def test_is_retry_due(self):
        # The same cases as test_get_oldest_valid_pending_row_retry_due,
        # which the claimed row is checked against once it is locked.
        delays = [30, 60, 120]
        now = datetime(2026, 1, 1)
        for retry_count, seconds_ago, due in (
                (0, 0, True), (1, 0, False), (1, 40, True), (2, 40, False),
                (2, 70, True), (3, 70, False), (3, 130, True),
                (5, 70, False), (5, 130, True)):
            row = sdn_journal_db.SdnJournal(
                retry_count=retry_count,
                last_retried=now - timedelta(seconds=seconds_ago))
            self.assertEqual(due, db._is_retry_due(row, now, delays),
                             (retry_count, seconds_ago))
            self.assertTrue(db._is_retry_due(row, now, ()))

    def test_get_all_monitoring_db_row_by_oldest_order(self):
        db.create_pending_row(self.db_context, *self.UPDATE_ROW)
        db.create_pending_row(self.db_context, *self.UPDATE_ROW)
        older_row = db.get_all_db_rows(self.db_context)[1]
        older_row.last_retried -= timedelta(minutes=1)
        older_row.state = sdn_const.MONITORING
        self._update_row(older_row)
        newer_row = db.get_all_db_rows(self.db_context)[0]
        newer_row.state = sdn_const.MONITORING
        time.sleep(1)
        self._update_row(newer_row)

        rows = db.get_all_monitoring_db_row_by_oldest(self.db_context)
        self.assertEqual(older_row.last_retried, rows[0].last_retried)
        self.assertNotEqual(newer_row.last_retried, rows[1].last_retried)
        self.assertEqual(older_row.state, sdn_const.MONITORING)
        self.assertEqual(newer_row.state, sdn_const.MONITORING)

    def test_get_oldest_pending_row_when_deadlock(self):
        db.create_pending_row(self.db_context, *self.UPDATE_ROW)
        update_mock = (
            mock.MagicMock(side_effect=(exception.DBDeadlock, mock.DEFAULT)))

        # Mocking is mandatory to achieve a deadlock regardless of the DB
        # backend being used when running the tests
        with mock.patch.object(db, '_update_db_row_state', new=update_mock):
            row = db.get_oldest_pending_db_row_with_lock(self.db_context)
            self.assertIsNotNone(row)

        self.assertEqual(2, update_mock.call_count)

    def _claim_after_read(self, row_ids):
        """Have another journal worker claim rows once they have been read

        :returns: the patched _get_pending_row_ids()
        """
        get_row_ids = db._get_pending_row_ids

        def read_then_claim(*args, **kwargs):
            read = get_row_ids(*args, **kwargs)
            for row in db.get_all_db_rows(self.db_context):
                if row.id in row_ids and row.state == sdn_const.PENDING:
                    row.state = sdn_const.PROCESSING
                    self._update_row(row)
            return read

        return mock.patch.object(db, '_get_pending_row_ids',
                                 side_effect=read_then_claim)

    def _create_rows_in_order(self, count):
        """Create pending rows of different objects, oldest first"""
        for i in range(count):
            row = list(self.UPDATE_ROW)
            row[1] = 'id%d' % i
            db.create_pending_row(self.db_context, *row)
        rows = sorted(db.get_all_db_rows(self.db_context),
                      key=lambda row: row.object_uuid)
        for i, row in enumerate(rows):
            row.last_retried -= timedelta(minutes=count - i)
            self._update_row(row)
        return [row.id for row in rows]

    def test_get_oldest_valid_pending_row_skips_claimed_row(self):
        older, newer = self._create_rows_in_order(2)
        validate = mock.Mock(return_value=True)
        with self._claim_after_read({older}):
            row, valid = db.get_oldest_valid_pending_db_row_with_lock(
                self.db_context, validate)
        self.assertEqual(newer, row.id)
        self.assertTrue(valid)
        # Only the row that it claimed was validated.
        validate.assert_called_once_with(self.db_context, row)

    def test_get_oldest_valid_pending_row_all_claimed(self):
        row_ids = self._create_rows_in_order(2)
        validate = mock.Mock(return_value=True)
        with self._claim_after_read(set(row_ids)) as read:
            row, valid = db.get_oldest_valid_pending_db_row_with_lock(
                self.db_context, validate, exclude_ids=['other'])
        self.assertIsNone(row)
        self.assertFalse(valid)
        validate.assert_not_called()
        # It read again, without the rows that it failed to claim.
        self.assertEqual(2, read.call_count)
        self.assertEqual(set(row_ids) | {'other'},
                         read.call_args_list[1][0][1])

    def test_get_oldest_valid_pending_row_retry_no_longer_due(self):
        # Another worker sent the row, which failed and is pending again,
        # since it was read, so its retry isn't due.
        row_id, = self._create_rows_in_order(1)
        get_row_ids = db._get_pending_row_ids

        def read_then_retry(*args, **kwargs):
            read = get_row_ids(*args, **kwargs)
            self._set_retry(self.db_context, 1, 0)
            return read

        validate = mock.Mock(return_value=True)
        with mock.patch.object(db, '_get_pending_row_ids',
                               side_effect=read_then_retry):
            row, _ = db.get_oldest_valid_pending_db_row_with_lock(
                self.db_context, validate, retry_delays=[30])
        self.assertIsNone(row)
        validate.assert_not_called()
        self.assertEqual(sdn_const.PENDING,
                         db.get_row(self.db_context, row_id).state)

    def test_get_pending_row_ids_reads_without_locking(self):
        # A locking read of a range of rows would lock the gaps that ML2
        # records new rows in.
        db.create_pending_row(self.db_context, *self.UPDATE_ROW)
        with mock.patch('sqlalchemy.orm.Query.with_for_update') as lock:
            row_ids = db._get_pending_row_ids(self.db_context, (), ())
        self.assertEqual(1, len(row_ids))
        lock.assert_not_called()

    def _test_delete_rows_by_state_and_time(self, last_retried, row_retention,
                                            state, expected_rows):
        db.create_pending_row(self.db_context, *self.UPDATE_ROW)

        # update state and last retried
        row = db.get_all_db_rows(self.db_context)[0]
        row.state = state
        row.last_retried = row.last_retried - timedelta(seconds=last_retried)
        self._update_row(row)

        db.delete_rows_by_state_and_time(self.db_context,
                                         sdn_const.COMPLETED,
                                         timedelta(seconds=row_retention))

        # validate the number of rows in the journal
        rows = db.get_all_db_rows(self.db_context)
        self.assertEqual(expected_rows, len(rows))

    def test_delete_completed_rows_no_new_rows(self):
        self._test_delete_rows_by_state_and_time(0, 10, sdn_const.COMPLETED, 1)

    def test_delete_completed_rows_one_new_row(self):
        self._test_delete_rows_by_state_and_time(6, 5, sdn_const.COMPLETED, 0)

    def test_delete_completed_rows_wrong_state(self):
        self._test_delete_rows_by_state_and_time(10, 8, sdn_const.PENDING, 1)

    @db_api.CONTEXT_WRITER
    def _add_old_rows(self, context, count, state, object_type='Port',
                      operation=sdn_const.POST):
        now = context.session.execute(func.now()).scalar()
        for i in range(count):
            context.session.add(sdn_journal_db.SdnJournal(
                object_type=object_type,
                object_uuid='%s-%s-%s-%d' % (state, object_type, operation, i),
                operation=operation, state=state, seqnum=i + 1,
                created_at=now - timedelta(hours=1),
                last_retried=now - timedelta(hours=1)))

    def test_delete_rows_in_batches(self):
        self._add_old_rows(self.db_context, 7, sdn_const.COMPLETED)
        self._add_old_rows(self.db_context, 2, sdn_const.PENDING)
        with mock.patch.object(db, 'DELETE_BATCH_SIZE', 3), \
                mock.patch.object(db, '_delete_rows_batch',
                                  wraps=db._delete_rows_batch) as batch:
            self.assertEqual(7, db.delete_rows_by_state_and_time(
                self.db_context, sdn_const.COMPLETED, timedelta(seconds=60)))
        # 3, 3, then 1, which is fewer than a batch.
        self.assertEqual(3, batch.call_count)
        self.assertEqual(
            [sdn_const.PENDING] * 2,
            [row.state for row in db.get_all_db_rows(self.db_context)])

    def test_delete_rows_full_last_batch(self):
        self._add_old_rows(self.db_context, 6, sdn_const.COMPLETED)
        with mock.patch.object(db, 'DELETE_BATCH_SIZE', 3):
            self.assertEqual(6, db.delete_rows_by_state_and_time(
                self.db_context, sdn_const.COMPLETED, timedelta(seconds=60)))
        self.assertEqual([], db.get_all_db_rows(self.db_context))

    def test_delete_rows_keeps_port_deletes(self):
        self._add_old_rows(self.db_context, 2, sdn_const.FAILED)
        self._add_old_rows(self.db_context, 1, sdn_const.FAILED,
                           operation=sdn_const.DELETE)
        self._add_old_rows(self.db_context, 1, sdn_const.FAILED,
                           object_type=sdn_const.NETWORK,
                           operation=sdn_const.DELETE)
        self.assertEqual(3, db.delete_rows_by_state_and_time(
            self.db_context, sdn_const.FAILED, timedelta(seconds=60),
            keep_port_deletes=True))
        [row] = db.get_all_db_rows(self.db_context)
        self.assertEqual((sdn_const.PORT, sdn_const.DELETE),
                         (row.object_type, row.operation))

    def test_delete_rows_skips_row_changed_after_read(self):
        # A failed row was sent again, and failed again, between the read
        # of its ID and the delete: it is kept for its retention again.
        self._add_old_rows(self.db_context, 3, sdn_const.FAILED)
        real_filter = db._expired_rows_filter
        calls = []

        def expired_rows_filter(query, *args):
            calls.append(args)
            if len(calls) == 2:
                with db_api.CONTEXT_WRITER.using(self.db_context):
                    row = self.db_context.session.query(
                        sdn_journal_db.SdnJournal).first()
                    row.last_retried = func.now()
            return real_filter(query, *args)

        with mock.patch.object(db, 'DELETE_BATCH_SIZE', 3), \
                mock.patch.object(db, '_expired_rows_filter',
                                  side_effect=expired_rows_filter):
            self.assertEqual(2, db.delete_rows_by_state_and_time(
                self.db_context, sdn_const.FAILED, timedelta(seconds=60)))
        self.assertEqual(1, len(db.get_all_db_rows(self.db_context)))
        # The read and the delete of the full batch, which found 3, so it
        # read again, and found none.
        self.assertEqual(3, len(calls))

    def test_valid_retry_count(self):
        self._test_retry_count(1, 1, 1, sdn_const.PENDING)

    def test_invalid_retry_count(self):
        self._test_retry_count(2, 1, 1, sdn_const.FAILED)

    def test_update_row_state_to_pending(self):
        self._test_update_row_state(sdn_const.PROCESSING, sdn_const.PENDING)

    def test_update_row_state_to_processing(self):
        self._test_update_row_state(sdn_const.PENDING, sdn_const.PROCESSING)

    def test_update_row_state_to_failed(self):
        self._test_update_row_state(sdn_const.PROCESSING, sdn_const.FAILED)

    def test_update_row_state_to_monitoring(self):
        self._test_update_row_state(sdn_const.PROCESSING, sdn_const.MONITORING)

    def test_update_row_state_to_completed(self):
        self._test_update_row_state(sdn_const.PROCESSING, sdn_const.COMPLETED)

    def test_update_row_job_id(self):
        # add new pending row
        expected_job_id = 'job_id'
        db.create_pending_row(self.db_context, *self.UPDATE_ROW)
        row = db.get_all_db_rows(self.db_context)[0]
        db.update_db_row_job_id(self.db_context, row, expected_job_id)
        row = db.get_all_db_rows(self.db_context)[0]
        self.assertEqual(expected_job_id, row.job_id)

    def _add_row(self, row):
        with db_api.CONTEXT_WRITER.using(self.db_context):
            self.db_context.session.add(row)

    def _maintenance_row(self):
        self.db_context.session.expire_all()
        return self.db_context.session.query(
            sdn_maintenance_db.SdnMaintenance).one()

    def _add_maintenance_row(self, state, owner=None):
        self._add_row(sdn_maintenance_db.SdnMaintenance(
            id='test', state=state, lock_owner=owner))

    @db_api.CONTEXT_WRITER
    def _age_maintenance_lock(self, context, seconds):
        row = context.session.query(sdn_maintenance_db.SdnMaintenance).one()
        now = context.session.execute(func.now()).scalar()
        row.lock_updated = now - timedelta(seconds=seconds)
        return row.lock_updated

    def test_lock_maintenance(self):
        self._add_maintenance_row(sdn_const.PENDING)
        old = self._age_maintenance_lock(self.db_context, 600)
        owner = db.lock_maintenance(self.db_context, 3600)
        self.assertTrue(owner)
        row = self._maintenance_row()
        self.assertEqual(sdn_const.PROCESSING, row.state)
        self.assertEqual(owner, row.lock_owner)
        self.assertGreater(row.lock_updated, old)

    def test_lock_maintenance_fails_when_processing(self):
        self._add_maintenance_row(sdn_const.PROCESSING, 'other')
        self.assertIsNone(db.lock_maintenance(self.db_context, 3600))
        row = self._maintenance_row()
        self.assertEqual(sdn_const.PROCESSING, row.state)
        self.assertEqual('other', row.lock_owner)

    def test_lock_maintenance_takes_over_stale_lock(self):
        # A run that stopped while it held the lock.
        self._add_maintenance_row(sdn_const.PROCESSING, 'stopped')
        stale = self._age_maintenance_lock(self.db_context, 3601)
        with mock.patch.object(db, 'LOG') as log:
            owner = db.lock_maintenance(self.db_context, 3600)
        self.assertTrue(owner)
        self.assertNotEqual('stopped', owner)
        log.warning.assert_called_once()
        row = self._maintenance_row()
        self.assertEqual(sdn_const.PROCESSING, row.state)
        self.assertEqual(owner, row.lock_owner)
        # Refreshed, so that no other run takes it over.
        self.assertGreater(row.lock_updated, stale)
        self.assertIsNone(db.lock_maintenance(self.db_context, 3600))

    def test_lock_maintenance_leaves_lock_of_running_run(self):
        self._add_maintenance_row(sdn_const.PROCESSING, 'running')
        self._age_maintenance_lock(self.db_context, 3540)
        self.assertIsNone(db.lock_maintenance(self.db_context, 3600))

    def test_lock_maintenance_without_row(self):
        self.assertIsNone(db.lock_maintenance(self.db_context, 3600))

    def test_update_maintenance_operation_refreshes_lock(self):
        self._add_maintenance_row(sdn_const.PROCESSING, 'me')
        old = self._age_maintenance_lock(self.db_context, 600)

        def op(context):
            pass

        self.assertTrue(db.update_maintenance_operation(
            self.db_context, 'me', operation=op))
        row = self._maintenance_row()
        self.assertGreater(row.lock_updated, old)
        self.assertEqual('op', row.processing_operation)

    def test_update_maintenance_operation_of_other_owner(self):
        # Another run took the lock over from this one.
        self._add_maintenance_row(sdn_const.PROCESSING, 'other')
        old = self._age_maintenance_lock(self.db_context, 600)
        self.assertFalse(db.update_maintenance_operation(
            self.db_context, 'me', operation=None))
        self.assertEqual(old, self._maintenance_row().lock_updated)

    def test_unlock_maintenance(self):
        self._add_maintenance_row(sdn_const.PROCESSING, 'me')
        self.assertTrue(db.unlock_maintenance(self.db_context, 'me'))
        row = self._maintenance_row()
        self.assertEqual(sdn_const.PENDING, row.state)
        self.assertIsNone(row.lock_owner)

    def test_unlock_maintenance_of_other_owner(self):
        # A slow run must not release the lock of the run that took it
        # over, or a third run could start alongside that one.
        self._add_maintenance_row(sdn_const.PROCESSING, 'other')
        self.assertFalse(db.unlock_maintenance(self.db_context, 'me'))
        row = self._maintenance_row()
        self.assertEqual(sdn_const.PROCESSING, row.state)
        self.assertEqual('other', row.lock_owner)

    def test_unlock_maintenance_fails_when_pending(self):
        self._add_maintenance_row(sdn_const.PENDING)
        self.assertFalse(db.unlock_maintenance(self.db_context, 'me'))
        self.assertEqual(sdn_const.PENDING, self._maintenance_row().state)
