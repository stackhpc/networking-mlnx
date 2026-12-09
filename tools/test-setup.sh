#!/bin/bash -xe

# The OpenStack CI unit test jobs run this before the tests, so that the
# tests that need MySQL, such as
# networking_mlnx.tests.unit.db.test_journal_locking, run rather than being
# skipped. It creates the openstack_citest user that oslo.db's opportunistic
# tests use, with the privileges to create and drop the databases that they
# test in. bindep.txt installs the database. Run it only on a CI node or a
# disposable development machine: it sets a well-known root password.

DB_ROOT_PW=${MYSQL_ROOT_PW:-insecure_worker}
DB_USER=openstack_citest
DB_PW=openstack_citest

# Installing the database starts it on Debian and Ubuntu, but not on
# CentOS, RHEL or Rocky.
if [ -f /usr/bin/dnf ]; then
    sudo systemctl restart mariadb.service
fi

sudo -H mysqladmin -u root password "$DB_ROOT_PW"

# Under sudo, root may authenticate by its socket, in which case the
# password is ignored.
sudo -H mysql -u root -p"$DB_ROOT_PW" -h localhost -e "
    DELETE FROM mysql.user WHERE User='';
    FLUSH PRIVILEGES;
    CREATE USER IF NOT EXISTS '$DB_USER'@'%' IDENTIFIED BY '$DB_PW';
    GRANT ALL PRIVILEGES ON *.* TO '$DB_USER'@'%' WITH GRANT OPTION;"
