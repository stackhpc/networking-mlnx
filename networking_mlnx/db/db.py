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
import datetime

from neutron.db.extra_dhcp_opt import models as edo_models
from neutron.db.models import provisioning_block as pb_model
from neutron.db import models_v2
from neutron.plugins.ml2 import models as ml2_models
from neutron_lib.api.definitions import portbindings
from neutron_lib import constants as n_const
from neutron_lib.db import api as db_api
from oslo_log import log as logging
from oslo_serialization import jsonutils
from oslo_utils import uuidutils
from sqlalchemy import and_
from sqlalchemy import asc
from sqlalchemy import func
from sqlalchemy import not_
from sqlalchemy import or_

from networking_mlnx.db.models import sdn_journal_db
from networking_mlnx.db.models import sdn_maintenance_db
from networking_mlnx.plugins.ml2.drivers.sdn import constants as sdn_const
from networking_mlnx.plugins.ml2.drivers.sdn import exceptions as sdn_exc

LOG = logging.getLogger(__name__)

# The length of the sdn_journal.guid column.
GUID_LENGTH = 255

# States of operations that the SDN controller may not have finished yet.
# Operations that depend on them must wait, including while the controller
# is still running the job for an accepted request (MONITORING).
_UNFINISHED_STATES = (sdn_const.PENDING, sdn_const.PROCESSING,
                      sdn_const.MONITORING)


@db_api.CONTEXT_READER
def check_for_pending_or_processing_ops(context, object_uuid, operation=None):
    q = context.session.query(sdn_journal_db.SdnJournal).filter(
        sdn_journal_db.SdnJournal.state.in_(_UNFINISHED_STATES),
        sdn_journal_db.SdnJournal.object_uuid == object_uuid)
    if operation:
        if isinstance(operation, (list, tuple)):
            q = q.filter(sdn_journal_db.SdnJournal.operation.in_(operation))
        else:
            q = q.filter(sdn_journal_db.SdnJournal.operation == operation)
    return context.session.query(q.exists()).scalar()


@db_api.CONTEXT_READER
def check_for_pending_delete_ops_with_parent(context, object_type, parent_id):
    rows = context.session.query(sdn_journal_db.SdnJournal).filter(
        sdn_journal_db.SdnJournal.state.in_(_UNFINISHED_STATES),
        sdn_journal_db.SdnJournal.object_type == object_type,
        sdn_journal_db.SdnJournal.operation == sdn_const.DELETE
    ).all()

    for row in rows:
        if parent_id in row.data:
            return True

    return False


def _get_created_at(context, row):
    # Compare with the stored value rather than row.created_at, which the
    # database may format differently when it is sent back as a parameter.
    # SQLite stores it without fractional seconds, but compares it as text
    # with a parameter that has them.
    return context.session.query(
        sdn_journal_db.SdnJournal.created_at).filter(
        sdn_journal_db.SdnJournal.id == row.id).scalar_subquery()


# The rows of an object are ordered by seqnum. Rows recorded before seqnum
# was added have none, so they come before any row that has one, and are
# ordered among themselves by created_at, which only has a resolution of a
# second.

def _is_older(context, row, same_second_is_older):
    journal = sdn_journal_db.SdnJournal
    if row.seqnum is not None:
        return or_(journal.seqnum.is_(None), journal.seqnum < row.seqnum)
    if same_second_is_older:
        created_at = journal.created_at <= _get_created_at(context, row)
    else:
        created_at = journal.created_at < row.created_at
    return and_(journal.seqnum.is_(None), created_at)


def _is_newer(context, row):
    journal = sdn_journal_db.SdnJournal
    if row.seqnum is not None:
        return journal.seqnum > row.seqnum
    # A row created in the same second counts as newer. Callers use this to
    # ignore stale rows, so erring this way can only make them ignore a row.
    return or_(journal.seqnum.isnot(None),
               journal.created_at >= _get_created_at(context, row))


@db_api.CONTEXT_READER
def check_for_older_ops(context, row):
    q = context.session.query(sdn_journal_db.SdnJournal).filter(
        sdn_journal_db.SdnJournal.state.in_(_UNFINISHED_STATES),
        sdn_journal_db.SdnJournal.object_uuid == row.object_uuid,
        _is_older(context, row, same_second_is_older=False),
        sdn_journal_db.SdnJournal.id != row.id)
    return context.session.query(q.exists()).scalar()


@db_api.CONTEXT_READER
def check_for_newer_ops(context, row, operation):
    q = context.session.query(sdn_journal_db.SdnJournal).filter(
        sdn_journal_db.SdnJournal.object_uuid == row.object_uuid,
        sdn_journal_db.SdnJournal.operation == operation,
        _is_newer(context, row),
        sdn_journal_db.SdnJournal.id != row.id)
    return context.session.query(q.exists()).scalar()


@db_api.CONTEXT_READER
def check_for_unfinished_delete_not_newer(context, row):
    # Without seqnum, check_for_older_ops() can't order rows created in the
    # same second, which is the norm for the DELETE of a port's old binding
    # and the POST of its new one. Sending the POST first would let the
    # DELETE remove the port from the partition key after its POST has
    # completed.
    q = context.session.query(sdn_journal_db.SdnJournal).filter(
        sdn_journal_db.SdnJournal.state.in_(_UNFINISHED_STATES),
        sdn_journal_db.SdnJournal.object_uuid == row.object_uuid,
        sdn_journal_db.SdnJournal.operation == sdn_const.DELETE,
        _is_older(context, row, same_second_is_older=True),
        sdn_journal_db.SdnJournal.id != row.id)
    return context.session.query(q.exists()).scalar()


@db_api.CONTEXT_WRITER
def lock_port_binding(context, port_id):
    """Lock the port's active binding until the transaction ends

    ML2 changes this row to unbind, rebind or move the port, so this keeps
    the binding from changing under the caller.
    """
    context.session.query(ml2_models.PortBinding).filter(
        ml2_models.PortBinding.port_id == port_id,
        ml2_models.PortBinding.status == n_const.ACTIVE).with_for_update(
    ).first()


def get_port_guid_identity(port):
    """Return what identifies a port's GUID on the fabric, or None

    A bare metal node's InfiniBand port is identified by its DHCP client
    ID, which contains its GUID. A virtual function's GUID is derived from
    its port's MAC address. Different ports can have the same one: a bare
    metal node's provisioning and tenant ports, or ports with the same MAC
    address on different networks.
    """
    if port.get('binding:vnic_type') == 'baremetal':
        for opt in port.get('extra_dhcp_opts') or ():
            # Neutron stores option names as strings, so the client ID
            # option set by its number (as Ironic does) is '61'.
            if (isinstance(opt, dict) and
                    str(opt.get('opt_name')) in ('client-id', '61') and
                    opt.get('opt_value')):
                return opt['opt_value'].lower()
    mac = port.get('mac_address')
    return mac.lower() if mac else None


def _get_row_guid(row):
    """Return what identifies the GUID of a port row's port, or None

    From the row's guid column, or for a row recorded without one, before
    the column was added or by a server not yet upgraded, from its data.
    """
    if row.guid is not None:
        return row.guid
    return get_port_guid_identity(jsonutils.loads(row.data or '{}'))


def _get_port_deletes_with_same_guid(context, row, states, not_newer=False):
    identity = _get_row_guid(row)
    if not identity:
        return []
    journal = sdn_journal_db.SdnJournal
    query = context.session.query(journal).filter(
        journal.object_type == sdn_const.PORT,
        journal.operation == sdn_const.DELETE,
        journal.state.in_(states),
        journal.object_uuid != row.object_uuid,
        or_(journal.guid == identity, journal.guid.is_(None)))
    if not_newer:
        query = query.filter(journal.created_at <=
                             _get_created_at(context, row))
    return [r for r in query if _get_row_guid(r) == identity]


@db_api.CONTEXT_READER
def check_for_unfinished_delete_of_same_guid(context, row):
    """Check if another port with the row's GUID is still being deleted

    Until the controller has deleted it, the GUID can still be in the other
    port's partition key. Only deletions recorded no later than the row
    count, so that rows can't wait for each other: a deletion waits for
    older operations on its own port.
    """
    return bool(_get_port_deletes_with_same_guid(
        context, row, _UNFINISHED_STATES, not_newer=True))


@db_api.CONTEXT_READER
def check_for_failed_delete_of_same_guid(context, row):
    """Check if the controller failed to delete a port with the row's GUID

    The GUID may then still be in the other port's partition key.
    """
    return bool(_get_port_deletes_with_same_guid(
        context, row, (sdn_const.FAILED,)))


@db_api.CONTEXT_READER
def port_has_provisioning_block(context, port_id, entity):
    q = context.session.query(pb_model.ProvisioningBlock).join(
        models_v2.Port,
        models_v2.Port.standard_attr_id ==
        pb_model.ProvisioningBlock.standard_attr_id).filter(
        models_v2.Port.id == port_id,
        pb_model.ProvisioningBlock.entity == entity)
    return context.session.query(q.exists()).scalar()


@db_api.CONTEXT_READER
def get_failed_port_posts_not_in_error(context, max_age):
    """Return the failed port POSTs whose port is held but not ERROR

    Those whose port the journal couldn't set to ERROR, that failed at
    most max_age seconds ago, oldest first. Each port still has the SDN
    provisioning block, which only its latest POST holds; see
    journal._get_blocked_port_id().
    """
    journal = sdn_journal_db.SdnJournal
    now = context.session.execute(func.now()).scalar()
    return context.session.query(journal).join(
        models_v2.Port, models_v2.Port.id == journal.object_uuid).join(
        pb_model.ProvisioningBlock,
        pb_model.ProvisioningBlock.standard_attr_id ==
        models_v2.Port.standard_attr_id).filter(
        journal.state == sdn_const.FAILED,
        journal.object_type == sdn_const.PORT,
        journal.operation == sdn_const.POST,
        journal.last_retried >= now - datetime.timedelta(seconds=max_age),
        pb_model.ProvisioningBlock.entity == sdn_const.PROVISIONING_ENTITY,
        models_v2.Port.status != n_const.PORT_STATUS_ERROR).order_by(
        asc(journal.created_at), asc(journal.seqnum)).all()


@db_api.CONTEXT_READER
def get_all_db_rows(context):
    return context.session.query(sdn_journal_db.SdnJournal).all()


@db_api.CONTEXT_READER
def get_all_db_rows_by_state(context, state):
    return context.session.query(sdn_journal_db.SdnJournal).filter_by(
        state=state).all()


def _retry_due(now, retry_delays):
    """A filter for rows that have no retries or whose retry is due.

    retry_delays[i] is the delay in seconds before retry i + 1. The last
    delay also applies to later retries.
    """
    journal = sdn_journal_db.SdnJournal
    clauses = [journal.retry_count == 0]
    for retry, delay in enumerate(retry_delays, 1):
        retry_match = (journal.retry_count >= retry
                       if retry == len(retry_delays)
                       else journal.retry_count == retry)
        clauses.append(and_(
            retry_match,
            journal.last_retried <= now - datetime.timedelta(seconds=delay)))
    return or_(*clauses)


# How many of the oldest pending rows to read at a time. The journal
# workers of other hosts may claim some of them meanwhile.
_PENDING_CANDIDATES = 20


def _pending_query(session, retry_delays):
    query = session.query(sdn_journal_db.SdnJournal).filter_by(
        state=sdn_const.PENDING)
    if retry_delays:
        now = session.execute(func.now()).scalar()
        query = query.filter(_retry_due(now, retry_delays))
    return query


@db_api.CONTEXT_READER
def _get_pending_row_ids(context, exclude_ids, retry_delays):
    """Return the IDs of the oldest pending rows, without locking them"""
    query = _pending_query(context.session, retry_delays)
    if exclude_ids:
        query = query.filter(
            ~sdn_journal_db.SdnJournal.id.in_(exclude_ids))
    return [row_id for row_id, in query.with_entities(
        sdn_journal_db.SdnJournal.id).order_by(
        asc(sdn_journal_db.SdnJournal.last_retried)).limit(
        _PENDING_CANDIDATES)]


# Retry deadlock exception for Galera DB.
# If two (or more) different threads call this method at the same time, they
# might both succeed in changing the same row to pending, but at least one
# of them will get a deadlock from Galera and will have to retry the operation.
def _is_retry_due(row, now, retry_delays):
    """Whether a row has no retries or its retry is due; see _retry_due"""
    if not retry_delays or not row.retry_count:
        return True
    delay = retry_delays[min(row.retry_count, len(retry_delays)) - 1]
    return row.last_retried <= now - datetime.timedelta(seconds=delay)


@db_api.retry_if_session_inactive()
@db_api.CONTEXT_WRITER
def _claim_pending_row(context, row_id, validate, retry_delays):
    """Lock a pending row by its ID, and mark it processing if it's valid

    :returns: the row and the result of validate(context, row), or None
              and False if the row is no longer pending or its retry isn't
              due, because another journal worker has claimed it since it
              was read
    """
    # Lock by the primary key alone, and check the rest once it is locked,
    # so that the database can't choose to lock a range of another index.
    row = context.session.query(sdn_journal_db.SdnJournal).filter_by(
        id=row_id).with_for_update().one_or_none()
    if row is None or row.state != sdn_const.PENDING:
        return None, False
    if retry_delays:
        now = context.session.execute(func.now()).scalar()
        if not _is_retry_due(row, now, retry_delays):
            return None, False
    valid = validate(context, row)
    if valid:
        _update_db_row_state(context.session, row, sdn_const.PROCESSING)
    return row, valid


def get_oldest_pending_db_row_with_lock(context, exclude_ids=()):
    row, _ = get_oldest_valid_pending_db_row_with_lock(
        context, lambda context, row: True, exclude_ids)
    return row


def get_oldest_valid_pending_db_row_with_lock(context, validate,
                                              exclude_ids=(),
                                              retry_delays=()):
    """Lock the oldest pending row, and mark it processing if it's valid.

    Returns the row, or None if there is no pending row, and the result of
    validate(context, row). A row that has to wait for other operations is
    left unchanged, so that it isn't rewritten on every sync. validate()
    runs while the row is locked. Rows whose retry isn't due yet, as given
    by retry_delays (see _retry_due), are not considered.

    The oldest pending rows are read without locking them, and then locked
    one by one by their ID, which locks only that row. Locking them with
    the read would lock every row and gap that it reads, of the table or
    of the state index, until the transaction ends, and ML2 records rows,
    while it binds and deletes ports, in the gaps after the pending rows.
    """
    exclude_ids = set(exclude_ids)
    while True:
        row_ids = _get_pending_row_ids(context, exclude_ids, retry_delays)
        if not row_ids:
            return None, False
        for row_id in row_ids:
            row, valid = _claim_pending_row(context, row_id, validate,
                                            retry_delays)
            if row is not None:
                return row, valid
            # Another journal worker has claimed it.
            exclude_ids.add(row_id)


@db_api.retry_if_session_inactive()
@db_api.CONTEXT_READER
def get_all_monitoring_db_row_by_oldest(context):
    rows = context.session.query(sdn_journal_db.SdnJournal).filter_by(
        state=sdn_const.MONITORING).order_by(
        asc(sdn_journal_db.SdnJournal.last_retried)).all()
    return rows


def lock_monitoring_row(context, row):
    """Lock a MONITORING row, unless it has changed since it was read

    The journal worker of each host that runs neutron-periodic-workers
    checks the jobs of all MONITORING rows, so another one may already have
    completed, retried or failed the row, and the row may since have been
    sent again, with a new job. The caller must be in a
    writer transaction, and act only on the row that this returns.

    :returns: the locked row, or None if the row is no longer MONITORING
              the same job with the same retry count
    """
    journal = sdn_journal_db.SdnJournal
    return context.session.query(journal).filter(
        journal.id == row.id,
        journal.state == sdn_const.MONITORING,
        journal.job_id == row.job_id,
        journal.retry_count == row.retry_count).with_for_update(
    ).one_or_none()


@db_api.retry_if_session_inactive()
@db_api.CONTEXT_WRITER
def update_db_row_state(context, row, state):
    _update_db_row_state(context.session, row, state)


def _update_db_row_state(session, row, state):
    row.state = state
    session.merge(row)


@db_api.retry_if_session_inactive()
@db_api.CONTEXT_WRITER
def update_db_row_job_id(context, row, job_id):
    row.job_id = job_id
    context.session.merge(row)


@db_api.retry_if_session_inactive()
@db_api.CONTEXT_WRITER
def update_pending_db_row_retry(context, row, retry_count):
    if row.retry_count >= retry_count and retry_count != -1:
        _update_db_row_state(context.session, row, sdn_const.FAILED)
    else:
        row.retry_count += 1
        _update_db_row_state(context.session, row, sdn_const.PENDING)


@db_api.CONTEXT_READER
def get_rows(context, state=None, object_uuid=None):
    """Return the journal's rows, oldest first"""
    query = context.session.query(sdn_journal_db.SdnJournal)
    if state:
        query = query.filter_by(state=state)
    if object_uuid:
        query = query.filter_by(object_uuid=object_uuid)
    return query.order_by(asc(sdn_journal_db.SdnJournal.created_at),
                          asc(sdn_journal_db.SdnJournal.seqnum)).all()


@db_api.CONTEXT_READER
def get_row(context, row_id):
    return context.session.query(sdn_journal_db.SdnJournal).filter_by(
        id=row_id).one_or_none()


def _get_failed_row_with_lock(context, row_id):
    row = context.session.query(sdn_journal_db.SdnJournal).filter_by(
        id=row_id).with_for_update().one_or_none()
    if row is None:
        raise sdn_exc.JournalRowNotFound(row_id=row_id)
    if row.state != sdn_const.FAILED:
        raise sdn_exc.JournalRowNotFailed(row_id=row_id, state=row.state)
    return row


@db_api.CONTEXT_READER
def get_newer_row(context, row):
    """Return a newer row of the same object, or None"""
    return context.session.query(sdn_journal_db.SdnJournal).filter(
        sdn_journal_db.SdnJournal.object_uuid == row.object_uuid,
        _is_newer(context, row),
        sdn_journal_db.SdnJournal.id != row.id).order_by(
        asc(sdn_journal_db.SdnJournal.created_at)).first()


def _is_port_delete(row):
    return (row.object_type == sdn_const.PORT and
            row.operation == sdn_const.DELETE)


def _get_bound_host(context, port_id):
    """Return the host of a binding of the port, or None if it is unbound

    A port being live migrated has two bindings; either counts.
    """
    for binding in context.session.query(ml2_models.PortBinding).filter_by(
            port_id=port_id):
        if binding.host and binding.vif_type not in (
                portbindings.VIF_TYPE_UNBOUND,
                portbindings.VIF_TYPE_BINDING_FAILED):
            return binding.host
    return None


@db_api.retry_if_session_inactive()
@db_api.CONTEXT_WRITER
def retry_failed_row(context, row_id):
    """Make a failed port deletion pending again, so that it is sent again

    The row is sent at the next sync, with its retries counted from zero.
    Only port deletions are: the journal keeps them until an operator deals
    with them, and sending one again is harmless once it is done, since the
    controller then answers 404. Other failed rows are deleted after [sdn]
    completed_rows_retention.

    A deletion is refused if sending it could undo something newer: if the
    journal has a newer row of the port, if the port is bound again, since
    its newer POST may have been completed and cleaned up already, or if
    another port with the same GUID is bound on the same network, since
    the controller would remove the GUID that both use.

    :raises: JournalRowNotFound, JournalRowNotFailed, JournalRowSuperseded
             or JournalRowNotRetryable
    """
    row = _get_failed_row_with_lock(context, row_id)
    if not _is_port_delete(row):
        raise sdn_exc.JournalRowNotRetryable(
            row_id=row_id, reason='only failed port deletions are sent '
            'again; the journal deletes other failed rows after [sdn] '
            'completed_rows_retention')
    # Keep the port from being bound until this commits. ML2 records the
    # POST of a new binding in the transaction that commits it.
    lock_port_binding(context, row.object_uuid)
    newer = get_newer_row(context, row)
    if newer:
        raise sdn_exc.JournalRowSuperseded(
            row_id=row_id, newer_id=newer.id, operation=newer.operation)
    host = _get_bound_host(context, row.object_uuid)
    if host:
        raise sdn_exc.JournalRowNotRetryable(
            row_id=row_id, reason='port %s is bound again, on host %s, so '
            'sending its old deletion would remove it from its partition '
            'key' % (row.object_uuid, host))
    network_id = jsonutils.loads(row.data or '{}').get('network_id')
    for port in get_ports_with_same_guid(context, row):
        if port['host'] and port['network_id'] == network_id:
            raise sdn_exc.JournalRowNotRetryable(
                row_id=row_id, reason='port %s, with the same GUID, is '
                'bound on the same network, on host %s, so the controller '
                'could remove the GUID that it uses' % (
                    port['id'], port['host']))
    row.retry_count = 0
    row.job_id = None
    _update_db_row_state(context.session, row, sdn_const.PENDING)
    return row


@db_api.CONTEXT_READER
def get_failed_port_deletes(context, older_than):
    """Return the failed port deletions last tried before older_than ago

    :param older_than: a datetime.timedelta
    """
    now = context.session.execute(func.now()).scalar()
    return context.session.query(sdn_journal_db.SdnJournal).filter(
        sdn_journal_db.SdnJournal.state == sdn_const.FAILED,
        sdn_journal_db.SdnJournal.object_type == sdn_const.PORT,
        sdn_journal_db.SdnJournal.operation == sdn_const.DELETE,
        sdn_journal_db.SdnJournal.last_retried <= now - older_than).order_by(
        asc(sdn_journal_db.SdnJournal.last_retried)).all()


@db_api.retry_if_session_inactive()
@db_api.CONTEXT_WRITER
def touch_failed_row(context, row_id):
    """Set a failed row's last_retried to now"""
    context.session.query(sdn_journal_db.SdnJournal).filter_by(
        id=row_id, state=sdn_const.FAILED).update(
        {'last_retried': func.now()}, synchronize_session=False)


@db_api.retry_if_session_inactive()
@db_api.CONTEXT_WRITER
def delete_failed_row(context, row_id):
    """Delete a failed row

    :raises: JournalRowNotFound or JournalRowNotFailed
    """
    row = _get_failed_row_with_lock(context, row_id)
    context.session.delete(row)


@db_api.CONTEXT_READER
def get_ports_with_same_guid(context, row):
    """Return the other ports with the row's GUID

    For a failed port deletion, these are the ports that can't be added to
    a partition key until it is dealt with: the journal sets those that it
    holds DOWN for it to ERROR when they are bound.

    :returns: a list of dicts with each port's id, status, network_id, and
              host, the host of a binding, or None if it is unbound.
    """
    identity = _get_row_guid(row)
    if not identity:
        return []
    # The candidates: ports with the MAC address, which Neutron stores in
    # lower case, and with the client ID.
    by_mac = context.session.query(models_v2.Port.id).filter(
        models_v2.Port.mac_address == identity)
    opt = edo_models.ExtraDhcpOpt
    by_client_id = context.session.query(opt.port_id).filter(
        opt.opt_name.in_(('client-id', '61')),
        func.lower(opt.opt_value) == identity)
    port_ids = ({port_id for port_id, in by_mac} |
                {port_id for port_id, in by_client_id})
    port_ids.discard(row.object_uuid)
    ports = []
    for port_id in sorted(port_ids):
        port = context.session.query(models_v2.Port).filter_by(
            id=port_id).one_or_none()
        if port is None:
            continue
        binding = context.session.query(ml2_models.PortBinding).filter_by(
            port_id=port_id).first()
        opts = context.session.query(edo_models.ExtraDhcpOpt).filter_by(
            port_id=port_id).all()
        port_dict = {
            'mac_address': port.mac_address,
            'binding:vnic_type': binding.vnic_type if binding else None,
            'extra_dhcp_opts': [{'opt_name': opt.opt_name,
                                 'opt_value': opt.opt_value}
                                for opt in opts]}
        if get_port_guid_identity(port_dict) == identity:
            ports.append({'id': port.id, 'status': port.status,
                          'network_id': port.network_id,
                          'host': _get_bound_host(context, port.id)})
    return ports


# This function is currently not used.
# Deleted resources are marked as 'deleted' in the database.
@db_api.retry_if_session_inactive()
@db_api.CONTEXT_WRITER
def delete_row(context, row=None, row_id=None):
    if row_id:
        row = context.session.query(sdn_journal_db.SdnJournal).filter_by(
            id=row_id).one()
    if row:
        context.session.delete(row)


@db_api.retry_if_session_inactive()
@db_api.CONTEXT_WRITER
def create_pending_row(context, object_type, object_uuid,
                       operation, data):
    guid = None
    if object_type == sdn_const.PORT and isinstance(data, dict):
        guid = get_port_guid_identity(data)
        if guid and len(guid) > GUID_LENGTH:
            # A client ID too long for the column. Its data is read
            # instead, as for rows recorded without a GUID.
            guid = None
    data = jsonutils.dumps(data)
    # This runs in the transaction that changes the object, so changes to
    # one object get consecutive numbers. If concurrent transactions still
    # pick the same number, the unique constraint fails one of them, and it
    # is retried.
    last_seqnum = context.session.query(
        func.max(sdn_journal_db.SdnJournal.seqnum)).filter(
        sdn_journal_db.SdnJournal.object_uuid == object_uuid).scalar()
    row = sdn_journal_db.SdnJournal(object_type=object_type,
                                    object_uuid=object_uuid,
                                    operation=operation, data=data,
                                    created_at=func.now(),
                                    state=sdn_const.PENDING,
                                    seqnum=(last_seqnum or 0) + 1,
                                    guid=guid)
    context.session.add(row)


def _is_maintenance_lock_stale(context, timeout):
    table = sdn_maintenance_db.SdnMaintenance
    if context.session.get_bind().dialect.name == 'mysql':
        # MySQL gives TIMESTAMP values, and NOW(), in the session's time
        # zone, which may have daylight saving time, when local times
        # repeat or are skipped. Compare the seconds since the epoch that
        # it stores instead.
        updated = func.unix_timestamp(table.lock_updated)
        now = func.unix_timestamp()
        return context.session.query(
            updated < now - timeout).limit(1).scalar()
    now = context.session.execute(func.now()).scalar()
    row = context.session.query(table).first()
    return row.lock_updated < now - datetime.timedelta(seconds=timeout)


@db_api.retry_if_session_inactive()
@db_api.CONTEXT_WRITER
def lock_maintenance(context, timeout):
    """Take the maintenance lock, if no run holds it

    A lock that its run hasn't refreshed for timeout seconds is taken over,
    so that a run that stopped while holding it, for example because
    neutron-periodic-workers was killed during it, doesn't stop maintenance,
    such as deleting completed journal rows, for good.

    :param timeout: seconds after which to take over a lock that its run
                    hasn't refreshed

    :returns: a token naming this run as the lock's owner, to pass to
              update_maintenance_operation and unlock_maintenance, or None
              if the lock wasn't taken
    """
    row = context.session.query(
        sdn_maintenance_db.SdnMaintenance).with_for_update().first()
    if row is None:
        return None
    if row.state == sdn_const.PROCESSING:
        if not _is_maintenance_lock_stale(context, timeout):
            return None
        LOG.warning("Taking over the journal maintenance lock, which a run "
                    "took or last refreshed at %(updated)s, during "
                    "operation %(operation)s, and has held for more than "
                    "%(timeout)s seconds since, so has probably stopped",
                    {'updated': row.lock_updated,
                     'operation': row.processing_operation,
                     'timeout': timeout})
    owner = uuidutils.generate_uuid()
    row.state = sdn_const.PROCESSING
    row.lock_owner = owner
    row.processing_operation = None
    # Refresh it, even if the state is unchanged.
    row.lock_updated = func.now()
    return owner


def _get_owned_maintenance_lock(context, owner):
    row = context.session.query(
        sdn_maintenance_db.SdnMaintenance).with_for_update().first()
    if row is None or row.state != sdn_const.PROCESSING:
        LOG.warning("The journal maintenance lock isn't held, though this "
                    "maintenance run took it")
        return None
    if row.lock_owner != owner:
        LOG.warning("Another journal maintenance run has taken over the "
                    "maintenance lock of this one, since this one didn't "
                    "refresh it in time")
        return None
    return row


@db_api.retry_if_session_inactive()
@db_api.CONTEXT_WRITER
def unlock_maintenance(context, owner):
    """Release the maintenance lock, if this run still holds it

    :param owner: the token lock_maintenance returned
    :returns: True if the lock was released
    """
    row = _get_owned_maintenance_lock(context, owner)
    if row is None:
        return False
    row.state = sdn_const.PENDING
    row.lock_owner = None
    row.processing_operation = None
    return True


@db_api.retry_if_session_inactive()
@db_api.CONTEXT_WRITER
def update_maintenance_operation(context, owner, operation=None):
    """Record the operation a maintenance run is starting

    This refreshes the lock, showing that the run is still going.

    :param owner: the token lock_maintenance returned
    :param operation: the function of the operation
    :returns: True if this run still holds the lock. If not, another run
              took it over, and this one should stop.
    """
    row = _get_owned_maintenance_lock(context, owner)
    if row is None:
        return False
    row.processing_operation = operation.__name__ if operation else None
    # Refresh it, even if the operation is the same as before.
    row.lock_updated = func.now()
    return True


# How many journal rows to delete in each transaction. A row's data can
# be a few kilobytes.
DELETE_BATCH_SIZE = 1000


def delete_rows_by_state_and_time(context, state, time_delta,
                                  keep_port_deletes=False):
    """Delete the rows in a state that were last retried a while ago

    The rows are deleted in batches of DELETE_BATCH_SIZE, each in its own
    transaction, so that deleting many, for example after a backlog or
    after maintenance didn't run for a while, doesn't hold locks for long,
    or make a transaction bigger than Galera's wsrep_max_ws_size, which
    would fail it every time.

    :returns: the number of rows deleted
    """
    total = 0
    while True:
        found, deleted = _delete_rows_batch(context, state, time_delta,
                                            keep_port_deletes)
        total += deleted
        if found < DELETE_BATCH_SIZE:
            return total


def _expired_rows_filter(query, state, older_than, keep_port_deletes):
    journal = sdn_journal_db.SdnJournal
    query = query.filter(journal.state == state,
                         journal.last_retried < older_than)
    if keep_port_deletes:
        query = query.filter(not_(and_(
            journal.object_type == sdn_const.PORT,
            journal.operation == sdn_const.DELETE)))
    return query


@db_api.retry_if_session_inactive()
@db_api.CONTEXT_WRITER
def _delete_rows_batch(context, state, time_delta, keep_port_deletes):
    """Delete a batch of expired rows

    :returns: the number of rows found, which may be more than were
              deleted, and the number deleted
    """
    journal = sdn_journal_db.SdnJournal
    older_than = context.session.execute(func.now()).scalar() - time_delta
    # Read the IDs without locking, so as not to lock a range of the
    # index, then lock only the rows deleted, by their primary key. The
    # rows are filtered again as they are deleted, in case one changed
    # since it was read.
    ids = [row.id for row in _expired_rows_filter(
        context.session.query(journal.id), state, older_than,
        keep_port_deletes).limit(DELETE_BATCH_SIZE)]
    if not ids:
        return 0, 0
    deleted = _expired_rows_filter(
        context.session.query(journal).filter(journal.id.in_(ids)),
        state, older_than, keep_port_deletes).delete(
        synchronize_session=False)
    context.session.expire_all()
    return len(ids), deleted


@db_api.retry_if_session_inactive()
@db_api.CONTEXT_WRITER
def reset_processing_rows(context, max_timedelta):
    now = context.session.execute(func.now()).scalar()
    max_timedelta = datetime.timedelta(seconds=max_timedelta)
    rows = context.session.query(sdn_journal_db.SdnJournal).filter(
        sdn_journal_db.SdnJournal.last_retried < now - max_timedelta,
        sdn_journal_db.SdnJournal.state == sdn_const.PROCESSING,
    ).update({'state': sdn_const.PENDING})

    return rows
