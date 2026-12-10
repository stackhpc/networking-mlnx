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

from neutron_lib.db import model_base
import sqlalchemy as sa

from networking_mlnx.plugins.ml2.drivers.sdn import constants as sdn_const


class SdnJournal(model_base.BASEV2, model_base.HasId):
    __tablename__ = 'sdn_journal'
    __table_args__ = (
        sa.UniqueConstraint(
            'object_uuid', 'seqnum',
            name='uniq_sdn_journal0object_uuid0seqnum'),
        # So that finding the oldest pending row, and the unfinished rows
        # that a row has to wait for, reads only the rows in that state,
        # rather than the whole table, which keeps the completed rows for
        # [sdn] completed_rows_retention and the failed ones until an
        # operator deals with them. The journal worker reads it without
        # locking: a locking read of a range of it would also lock the gaps
        # that ML2 inserts new rows into, until the transaction ended. See
        # db.get_oldest_valid_pending_db_row_with_lock(). The maintenance
        # task's cleanup reads it without locking too, see
        # db.delete_rows_by_state_and_time().
        sa.Index('ix_sdn_journal_state_last_retried', 'state',
                 'last_retried'),
        sa.Index('ix_sdn_journal_guid', 'guid'),
        model_base.BASEV2.__table_args__
    )

    object_type = sa.Column(sa.String(36), nullable=False)
    object_uuid = sa.Column(sa.String(36), nullable=False)
    operation = sa.Column(sa.String(36), nullable=False)
    data = sa.Column(sa.Text, nullable=True)
    job_id = sa.Column(sa.String(36), nullable=True)
    state = sa.Column(sa.Enum(sdn_const.PENDING, sdn_const.FAILED,
                              sdn_const.PROCESSING, sdn_const.MONITORING,
                              sdn_const.COMPLETED),
                      nullable=False, default=sdn_const.PENDING)
    retry_count = sa.Column(sa.Integer, default=0)
    created_at = sa.Column(sa.DateTime, server_default=sa.func.now())
    last_retried = sa.Column(sa.TIMESTAMP, server_default=sa.func.now(),
                             onupdate=sa.func.now())
    # Orders the rows of one object. created_at only has a resolution of a
    # second. NULL for rows recorded before the column was added.
    seqnum = sa.Column(sa.BigInteger, nullable=True)
    # What identifies a port's GUID on the fabric, from
    # db.get_port_guid_identity(), so that the rows of ports with the same
    # GUID can be found without reading every port row's data. NULL for
    # other rows, and for port rows recorded before the column was added.
    guid = sa.Column(sa.String(255), nullable=True)
