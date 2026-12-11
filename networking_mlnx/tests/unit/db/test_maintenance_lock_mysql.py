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

"""The journal maintenance lock's timeout, on MySQL or MariaDB

There the lock's lock_updated column is a TIMESTAMP, which the database
converts to and from the session's time zone, and sets itself. These are
skipped unless the openstack_citest database user that oslo.db's
opportunistic tests use is available.
"""

from neutron.tests.unit import testlib_api
from neutron_lib import context
import sqlalchemy as sa

from networking_mlnx.db import db
from networking_mlnx.db.models import sdn_maintenance_db
from networking_mlnx.plugins.ml2.drivers.sdn import constants as sdn_const

load_tests = testlib_api.module_load_tests

TIMEOUT = 3600


class TestMaintenanceLockTimeout(testlib_api.MySQLTestCaseMixin,
                                 testlib_api.SqlTestCaseLight):

    def setUp(self):
        super().setUp()
        self.context = context.get_admin_context()
        with self.engine.begin() as conn:
            conn.execute(sdn_maintenance_db.SdnMaintenance.__table__.insert(),
                         [{'id': 'lock', 'state': sdn_const.PENDING}])

    def _age_lock(self, seconds):
        # As a run that took it that long ago would have left it, set by
        # the database's own clock.
        with self.engine.begin() as conn:
            conn.execute(sa.text(
                "UPDATE sdn_maintenance SET lock_updated = "
                "NOW() - INTERVAL :seconds SECOND"), {'seconds': seconds})

    def _row(self):
        with self.engine.connect() as conn:
            return conn.execute(sa.text(
                "SELECT state, lock_owner, "
                "TIMESTAMPDIFF(SECOND, lock_updated, NOW()) AS age "
                "FROM sdn_maintenance")).one()

    def test_lock_sets_its_time(self):
        self._age_lock(600)
        owner = db.lock_maintenance(self.context, TIMEOUT)
        row = self._row()
        self.assertEqual((sdn_const.PROCESSING, owner), row[:2])
        self.assertLess(row.age, 60)

    def test_running_run_keeps_lock(self):
        owner = db.lock_maintenance(self.context, TIMEOUT)
        self._age_lock(TIMEOUT - 60)
        self.assertIsNone(db.lock_maintenance(self.context, TIMEOUT))
        self.assertEqual(owner, self._row().lock_owner)

    def test_stale_lock_taken_over(self):
        stopped = db.lock_maintenance(self.context, TIMEOUT)
        self._age_lock(TIMEOUT + 60)
        owner = db.lock_maintenance(self.context, TIMEOUT)
        self.assertTrue(owner)
        row = self._row()
        self.assertEqual(owner, row.lock_owner)
        self.assertLess(row.age, 60)
        # The stopped run, if it was only slow, gives up.
        self.assertFalse(db.update_maintenance_operation(self.context,
                                                         stopped))
        self.assertFalse(db.unlock_maintenance(self.context, stopped))
        self.assertTrue(db.unlock_maintenance(self.context, owner))
        self.assertEqual(sdn_const.PENDING, self._row().state)

    def test_operation_refreshes_lock(self):
        owner = db.lock_maintenance(self.context, TIMEOUT)
        self._age_lock(TIMEOUT - 60)
        self.assertTrue(db.update_maintenance_operation(self.context, owner))
        self.assertLess(self._row().age, 60)
        # So it isn't taken over once the original time is an hour ago.
        self.assertIsNone(db.lock_maintenance(self.context, 120))

    def _use_time_zone(self, zone):
        def set_zone(dbapi_conn, record):
            with dbapi_conn.cursor() as cursor:
                cursor.execute("SET time_zone = '%s'" % zone)

        sa.event.listen(self.engine, 'connect', set_zone)
        self.addCleanup(sa.event.remove, self.engine, 'connect', set_zone)
        # Connect again, in that zone.
        self.engine.dispose()

    def test_lock_age_in_other_time_zones(self):
        # The lock's age is compared by the time the database stores, in
        # UTC, not as the session's time zone shows it, which with
        # daylight saving time can repeat or skip an hour. Fixed offsets
        # can't show that, but check the comparison in other zones.
        owner = db.lock_maintenance(self.context, TIMEOUT)
        self._age_lock(TIMEOUT - 60)
        for zone in ('+05:00', '-11:00'):
            self._use_time_zone(zone)
            with self.engine.connect() as conn:
                self.assertEqual(zone, conn.execute(
                    sa.text("SELECT @@session.time_zone")).scalar())
            self.assertIsNone(db.lock_maintenance(self.context, TIMEOUT))
        self.assertEqual(owner, self._row().lock_owner)
        self._age_lock(TIMEOUT + 60)
        self.assertTrue(db.lock_maintenance(self.context, TIMEOUT))
