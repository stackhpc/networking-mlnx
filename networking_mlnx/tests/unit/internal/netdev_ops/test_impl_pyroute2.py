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

import unittest.mock as mock

from networking_mlnx.internal.netdev_ops import exceptions
from networking_mlnx.internal.netdev_ops import impl_pyroute2
from networking_mlnx.tests import base


class _Attrs(object):
    """A netlink message: its attributes, by name"""

    def __init__(self, **attrs):
        self._attrs = attrs

    def get_attr(self, name):
        return self._attrs.get(name)

    def get_attrs(self, name):
        return self._attrs.get(name, [])


def _vf(node_guid, port_guid=None):
    if node_guid is None:
        return _Attrs()
    return _Attrs(
        IFLA_VF_IB_NODE_GUID={'ib_node_guid': node_guid},
        IFLA_VF_IB_PORT_GUID={'ib_port_guid': port_guid or node_guid})


class TestIpCommandGetVfGuids(base.TestCase):

    def setUp(self):
        super().setUp()
        self.ip = mock.MagicMock()
        ip_route = mock.patch.object(impl_pyroute2.pyroute2, 'IPRoute')
        ip_route.start().return_value.__enter__.return_value = self.ip
        self.addCleanup(ip_route.stop)
        self.ip.link_lookup.return_value = [7]
        self.cmd = impl_pyroute2.IpCommand()

    def _set_vfs(self, *vfs):
        self.ip.link.return_value = [_Attrs(
            IFLA_VFINFO_LIST=_Attrs(IFLA_VF_INFO=list(vfs)))]

    def test_get_vf_guids_reads_pf_once(self):
        guids = ['00:00:00:00:00:00:00:%02x' % i for i in range(64)]
        self._set_vfs(*[_vf(g) for g in guids])

        self.assertEqual({3: guids[3], 40: guids[40], 63: guids[63]},
                         self.cmd.get_vf_guids('ib0', [3, 40, 63]))
        self.ip.link_lookup.assert_called_once_with(ifname='ib0')
        self.ip.link.assert_called_once_with('get', index=7, ext_mask=1)

    def test_get_vf_guid(self):
        self._set_vfs(_vf('11:22:33:44:55:66:77:88'),
                      _vf('aa:bb:cc:dd:ee:ff:00:11'))
        self.assertEqual('aa:bb:cc:dd:ee:ff:00:11',
                         self.cmd.get_vf_guid('ib0', 1))

    def test_get_vf_guids_pf_not_found(self):
        self.ip.link_lookup.return_value = []
        self.assertRaises(exceptions.NetworkInterfaceNotFound,
                          self.cmd.get_vf_guids, 'ib0', [0])

    def test_get_vf_guids_no_guid_attrs(self):
        # Kernels older than 5.5 don't report VF GUIDs.
        self._set_vfs(_vf('11:22:33:44:55:66:77:88'), _vf(None))
        self.assertRaises(exceptions.NetlinkAttrNotFoundError,
                          self.cmd.get_vf_guids, 'ib0', [0, 1])

    def test_get_vf_guids_node_and_port_guid_differ(self):
        self._set_vfs(_vf('11:22:33:44:55:66:77:88',
                          'aa:bb:cc:dd:ee:ff:00:11'))
        self.assertRaises(exceptions.NetlinkUnexpectedAttrValue,
                          self.cmd.get_vf_guids, 'ib0', [0])

    def test_get_vf_guids_none_asked(self):
        self.assertEqual({}, self.cmd.get_vf_guids('ib0', []))
        self.ip.link.assert_not_called()

    def test_get_vf_guids_vf_not_in_dump(self):
        # For example, a VF that was removed.
        self._set_vfs(_vf('11:22:33:44:55:66:77:88'))
        self.assertRaises(IndexError, self.cmd.get_vf_guids, 'ib0', [0, 1])

    def test_get_vf_guids_keyed_by_index_as_given(self):
        self._set_vfs(_vf('11:22:33:44:55:66:77:88'),
                      _vf('aa:bb:cc:dd:ee:ff:00:11'))
        self.assertEqual({'1': 'aa:bb:cc:dd:ee:ff:00:11'},
                         self.cmd.get_vf_guids('ib0', ['1']))

    def test_get_vf_guid_no_guid_attrs(self):
        self._set_vfs(_vf(None))
        self.assertRaises(exceptions.NetlinkAttrNotFoundError,
                          self.cmd.get_vf_guid, 'ib0', 0)
