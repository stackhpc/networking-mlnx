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

"""How the journal worker's locks interact with ML2 recording rows

These need InnoDB's locking, so they run against MySQL or MariaDB, and are
skipped unless the openstack_citest database user that oslo.db's
opportunistic tests use is available.

ML2 records journal rows in the transaction that changes a port, and may
record two, such as a port's DELETE and POST when it moves to another host.
The journal worker used to pick the next row to send with a locking read of
the oldest pending row, which waited for ML2's first, uncommitted row, and
held the gap before it, which ML2's second row could go into: a deadlock.
"""

import threading
import time

from neutron.tests.unit import testlib_api
from neutron_lib import context
from oslo_utils import uuidutils
import sqlalchemy as sa

from networking_mlnx.db import db
from networking_mlnx.db.models import sdn_journal_db
from networking_mlnx.plugins.ml2.drivers.sdn import constants as sdn_const

load_tests = testlib_api.module_load_tests

# How long to wait for a step that should happen at once.
TIMEOUT = 20
# ER_LOCK_DEADLOCK
DEADLOCK = 1213

LAST_RETRIED = '2026-01-01 00:00:00'


class _Ml2Transaction(threading.Thread):
    """Record two rows in one transaction, as ML2 does on a host move

    It records the first row, sets first_recorded, waits for go, records
    the second, and commits.
    """

    def __init__(self, engine, first_id, second_id):
        super().__init__(daemon=True)
        self.engine = engine
        self.ids = (first_id, second_id)
        self.first_recorded = threading.Event()
        self.go = threading.Event()
        self.error = None
        self.committed = False
        self.connection_id = None

    def _record(self, conn, row_id, operation, seqnum):
        conn.execute(sa.text(
            "INSERT INTO sdn_journal (id, object_type, object_uuid, "
            "operation, state, retry_count, created_at, last_retried, "
            "seqnum) VALUES (:id, 'Port', 'port', :operation, 'pending', 0, "
            ":last_retried, :last_retried, :seqnum)"),
            {'id': row_id, 'operation': operation,
             'last_retried': LAST_RETRIED, 'seqnum': seqnum})

    def run(self):
        try:
            with self.engine.connect() as conn:
                self.connection_id = conn.execute(
                    sa.text("SELECT CONNECTION_ID()")).scalar()
                conn.execute(sa.text(
                    "SET SESSION innodb_lock_wait_timeout = %d" % TIMEOUT))
                # End the transaction that those began.
                conn.commit()
                with conn.begin():
                    self._record(conn, self.ids[0], sdn_const.DELETE, 1)
                    self.first_recorded.set()
                    self.go.wait(TIMEOUT)
                    self._record(conn, self.ids[1], sdn_const.POST, 2)
                self.committed = True
        except Exception as e:
            self.error = e
        finally:
            self.first_recorded.set()


class TestJournalLocking(testlib_api.MySQLTestCaseMixin,
                         testlib_api.SqlTestCaseLight):

    def setUp(self):
        super().setUp()
        self.context = context.get_admin_context()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        with self.engine.begin() as conn:
            conn.execute(sa.text("DELETE FROM sdn_journal"))

    def _add_rows(self, count, state, prefix):
        rows = [{'id': uuidutils.generate_uuid(), 'object_type': 'Port',
                 'object_uuid': '%s-port-%d' % (prefix, i),
                 'operation': sdn_const.POST, 'state': state,
                 'retry_count': 0, 'seqnum': 1}
                for i in range(count)]
        with self.engine.begin() as conn:
            conn.execute(sdn_journal_db.SdnJournal.__table__.insert(), rows)
        return [row['id'] for row in rows]

    def _waits_for_lock(self, connection_id):
        with self.engine.connect() as conn:
            return conn.execute(sa.text(
                "SELECT COUNT(*) FROM information_schema.innodb_trx "
                "WHERE trx_mysql_thread_id = :id AND "
                "trx_state = 'LOCK WAIT'"), {'id': connection_id}).scalar()

    def _wait_until(self, condition):
        deadline = time.monotonic() + TIMEOUT
        while not condition():
            if time.monotonic() > deadline:
                self.fail("Timed out")
            time.sleep(0.05)

    def _start_ml2(self, first_id, second_id):
        ml2 = _Ml2Transaction(self.engine, first_id, second_id)
        ml2.start()
        self.assertTrue(ml2.first_recorded.wait(TIMEOUT))
        self.assertIsNone(ml2.error)
        return ml2

    def test_locking_read_of_oldest_pending_row_deadlocks(self):
        # How the worker used to pick a row, which this reproduces the
        # deadlock with, so that the tests below show something. With no
        # pending rows, ML2's second row sorts before its first in the
        # state index.
        self._add_rows(20, sdn_const.COMPLETED, 'done')
        ml2 = self._start_ml2('88888888-0000-0000-0000-00000000000a',
                              '00000000-0000-0000-0000-00000000000b')
        worker = {}

        def pick_row():
            try:
                with self.engine.connect() as conn:
                    worker['id'] = conn.execute(
                        sa.text("SELECT CONNECTION_ID()")).scalar()
                    conn.commit()
                    with conn.begin():
                        conn.execute(sa.text(
                            "SELECT id FROM sdn_journal "
                            "WHERE state = 'pending' "
                            "ORDER BY last_retried LIMIT 1 FOR UPDATE"))
            except Exception as e:
                worker['error'] = e

        thread = threading.Thread(target=pick_row, daemon=True)
        thread.start()
        # It waits for ML2's uncommitted row.
        self._wait_until(lambda: 'id' in worker and
                         self._waits_for_lock(worker['id']))
        ml2.go.set()
        ml2.join(TIMEOUT)
        thread.join(TIMEOUT)
        errors = [e for e in (ml2.error, worker.get('error')) if e]
        self.assertEqual(1, len(errors), errors)
        self.assertIn(str(DEADLOCK), str(errors[0]))

    def test_claim_does_not_hold_up_ml2(self):
        # The worker locks the row that it sends while it validates it, and
        # ML2 records rows meanwhile.
        pending = self._add_rows(5, sdn_const.PENDING, 'todo')
        self._add_rows(20, sdn_const.COMPLETED, 'done')
        ml2 = self._start_ml2('ffffffff-0000-0000-0000-00000000000a',
                              '00000000-0000-0000-0000-00000000000b')

        def validate(context, row):
            # ML2 records its second row, and commits, while the worker
            # holds its lock.
            ml2.go.set()
            ml2.join(TIMEOUT)
            return True

        row, valid = db.get_oldest_valid_pending_db_row_with_lock(
            self.context, validate)
        self.assertFalse(ml2.is_alive(), "ML2 waited for the journal worker")
        self.assertIsNone(ml2.error)
        self.assertTrue(ml2.committed)
        self.assertTrue(valid)
        self.assertIn(row.id, pending)
        self.assertEqual(sdn_const.PROCESSING,
                         db.get_row(self.context, row.id).state)

    def test_claim_does_not_wait_for_ml2(self):
        # With no pending row, the worker finds nothing, rather than wait
        # for ML2's uncommitted one.
        self._add_rows(20, sdn_const.COMPLETED, 'done')
        ml2 = self._start_ml2('88888888-0000-0000-0000-00000000000a',
                              '00000000-0000-0000-0000-00000000000b')
        start = time.monotonic()
        row, _valid = db.get_oldest_valid_pending_db_row_with_lock(
            self.context, lambda context, row: True)
        self.assertLess(time.monotonic() - start, TIMEOUT / 2)
        self.assertIsNone(row)
        ml2.go.set()
        ml2.join(TIMEOUT)
        self.assertIsNone(ml2.error)
        self.assertTrue(ml2.committed)
        # And the rows are sent once ML2 has committed.
        row, _valid = db.get_oldest_valid_pending_db_row_with_lock(
            self.context, lambda context, row: True)
        self.assertIsNotNone(row)
