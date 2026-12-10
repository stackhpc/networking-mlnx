#!/usr/bin/env python3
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

"""Load test the mlnx_sdn_assist journal with Ironic-style port churn

Each worker repeatedly creates a baremetal port with a DHCP client ID on an
InfiniBand network, bound to a fake host, which records a journal POST,
holds it as a node being cleaned would, then deletes it, which records a
journal DELETE. It reports the API latencies, and those of a probe that
reads the network and lists one of its ports once a second, before and during
the churn, to show how other users of the API fare. With --db-url, it also
reports how long the journal took to send this run's rows to the SDN
controller, and the InnoDB lock waits and deadlocks meanwhile.

See doc/source/journal-load-test.rst. Don't run it against a production
cloud: the ports' GUIDs are made up, and the SDN controller adds them to
the network's partition key.
"""

import argparse
import collections
import multiprocessing
import random
import statistics
import threading
import time

import openstack

PORT_PREFIX = 'journal-churn'


class Churn(object):

    def __init__(self, args):
        self.args = args
        # So that this run's GUIDs, and port names, differ from those of
        # another run at the same time, and of ports that an earlier run
        # left, which the SDN controller may still hold.
        self.run = random.getrandbits(24)
        self.prefix = '%s-%06x-' % (PORT_PREFIX, self.run)
        self.lock = threading.Lock()
        self.latencies = collections.defaultdict(list)
        self.errors = []

    def client_id(self, worker, cycle):
        # An InfiniBand client ID, in the format Ironic uses, ends with the
        # port's GUID. Its first byte has the locally administered bit set,
        # which the vendor ID of a real adapter's GUID never has.
        guid = (0xfa << 56) | (self.run << 32) | (worker << 16) | cycle
        return 'ff:00:00:00:00:00:02:00:00:02:c9:00:' + ':'.join(
            '%02x' % ((guid >> shift) & 0xff) for shift in range(56, -8, -8))

    def _time(self, label, func, *args, **kwargs):
        start = time.monotonic()
        result = func(*args, **kwargs)
        with self.lock:
            self.latencies[label].append(time.monotonic() - start)
        return result

    def work(self, worker):
        conn = openstack.connect(cloud=self.args.cloud)
        # Authenticate before the first request is timed.
        conn.authorize()
        conn.network.get_endpoint()
        for cycle in range(self.args.cycles):
            try:
                port = self._time(
                    'create', conn.network.create_port,
                    network_id=self.args.network,
                    name='%s%d-%d' % (self.prefix, worker, cycle),
                    binding_vnic_type='baremetal',
                    binding_host_id='%snode-%d' % (self.prefix, worker),
                    extra_dhcp_opts=[{
                        'opt_name': 'client-id',
                        'opt_value': self.client_id(worker, cycle)}])
                time.sleep(self.args.hold)
                self._time('delete', conn.network.delete_port, port.id)
            except Exception as e:
                with self.lock:
                    self.errors.append('%s: %s' % (type(e).__name__, e))

    def churn(self):
        threads = [threading.Thread(target=self.work, args=(worker,))
                   for worker in range(self.args.workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    def delete_leftovers(self):
        """Delete the ports a failed request left

        For example, a port that the server created after the client gave
        up waiting for it. Its GUID stays in the SDN controller's partition
        key until it is deleted.
        """
        conn = openstack.connect(cloud=self.args.cloud)
        left = [port for port in conn.network.ports(
            network_id=self.args.network)
            if (port.name or '').startswith(self.prefix)]
        failed = 0
        for port in left:
            try:
                conn.network.delete_port(port.id)
            except Exception as e:
                failed += 1
                print('failed to delete port %s: %s' % (port.id, e))
        return len(left), failed


class Probe(object):
    """Time another client's reads of the API while the churn runs

    In a process of its own, so that the churn's client threads don't slow
    its client down, and one request at a time, so that while requests are
    slow there are fewer samples, not more requests queued. It lists one
    page, of one of the network's ports, so that the size of the list
    doesn't change with the churn.
    """

    LABELS = ('show network', 'list ports')

    def __init__(self, args):
        self.args = args
        context = multiprocessing.get_context('spawn')
        self._ready = context.Event()
        self._stop = context.Event()
        self._results = context.Queue()
        self._process = context.Process(
            target=self._run,
            args=(args.cloud, args.network, self._ready, self._stop,
                  self._results),
            daemon=True)
        self.latencies = collections.defaultdict(list)
        self.errors = collections.Counter()

    @staticmethod
    def _run(cloud, network, ready, stop, results):
        conn = openstack.connect(cloud=cloud)
        conn.authorize()
        conn.network.get_endpoint()
        requests = (
            ('show network', lambda: conn.network.get_network(network)),
            ('list ports', lambda: next(iter(conn.network.ports(
                network_id=network, limit=1)), None)))
        ready.set()
        samples = []
        while True:
            cycle = time.monotonic()
            for label, request in requests:
                # Each sample is when the request started, and how long it
                # took, or why it failed.
                start = time.monotonic()
                try:
                    request()
                except Exception as e:
                    samples.append((start, label, None,
                                    '%s: %s' % (type(e).__name__, e)))
                else:
                    samples.append((start, label,
                                    time.monotonic() - start, None))
            if stop.wait(max(0, 1 - (time.monotonic() - cycle))):
                break
        results.put(samples)

    def start(self):
        self._process.start()
        if not self._ready.wait(120):
            raise RuntimeError('the probe could not connect to the API')

    def stop(self, churn_start, churn_end):
        """Sort the samples into before and during the churn

        time.monotonic() is the system's monotonic clock, which the probe's
        process shares.
        """
        self._stop.set()
        samples = self._results.get(timeout=300)
        self._process.join(10)
        for start, label, latency, error in samples:
            if start < churn_start:
                phase = 'before'
            elif start < churn_end:
                phase = 'during'
            else:
                continue
            if error:
                self.errors[(phase, label, error[:200])] += 1
            else:
                self.latencies[(phase, label)].append(latency)


class JournalMonitor(object):
    """Read the journal and InnoDB's lock counters, without writing"""

    COUNTERS = ('Innodb_deadlocks', 'Innodb_row_lock_waits',
                'Innodb_row_lock_time')

    def __init__(self, url, network):
        import sqlalchemy as sa
        self.sa = sa
        self.engine = sa.create_engine(url)
        self.network = network
        self.samples = []
        self._stop = threading.Event()

    def _query(self, sql, **params):
        with self.engine.connect() as conn:
            return conn.execute(self.sa.text(sql), params).fetchall()

    def now(self):
        return self._query("SELECT NOW()")[0][0]

    def counters(self):
        rows = self._query("SHOW GLOBAL STATUS WHERE Variable_name IN "
                           "('%s')" % "', '".join(self.COUNTERS))
        values = {name: int(value) for name, value in rows}
        return {name: values.get(name, 0) for name in self.COUNTERS}

    def _sample(self):
        # Transactions waiting for a lock, and the longest wait, in
        # seconds. information_schema.innodb_trx needs the PROCESS
        # privilege.
        while not self._stop.wait(0.5):
            try:
                self.samples.append(self._query(
                    "SELECT COUNT(*), COALESCE(MAX(TIMESTAMPDIFF("
                    "MICROSECOND, trx_wait_started, NOW(6))), 0) / 1e6 "
                    "FROM information_schema.innodb_trx "
                    "WHERE trx_state = 'LOCK WAIT'")[0])
            except Exception as e:
                print('lock-wait sampling stopped: %s' % e)
                return

    def start_sampling(self):
        self._sampler = threading.Thread(target=self._sample, daemon=True)
        self._sampler.start()

    def stop_sampling(self):
        self._stop.set()
        self._sampler.join()

    def _run_rows(self):
        # created_at is the database's NOW() when the row was recorded, so
        # it compares with the NOW() the run started at. The rows of other
        # ports created on the network meanwhile are counted too.
        return ("FROM sdn_journal WHERE created_at >= :since "
                "AND object_type = 'Port' AND data LIKE :network")

    def wait_for_journal(self, since, timeout):
        deadline = time.monotonic() + timeout
        while True:
            [(left,)] = self._query(
                "SELECT COUNT(*) " + self._run_rows() +
                " AND state IN ('pending', 'processing', 'monitoring')",
                since=since, network='%%%s%%' % self.network)
            if not left or time.monotonic() >= deadline:
                return left
            time.sleep(5)

    def journal_latencies(self, since):
        rows = self._query(
            "SELECT operation, state, TIMESTAMPDIFF(SECOND, created_at, "
            "last_retried) " + self._run_rows(),
            since=since, network='%%%s%%' % self.network)
        latencies = collections.defaultdict(list)
        states = collections.Counter()
        for operation, state, seconds in rows:
            states[state] += 1
            if state == 'completed':
                latencies[operation].append(seconds)
        return latencies, states


def summary(name, values, precision=2):
    if not values:
        return '%-12s none' % name
    values = sorted(values)
    return '%-12s n=%d median=%.*fs p95=%.*fs max=%.*fs' % (
        name, len(values), precision, statistics.median(values),
        precision, values[int(0.95 * (len(values) - 1))],
        precision, values[-1])


def _count(value):
    # The worker and cycle numbers each take two bytes of the GUID.
    count = int(value)
    if not 1 <= count <= 65536:
        raise argparse.ArgumentTypeError('must be from 1 to 65536')
    return count


def _seconds(value):
    seconds = float(value)
    if seconds < 0:
        raise argparse.ArgumentTypeError('must not be negative')
    return seconds


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--network', required=True,
                        help='ID of an InfiniBand network that '
                             'mlnx_sdn_assist sends to the SDN controller')
    parser.add_argument('--cloud', default=None,
                        help='clouds.yaml cloud, with admin rights, to '
                             'bind ports to hosts. Default: OS_CLOUD or '
                             'OS_* variables')
    parser.add_argument('--workers', type=_count, default=16,
                        help='concurrent clients, up to 65536 (default: 16)')
    parser.add_argument('--cycles', type=_count, default=5,
                        help='ports each worker creates and deletes, up to '
                             '65536 (default: 5)')
    parser.add_argument('--hold', type=float, default=5,
                        help='seconds to keep each port (default: 5)')
    parser.add_argument('--probe-baseline', type=_seconds, default=30,
                        help='seconds to probe the API before the churn '
                             'starts (default: 30)')
    parser.add_argument('--db-url',
                        help='SQLAlchemy URL of the Neutron database, such '
                             'as mysql+pymysql://user:password@host/neutron, '
                             'to report the journal latency and lock waits. '
                             'Only read: SELECT on the database, and PROCESS '
                             'for the lock waits, are enough')
    parser.add_argument('--journal-timeout', type=int, default=600,
                        help='seconds to wait for the journal to send this '
                             "run's rows (default: 600)")
    return parser.parse_args()


def main():
    args = parse_args()
    churn = Churn(args)
    monitor = JournalMonitor(args.db_url, args.network) if args.db_url \
        else None
    if monitor:
        since = monitor.now()
        before = monitor.counters()
        monitor.start_sampling()

    probe = Probe(args)
    probe.start()
    time.sleep(args.probe_baseline)

    start = time.monotonic()
    churn.churn()
    end = time.monotonic()
    probe.stop(start, end)
    print('run %02x: %d workers x %d cycles, holding ports %gs, took %.0fs' %
          (churn.run, args.workers, args.cycles, args.hold, end - start))
    for name in ('create', 'delete'):
        print(summary(name, churn.latencies[name]))
    print('errors: %d' % len(churn.errors))
    for error in churn.errors[:10]:
        print('  ' + error[:300])
    print('probe, %gs before the churn and during it:' % args.probe_baseline)
    for phase in ('before', 'during'):
        for label in Probe.LABELS:
            print('  %s %s' % (phase, summary(
                label, probe.latencies[(phase, label)], precision=3)))
    for (phase, label, error), count in sorted(probe.errors.items()):
        print('  %s %s: %d failed: %s' % (phase, label, count, error))
    left, failed = churn.delete_leftovers()
    print('ports left by failed requests: %d, failed to delete: %d' %
          (left, failed))

    if not monitor:
        return
    left = monitor.wait_for_journal(since, args.journal_timeout)
    monitor.stop_sampling()
    after = monitor.counters()
    latencies, states = monitor.journal_latencies(since)
    print('journal: rows by state: %s%s' % (
        ', '.join('%s %d' % item for item in sorted(states.items())),
        ', %d still unsent after %ds' % (left, args.journal_timeout)
        if left else ''))
    print('journal latency, recorded to completed:')
    for operation, values in sorted(latencies.items()):
        # The journal records times to the second.
        print('  ' + summary(operation, values, precision=0))
    print('InnoDB during the run: %s' % ', '.join(
        '%s %d' % (name, after[name] - before[name])
        for name in JournalMonitor.COUNTERS))
    waits = [s for s in monitor.samples if s[0]]
    print('lock-wait samples: %d, %d with waiters, longest wait %.1fs' % (
        len(monitor.samples), len(waits),
        max((float(s[1]) for s in waits), default=0)))


if __name__ == '__main__':
    main()
