# Copyright 2026 StackHPC Ltd.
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

from unittest import mock

from oslo_serialization import jsonutils
from oslo_utils import uuidutils
import requests

from networking_mlnx.db import db
from networking_mlnx.journal import journal
from networking_mlnx.plugins.ml2.drivers.sdn import constants as sdn_const
from networking_mlnx.tests.unit.journal import test_guid_ordering


class TestJournalBacklog(test_guid_ordering.SdnJournalTestBase):
    """The journal checks jobs while it sends many rows"""

    def _record_networks(self, count):
        for _ in range(count):
            network_id = uuidutils.generate_uuid()
            db.create_pending_row(self.context, sdn_const.NETWORK,
                                  network_id, sdn_const.POST,
                                  {'id': network_id})

    def _started_job(self):
        return mock.patch(
            'requests.request', return_value=self._response(
                requests.codes.ok, jsonutils.dumps('app/jobs/1')))

    def _states(self):
        return sorted(row.state for row in self._rows())

    def test_pending_run_stops_when_time_is_up(self):
        self._record_networks(3)
        # Time is up as soon as it starts, but it sends a row each run.
        self.worker._sync_timeout = 0
        with self._started_job():
            self.assertEqual((True, True), self.worker._sync_pending_rows(
                self.context, False))
            self.assertEqual(
                [sdn_const.MONITORING, sdn_const.PENDING, sdn_const.PENDING],
                self._states())
            self.assertEqual((True, True), self.worker._sync_pending_rows(
                self.context, False))
            self.assertEqual((True, True), self.worker._sync_pending_rows(
                self.context, False))
            self.assertEqual((False, False), self.worker._sync_pending_rows(
                self.context, False))
        self.assertEqual([sdn_const.MONITORING] * 3, self._states())

    def test_pending_run_sends_all_rows_in_time(self):
        self._record_networks(3)
        with self._started_job():
            self.assertEqual((False, True), self.worker._sync_pending_rows(
                self.context, False))
        self.assertEqual([sdn_const.MONITORING] * 3, self._states())

    def _sync_with_runs(self, runs):
        """Sync, with the given (more, sent) results of the pending runs

        :returns: the calls made, and the skipped row IDs that each pending
                  run was given, as they were when it was called
        """
        calls = []
        skipped = []
        runs = iter(runs)

        def pending(context, exit_after_run, skipped_row_ids):
            calls.append('pending')
            skipped.append(set(skipped_row_ids))
            # A row found to wait in this run.
            skipped_row_ids.add(len(skipped))
            return next(runs)

        def progress(context):
            calls.append('progress')

        with mock.patch.object(self.worker, '_sync_pending_rows',
                               side_effect=pending), \
                mock.patch.object(self.worker, '_sync_progress_rows',
                                  side_effect=progress), \
                mock.patch.object(self.worker, '_fail_ports_again',
                                  side_effect=lambda c: calls.append(
                                      'fail')):
            self.worker.sync()
        return calls, skipped

    def test_sync_checks_jobs_between_runs(self):
        calls, _skipped = self._sync_with_runs(
            [(True, True), (True, True), (False, True)])
        self.assertEqual(['pending', 'progress', 'fail'] * 3, calls)

    def test_sync_clears_waiting_rows_after_run_that_sent_one(self):
        # They may be able to go once rows were sent and jobs checked.
        _calls, skipped = self._sync_with_runs(
            [(True, True), (True, True), (False, True)])
        self.assertEqual([set(), set(), set()], skipped)

    def test_sync_keeps_waiting_rows_after_run_that_sent_none(self):
        # Runs that only found waiting rows keep them, so that the sync
        # ends.
        _calls, skipped = self._sync_with_runs(
            [(True, False), (True, False), (True, True), (False, True)])
        self.assertEqual([set(), {1}, {1, 2}, set()], skipped)

    def test_sync_asks_rpc_workers_again_each_run(self):
        seen = []

        def pending(context, exit_after_run, skipped_row_ids):
            seen.append((self.worker._rpc_timed_out,
                         set(self.worker._failed_row_ids)))
            # An RPC call timed out, for a failed row.
            self.worker._rpc_timed_out = True
            self.worker._failed_row_ids.add('row')
            return len(seen) < 2, True

        with mock.patch.object(self.worker, '_sync_pending_rows',
                               side_effect=pending), \
                mock.patch.object(self.worker, '_sync_progress_rows'), \
                mock.patch.object(self.worker, '_fail_ports_again'):
            self.worker.sync()
        self.assertEqual([(False, set()), (False, set())], seen)

    def _controller(self):
        """Start a job for each request, and answer that jobs completed"""
        def request(method, **kwargs):
            if method == sdn_const.GET:
                return self._response(requests.codes.ok,
                                      jsonutils.dumps({'Status': 'Completed'}))
            return self._response(requests.codes.ok,
                                  jsonutils.dumps('app/jobs/1'))
        return mock.patch('requests.request', side_effect=request)

    def test_row_is_sent_once_its_job_completes_between_runs(self):
        # A network's DELETE waits for its POST, whose job completes while
        # other rows are sent, so the DELETE is sent in the same sync.
        self._record_networks(1)
        post = self._rows()[0]
        db.update_db_row_job_id(self.context, post, 'app/jobs/0')
        db.update_db_row_state(self.context, post, sdn_const.MONITORING)
        db.create_pending_row(self.context, sdn_const.NETWORK,
                              post.object_uuid, sdn_const.DELETE, {})
        self._record_networks(2)
        self.worker._sync_timeout = 0
        with self._controller():
            self.worker.sync()
        delete, = [row for row in self._rows()
                   if row.operation == sdn_const.DELETE]
        self.assertNotEqual(sdn_const.PENDING, delete.state)
        self.assertEqual([sdn_const.COMPLETED] * 3,
                         [row.state for row in self._rows()
                          if row.operation == sdn_const.POST])

    def test_rows_behind_waiting_rows_are_sent(self):
        # A network's DELETE waits for its POST, which is MONITORING. Time
        # is up after each row, but a run that only skipped the DELETE
        # keeps it out of the next run, so the rows behind it are sent in
        # the same sync.
        self._record_networks(1)
        post = self._rows()[0]
        db.update_db_row_state(self.context, post, sdn_const.MONITORING)
        db.create_pending_row(self.context, sdn_const.NETWORK,
                              post.object_uuid, sdn_const.DELETE, {})
        self._record_networks(2)
        self.worker._sync_timeout = 0
        pending = self.worker._sync_pending_rows
        with self._started_job(), \
                mock.patch.object(self.worker, '_sync_pending_rows',
                                  side_effect=pending) as runs, \
                mock.patch.object(self.worker, '_sync_progress_rows'):
            self.worker.sync()
        # Runs that sent a network and runs that skipped the DELETE again,
        # then one that found nothing more.
        self.assertEqual(6, runs.call_count)
        rows = {(row.object_uuid, row.operation): row.state
                for row in self._rows()}
        self.assertEqual(sdn_const.PENDING,
                         rows[(post.object_uuid, sdn_const.DELETE)])
        self.assertEqual([sdn_const.MONITORING] * 3,
                         [state for (_, op), state in rows.items()
                          if op == sdn_const.POST])

    def test_sync_timeout_bounds_each_run(self):
        self._record_networks(2)
        self.worker._sync_timeout = 10
        # It starts at 0 seconds and sends the first row; at 11, time is up.
        with self._started_job(), \
                mock.patch.object(journal.time, 'monotonic',
                                  side_effect=[0, 11]):
            self.assertTrue(self.worker._sync_pending_rows(
                self.context, False))
        self.assertEqual([sdn_const.MONITORING, sdn_const.PENDING],
                         self._states())
