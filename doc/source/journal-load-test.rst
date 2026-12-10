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
