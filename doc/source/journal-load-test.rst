=========================
Journal load test
=========================

``tools/loadtest/journal_churn.py`` load tests the ``mlnx_sdn_assist``
journal the way Ironic cleaning does: many clients create and delete
baremetal ports with InfiniBand DHCP client IDs at once. Use it to check
that a change to the journal, or to the SDN controller, doesn't slow ports
down or make the journal fall behind under load.

Don't run it against a production cloud, and use a network of its own. The
ports' GUIDs are made up, and the SDN controller adds them to the network's
partition key.

What it does
------------

Each worker repeatedly:

#. creates a ``baremetal`` port on the network, bound to a fake host, with
   a ``client-id`` DHCP option, which records a journal ``POST``;
#. keeps it for ``--hold`` seconds, as a node being cleaned would;
#. deletes it, which records a journal ``DELETE``.

It then reports the port create and delete latencies of the Neutron API,
and deletes any port that a failed request left. The fake host has no
agent, so the ports never become ``ACTIVE``: the journal's own rows show
how long it took to send them to the SDN controller.

Meanwhile, a probe in a process of its own reads the network and lists a
page of one of its ports, one request at a time, once a second, from
``--probe-baseline`` seconds before the churn starts until it ends. It
reports their latencies before and during the churn, to show whether the
API stays responsive for its other users.

With ``--db-url``, it also reports, from the Neutron database:

* how long the journal took to send this run's rows, from being recorded
  to being completed, for each operation, after waiting up to
  ``--journal-timeout`` seconds for it to finish;
* the InnoDB deadlocks and row lock waits during the run;
* how often, sampled twice a second, a transaction was waiting for a lock,
  and the longest wait.

It only reads the database: a user with ``SELECT`` on it, and the
``PROCESS`` privilege for the lock waits, is enough.

Running it
----------

It needs ``openstacksdk``, and SQLAlchemy and PyMySQL for ``--db-url``,
which a Neutron server's Python environment has. The network must be an
InfiniBand VLAN network of a physical network that ``mlnx_sdn_assist``
sends to the SDN controller, here ``ibphysnet``. Creating it, and binding
ports to hosts, needs an admin user, and the database user here, ``loadtest``,
needs only ``SELECT`` on the database and ``PROCESS``::

    $ export OS_CLOUD=devstack-admin
    $ openstack network create --provider-network-type vlan \
        --provider-physical-network ibphysnet churn-net
    $ openstack subnet create --network churn-net \
        --subnet-range 10.99.0.0/16 churn-subnet
    $ python3 tools/loadtest/journal_churn.py \
        --network $(openstack network show -f value -c id churn-net) \
        --workers 48 --cycles 5 --hold 5 \
        --db-url mysql+pymysql://loadtest:secret@127.0.0.1/neutron

Increase ``--workers`` to ramp up the load, and compare the same run with
and without a change.

Things to know
--------------

* A port that a timed out request left keeps its GUID in the SDN
  controller's partition key, and the controller refuses new ports with
  that GUID while it does. So each run uses its own GUIDs, and deletes the
  ports that failed requests left. If a run is interrupted, for example
  with Ctrl-C, which also waits for the workers to finish their cycles, delete
  the ports named ``journal-churn-*`` yourself.
* The journal's latency also depends on how many rows it holds: completed
  rows are kept for ``[sdn] completed_rows_retention``. Runs soon after one
  another add to them.
* Other load on the same database, such as other test runs, shows up in
  the lock waits.

Results
-------

These runs were on a single-node DevStack with OVN, Neutron master of
October 2026, on a host with 36 CPUs, with MariaDB untuned. They show
what the changes did, and where the limits were on that host, not what to
expect of a production cloud.

The journal under load
~~~~~~~~~~~~~~~~~~~~~~

With 192 workers and 200,000 rows already in the journal, the changes
that claim journal rows by their ID, record each port's GUID, and check
the SDN controller's jobs while the journal catches up, took, compared
with the master branch before them:

* the median port create from 68s to 2.4s, and its HTTP 500 errors from
  97 to none;
* the median time the journal took to send a port's ``POST`` to the SDN
  controller from about 9 minutes to 41s, with no deadlocks.

The API's other users
~~~~~~~~~~~~~~~~~~~~~

These runs were on networking-mlnx with the journal changes above, the
maintenance lock takeover, and the eswitchd and agent changes of the same
time, with 192 workers, 5 cycles each, holding ports 5s. The probe's
requests took 20 to 34ms before the churn:

.. list-table::
   :header-rows: 1

   * - Network, API processes
     - Port create, median / p95
     - Probe, show network, median / p95
     - Probe, list ports, median / p95
   * - Not synced, 9
     - 6.2s / 9.5s
     - 139ms / 7.9s
     - 23ms / 6.6s
   * - Synced, 9
     - 5.7s / 8.3s
     - 42ms / 5.3s
     - 38ms / 8.0s
   * - Synced, 36
     - 2.5s / 6.9s
     - 319ms / 1.5s
     - 201ms / 3.3s

Neither the churn's requests nor the probe's failed.

The first network is a VLAN network on a physical network that
``mlnx_sdn_assist`` doesn't sync, so its ports record no journal rows.
Its run, the first of the two, was no faster than the synced network's,
so the journal and the SDN controller didn't cause the waits. The
mechanism drivers still ran for both networks.

With 9 processes, most of the probe's requests still took tens of
milliseconds, but those that came during a burst of creates or deletes
waited for seconds, as long as the churn's own requests: DevStack starts
one API process for every 4 CPUs, each serving one request at a time, and
the requests queued for them. The third run set ``processes = 36`` in
``/etc/neutron/neutron-api-uwsgi.ini``, which DevStack sets from
``API_WORKERS``. That is what sets how many API processes there are:
Neutron no longer reads ``[DEFAULT] api_workers``, though DevStack still
sets it. With 36 processes, the churn finished in 61s instead of 88s,
and the probe's longest waits were shorter, but its typical request took
longer: more requests ran at once, and MariaDB used about three CPUs
instead of one and a half, though the host had CPUs to spare. So size the
API's processes for the number of ports that change at
once, such as the nodes Ironic cleans together, and watch the database as
they grow.

The probe sends one request at a time, once a second, so a slow request
stands in for the samples it delays, and its figures during the churn come
from only 18 to 32 requests each: their p95 is rough, and more likely low
than high. After the API restarts, each uWSGI process loads Neutron on its
first request, which slowed the first run after a restart, to a 0.3s
probe baseline and an 18s slowest create: do a short run first.
