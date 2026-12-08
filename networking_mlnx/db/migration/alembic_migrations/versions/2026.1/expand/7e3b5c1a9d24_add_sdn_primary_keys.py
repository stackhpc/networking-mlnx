# Copyright 2026 OpenStack Foundation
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

"""add sdn_journal and sdn_maintenance primary keys

Revision ID: 7e3b5c1a9d24
Create Date: 2026-12-08 00:00:00.000000

"""

import logging

from alembic import context
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '7e3b5c1a9d24'
down_revision = 'bfc6801852b5'

LOG = logging.getLogger(__name__)

# The migrations that created these tables left out their primary keys,
# although the models have them.
TABLES = ('sdn_journal', 'sdn_maintenance')


def upgrade():
    # Offline, with --sql, the tables can't be inspected: add the keys.
    inspector = None if context.is_offline_mode() else sa.inspect(
        op.get_bind())
    for table in TABLES:
        if inspector:
            key = inspector.get_pk_constraint(table).get(
                'constrained_columns') or []
            if key == ['id']:
                # An operator has added it already.
                continue
            if key:
                LOG.warning("Not adding the primary key of table %s on id: "
                            "it has one on %s already. Replace it with one "
                            "on id.", table, ', '.join(key))
                continue
        op.create_primary_key(op.f('pk_%s' % table), table, ['id'])
