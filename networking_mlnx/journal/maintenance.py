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

from neutron.worker import PeriodicWorker
from neutron_lib import context
from oslo_config import cfg
from oslo_log import log as logging

from networking_mlnx.db import db

LOG = logging.getLogger(__name__)

# The least time since a maintenance run last refreshed its lock, as it
# started or as it started an operation, after which another run takes the
# lock over, assuming that the run has stopped. It is also at least three
# maintenance intervals.
LOCK_TIMEOUT = 3600


class MaintenanceWorker(PeriodicWorker):
    def __init__(self):
        self.maintenance_interval = cfg.CONF.sdn.maintenance_interval
        self.maintenance_ops = []
        # interval is in seconds
        super(MaintenanceWorker, self).__init__(
            interval=self.maintenance_interval,
            check_func=self.run, initial_delay=self.maintenance_interval)

    def _execute_op(self, operation, context):
        op_details = operation.__name__
        if operation.__doc__:
            op_details += " (%s)" % operation.__doc__

        try:
            LOG.info("Starting maintenance operation %s.", op_details)
            operation(context=context)
            LOG.info("Finished maintenance operation %s.", op_details)
        except Exception:
            LOG.exception("Failed during maintenance operation %s.",
                          op_details)

    def execute_ops(self):
        LOG.info("Starting journal maintenance run.")
        db_context = context.get_admin_context()
        owner = db.lock_maintenance(
            db_context,
            max(LOCK_TIMEOUT, 3 * self.maintenance_interval))
        if not owner:
            LOG.info("Maintenance already running, aborting.")
            return

        lost_lock = False
        try:
            for operation in self.maintenance_ops:
                # Stop if this run took so long that another took over.
                if not db.update_maintenance_operation(
                        db_context, owner, operation=operation):
                    lost_lock = True
                    break
                self._execute_op(operation, db_context)
        finally:
            if lost_lock:
                LOG.warning("Stopped journal maintenance run, which lost its "
                            "lock.")
            else:
                db.unlock_maintenance(db_context, owner)
                LOG.info("Finished journal maintenance run.")

    def register_operation(self, f):
        """Register a function to be run by the maintenance thread.

        :param f: Function to call when the thread runs. The function will
        receive a DB session to use for DB operations.
        """
        self.maintenance_ops.append(f)

    def run(self):
        """This method is called automatically every 'interval' seconds. """
        LOG.debug("Starting periodic sync task.")
        try:
            self.execute_ops()

        except Exception as e:
            LOG.exception("Exception in maintenance loop - %s", e)
