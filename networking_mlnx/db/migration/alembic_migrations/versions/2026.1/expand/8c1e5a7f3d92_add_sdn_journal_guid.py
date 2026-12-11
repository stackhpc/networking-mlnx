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

"""add sdn_journal guid

Revision ID: 8c1e5a7f3d92
Create Date: 2026-12-09 00:00:00.000000

"""

from alembic import context
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '8c1e5a7f3d92'
down_revision = '2b9d4f6e8a13'


TABLE = 'sdn_journal'
COLUMN = 'guid'
INDEX = 'ix_sdn_journal_guid'


def upgrade():
    columns = indexes = ()
    # Offline, with --sql, the table can't be inspected: add both.
    if not context.is_offline_mode():
        # Skip what an operator, or a development version, has added
        # already.
        inspector = sa.inspect(op.get_bind())
        columns = {column['name'] for column in inspector.get_columns(TABLE)}
        indexes = {index['name'] for index in inspector.get_indexes(TABLE)}
    # Rows recorded before this have none. The journal reads their data
    # instead.
    if COLUMN not in columns:
        op.add_column(TABLE, sa.Column(COLUMN, sa.String(255),
                                       nullable=True))
    if INDEX not in indexes:
        op.create_index(INDEX, TABLE, [COLUMN])
