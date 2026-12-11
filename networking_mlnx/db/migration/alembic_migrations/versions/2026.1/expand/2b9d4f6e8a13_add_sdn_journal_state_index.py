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

"""add sdn_journal state index

Revision ID: 2b9d4f6e8a13
Create Date: 2026-12-09 00:00:00.000000

"""

from alembic import context
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '2b9d4f6e8a13'
down_revision = '7e3b5c1a9d24'

TABLE = 'sdn_journal'
INDEX = 'ix_sdn_journal_state_last_retried'


def upgrade():
    # Offline, with --sql, the table can't be inspected: add the index.
    if not context.is_offline_mode():
        inspector = sa.inspect(op.get_bind())
        if any(index['name'] == INDEX
               for index in inspector.get_indexes(TABLE)):
            # An operator, or a development version, has added it already.
            return
    op.create_index(INDEX, TABLE, ['state', 'last_retried'])
