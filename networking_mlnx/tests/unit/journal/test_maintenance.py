# Copyright 2016 Mellanox Technologies, Ltd
# All Rights Reserved.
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

import threading
import unittest.mock as mock

from neutron.tests.unit import testlib_api
from neutron_lib import context
from neutron_lib.db import api as db_api

from networking_mlnx.db.models import sdn_maintenance_db
from networking_mlnx.journal import maintenance

from networking_mlnx.plugins.ml2.drivers.sdn import constants as sdn_const


class MaintenanceThreadTestCase(testlib_api.SqlTestCaseLight):
    def setUp(self):
        super(MaintenanceThreadTestCase, self).setUp()
        self.db_context = context.get_admin_context()
        self.add_sdn_maintenance_row_with_pending_state()
        self.maintenance_worker = maintenance.MaintenanceWorker()

    def add_sdn_maintenance_row_with_pending_state(self):
        with db_api.CONTEXT_WRITER.using(self.db_context):
            row = sdn_maintenance_db.SdnMaintenance(state=sdn_const.PENDING)
            self.db_context.session.add(row)

    def test__execute_op_no_exception(self):
        with mock.patch.object(maintenance, 'LOG') as mock_log:
            operation = mock.MagicMock()
            operation.__name__ = "test"
            self.maintenance_worker._execute_op(
                operation, self.db_context)
            self.assertTrue(operation.called)
            self.assertTrue(mock_log.info.called)
            self.assertFalse(mock_log.exception.called)

    def test__execute_op_with_docstring(self):
        def operation(context):
            """Do something"""

        with mock.patch.object(maintenance, 'LOG') as mock_log:
            self.maintenance_worker._execute_op(operation, self.db_context)
        mock_log.info.assert_any_call("Starting maintenance operation %s.",
                                      "operation (Do something)")
        self.assertFalse(mock_log.exception.called)

    def test_multiple_iterations(self):
        # NOTE(wszumski): This used to test using a real worker thread, but
        # we lost this functionality when moving to neutron workers.
        # The plan is to Restore it in a functional test. For now just
        # simulate with a few iterations.
        callback_event = threading.Event()
        count = [0]

        def callback_op(**kwargs):
            count[0] += 1

            # The following should be true on the second call, so we're making
            # sure that the thread runs more than once.
            if count[0] > 1:
                callback_event.set()

        self.maintenance_worker.register_operation(callback_op)
        for _ in range(0, 2):
            self.maintenance_worker.run()

        # Make sure the callback event was called and not timed out
        self.assertTrue(callback_event.wait(timeout=5))

    def test_thread_continues_after_exception(self):
        exception_event = threading.Event()
        callback_event = threading.Event()

        def exception_op(**kwargs):
            if not exception_event.is_set():
                exception_event.set()
                raise Exception()

        def callback_op(**kwargs):
            callback_event.set()

        for op in [exception_op, callback_op]:
            self.maintenance_worker.register_operation(op)

        self.maintenance_worker.run()

        # Make sure the callback event was called and not timed out
        self.assertTrue(callback_event.wait(timeout=5))

    def _lock_row(self):
        session = self.db_context.session
        session.expire_all()
        return session.query(sdn_maintenance_db.SdnMaintenance).one()

    def test_run_releases_lock(self):
        ran = []
        self.maintenance_worker.register_operation(
            lambda context: ran.append(self._lock_row().state))
        self.maintenance_worker.run()
        self.assertEqual([sdn_const.PROCESSING], ran)
        row = self._lock_row()
        self.assertEqual(sdn_const.PENDING, row.state)
        self.assertIsNone(row.lock_owner)

    @db_api.CONTEXT_WRITER
    def _take_over_lock(self, context):
        row = context.session.query(sdn_maintenance_db.SdnMaintenance).one()
        row.lock_owner = 'other'

    def test_run_stops_when_lock_taken_over(self):
        # The run was so slow that another took its lock over: it must not
        # start another operation or release the other run's lock.
        def slow_op(context):
            self._take_over_lock(self.db_context)

        later_op = mock.Mock(__name__='later_op')
        self.maintenance_worker.register_operation(slow_op)
        self.maintenance_worker.register_operation(later_op)
        self.maintenance_worker.run()

        later_op.assert_not_called()
        row = self._lock_row()
        self.assertEqual(sdn_const.PROCESSING, row.state)
        self.assertEqual('other', row.lock_owner)

    def test_lock_timeout_follows_interval(self):
        with mock.patch.object(maintenance.db, 'lock_maintenance',
                               return_value=None) as lock:
            self.maintenance_worker.execute_ops()
            self.maintenance_worker.maintenance_interval = 7200
            self.maintenance_worker.execute_ops()
        self.assertEqual([mock.call(mock.ANY, maintenance.LOCK_TIMEOUT),
                          mock.call(mock.ANY, 3 * 7200)],
                         lock.call_args_list)
