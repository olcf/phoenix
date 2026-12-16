#!/usr/bin/env python3
"""Interaction with HPCM"""
# vim: tabstop=4 expandtab shiftwidth=4 softtabstop=4

import os
import sys
import logging
import argparse
import socket
import errno
import ipaddress
import urllib.request

from yaml import load, dump
try:
    from yaml import CLoader as Loader, CDumper as Dumper
except ImportError:
    logging.info("Unable to load CLoader and/or CDumper")
    from yaml import Loader, Dumper

from ClusterShell.NodeSet import NodeSet
from ClusterShell.RangeSet import RangeSet
import phoenix
import phoenix.parallel
from phoenix.system import System
from phoenix.command import Command
from phoenix.node import Node
from phoenix.network import Network

try:
    usersettings = System.setting('cray_ex', default=dict())
except:
    usersettings = dict()
if 'leaders' in usersettings:
    usersettings['leadernodeset'] = NodeSet(usersettings['leaders'])
    usersettings['leaderlist'] = list(usersettings['leadernodeset'])
if 'startnid' not in usersettings:
    usersettings['startnid'] = 1

class ParamList(object):
    def __init__(self, node):
        self.node = node
        self.paramlist = list()

    def _quote(self, val):
        if isinstance(val, str) and ',' in val:
            val = '"{}"'.format(val)
        return val

    def addraw(self, hpcmattr, val=None):
        if val is None:
            self.paramlist.append(hpcmattr)
            return
        self.paramlist.append("{}={}".format(hpcmattr, self._quote(val)))

    def addna(self, hpcmattr, nodeattr, thedefault=None):
        if nodeattr in self.node:
            self.paramlist.append("{}={}".format(hpcmattr, self._quote(self.node[nodeattr])))
        elif thedefault != None:
            self.paramlist.append("{}={}".format(hpcmattr, self._quote(thedefault)))

    def addia(self, hpcmattr, interface, ifaceattr):
        try:
            val = self.node['interfaces'][interface][ifaceattr]
            self.paramlist.append("{}={}".format(hpcmattr, self._quote(val)))
            return True
        except KeyError:
            return False

class HpcmCommand(Command):
    @classmethod
    def get_parser(cls):
        parser = argparse.ArgumentParser(description="Generate configuration data for HPCM")
        #parser.add_argument('nodes', default=None, type=str, help='Nodes to generate configuration for')
        subparsers = parser.add_subparsers(help='sub-command help', dest='action')
        parser_hpcm = subparsers.add_parser('hpcm', help='hpcm help')
        parser_configure = subparsers.add_parser('configure-cluster', help='Generate a configure-cluster input file')
        parser_discover = subparsers.add_parser('discover', help='Generate a fastdiscover file')
        parser_discover.add_argument('nodes', default=None, type=str, help='Nodes to generate fastdiscover configuration for')
        parser_discover.add_argument('--fakemacs', default=False, action='store_true', help='Use fake MAC addresses where they are missing')
        parser_discover.add_argument('--image', default=None, type=str, help='Specify an image to use')
        parser_discover.add_argument('--disk', default=None, type=str, help='Path to a disk to use for rootfs')
        parser_exgenerate = subparsers.add_parser('exgenerate', help='Generate a cmc-switch-info file')
        parser_exgenerate.add_argument('nodes', default=None, type=str, help='Chassis to generate for')
        parser_leaders = subparsers.add_parser('leaders', help='Generate a su leader config file')
        parser_leaders.add_argument('nodes', default=None, type=str, help='Nodes to generate leader configuration for')
        parser_leaders.add_argument('--bmc', default=None, type=str, help='Interface to use for the BMC-in-os IP')
        parser_leaders.add_argument('--alias', default=None, type=str, help='Interface to use for the alias (floating) IP')
        parser_leaders.add_argument('--disk', default=None, type=str, help='Path to a disk to use for Gluster')
        parser_racknetworks = subparsers.add_parser('racknetworks', help='Generate commands to add rack networks')
        parser_repos = subparsers.add_parser('repos', help='Manage HPCM repos and repo groups')
        parser.add_argument('-v', '--verbose', action='count', default=0)
        phoenix.parallel.parser_add_arguments_parallel(parser)
        return parser

    @classmethod
    def cli(cls):
        parser = cls.get_parser()
        args = parser.parse_args()

        phoenix.setup_logging(args.verbose)
        if 'nodes' in args:
            nodes = NodeSet(args.nodes)
        else:
            nodes = None

        cmdmap = { 'configure-cluster': cls.configcluster,
                   'discover':          cls.discover,
                   'exgenerate':        cls.exgenerate,
                   'leaders':           cls.leaders,
                   'racknetworks':      cls.racknetworks,
                   'repos':             cls.repos,
                 }

        if args.action in cmdmap:
            rc = cmdmap[args.action](nodes, args)
        else:
            logging.error("Action %s not yet implemented", args.action)
            return 1
        return rc

    @classmethod
    def configcluster(cls, nodes, args):
        System.load_config()
        output = list()

        networks = Network.networks()

        # Discover section for the admin node
        output.append('[discover]')
        admindiscover, admincommand = cls._node_discover('admin1')
        output.append(admindiscover)
        output.append('')

        # Attributes section
        output.append('[attributes]')
        attr = {
            'admin_house_interface':      '',
            'admin_mgmt_interfaces':      'existing',
            'admin_mgmt_bmc_interfaces':  'existing',
            'discover_skip_switchconfig': 'yes',
            'conserver_logging':          'yes',
            'conserver_ondemand':         'no',
            'conserver_timestamp':        'yes',
            'copy_admin_ssh_config':      'yes',
            'mcell_network':              'no',
            'predictable_net_names':      'yes',
            'redundant_mgmt_network':     'no',
            'mgmt_net_routing_protocol':  'ospf',
            'mgmt_net_subnet_selection':  'next-available',
            'mgmt_vlan_start':            2001,
            'mgmt_vlan_end':              2999,
            'mgmt_ctrl_vlan_start':       3001,
            'mgmt_ctrl_vlan_end':         3999,
            }

        if 'head' in networks and 'vlan' in networks['head']:
            attr['head_vlan'] = networks['head']['vlan']
        #domain_search_path=borg.olcf.ornl.gov,olcf.ornl.gov,ccs.ornl.gov

        # TODO: Pull in other settings from system.yaml

        for key in sorted(attr):
            output.append("%s=%s" % (key, attr[key]))
        output.append('')

        # DNS Section
        output.append('[dns]')
        try:
            output.append("cluster_domain=%s" % System.setting('domain'))
        except:
            pass

        try:
            nscount=0
            for ns in System.setting('nameservers'):
                nscount = nscount + 1
                output.append('nameserver%d=%s' % (nscount, ns))
        except:
            pass
        output.append('')

        # Networks section
        output.append('[networks]')
        for netname in networks:
            netentry = list()
            net = networks[netname]
            netentry.append('name=%s' % netname)
            if 'type' in net:
                nettype = net['type']
            elif netname == 'head' or netname == 'hostmgmt':
                nettype = 'mgmt'
            elif netname == 'head-bmc' or netname == 'hostctrl':
                nettype = 'mgmt-bmc'
            elif netname[0:2] == 'ib':
                nettype = 'ib'
            else:
                nettype = 'data'
            netentry.append('type=%s' % nettype)
            if 'vlan' in net:
                netentry.append('vlan=%d' % net['vlan'])
            netentry.append('subnet=%s' % net['network'])
            netentry.append('netmask=%s' % net['netmask'])
            if 'gateway' in net:
                netentry.append('gateway=%s' % net['gateway'])
            if 'mtu' in net:
                netentry.append('mtu=%s' % net['mtu'])
            output.append(', '.join(netentry))
        output.append('')

        # Images section
        output.append('[images]')
        output.append('image_types=none')

        print('\n'.join(output))

    @classmethod
    def discover(cls, nodes, args):
        global usersettings
        System.load_config()
        Node.load_nodes(nodeset=nodes)
        missingmac = list()
        output = list()
        output.append("[discover]")
        commands = list()
        for nodename in nodes:
            result, command = cls._node_discover(nodename, image=args.image, fakemacs=args.fakemacs, missingmac=missingmac, disk=args.disk)
            output.append(result)
            if command is not None:
                commands.append(command)
        if len(missingmac) > 0 and args.fakemacs == False:
            logging.error("Nodes %s are missing a mac address. Specify --fakemacs to continue", NodeSet.fromlist(missingmac))
        else:
            for line in output:
                print(line)
            if len(commands) > 0:
                print("# Run these commands after discovering:", file=sys.stderr)
                for line in commands:
                    print(line, file=sys.stderr)
        return 0

    @classmethod
    def _node_discover(cls, nodename, image=None, fakemacs=False, missingmac=None, disk=None):
        n = Node.find_node(nodename)
        it = ParamList(n)
        command = None
        it.addna('hostname1', 'name')
        if n.get('type', 'generic') == 'mgmtsw':
            if 'internal_name' in n:
                it.addna('internal_name', 'internal_name')
            elif 'nodenums' in n:
                it.addraw('internal_name=mgmtsw{}'.format(''.join([str(x) for x in n['nodenums']])))
            elif 'nodeindex' in n:
                it.addraw('internal_name=mgmtsw{}'.format(n['nodeindex']))
            else:
                it.addraw('internal_name=mgmtsw')
            it.addna('mgmtsw_partner', 'partner')
            it.addraw('redundant_mgmt_network=yes')
            it.addraw('type=dual-leaf')
            it.addraw('ice=no')
            if 'interfaces' in n:
                iface = list(n['interfaces'])[0]
                it.addia('net', iface, 'network')
                it.addia('mgmt_net_name', iface, 'network')
                it.addia('mgmt_net_ip', iface, 'ip')
                if 'mac' not in n['interfaces'][iface]:
                    if missingmac != None:
                        missingmac.append(n['name'])
                    logging.debug("Node %s is missing a mac", n['name'])
                    if fakemacs == True:
                        it.addraw('mgmt_net_macs', cls._fakemac(n, iface))
        elif n['plugin'] == 'cray_ex' and n.get('type', 'generic') == 'nc':
            it.addna('internal_name', 'name')
            it.addia('mgmt_bmc_net_name', 'me0', 'network')
            it.addia('mgmt_bmc_net_macs', 'me0', 'mac')
            it.addia('mgmt_bmc_net_ip', 'me0', 'ip')
            it.addna('rack_nr', 'racknum')
            it.addna('chassis', 'chassis')
            it.addna('tray', 'slot')
            it.addna('cmm_parent', 'pdu')
            it.addraw('username', 'root')
            it.addraw('password', 'initial0')
            it.addraw('node_controller')
        elif n['plugin'] == 'cray_ex' and n.get('type', 'generic') == 'switch':
            it.addna('internal_name', 'name')
            it.addia('mgmt_bmc_net_name', 'eth0', 'network')
            it.addia('mgmt_bmc_net_macs', 'eth0', 'mac')
            it.addia('mgmt_bmc_net_ip', 'eth0', 'ip')
            it.addraw('username', 'root')
            it.addraw('password', 'initial0')
            if n['switchmodel'] == 'colorado':
                it.addna('rack_nr', 'racknum')
                it.addna('chassis', 'chassis')
                it.addna('tray', 'slot')
                it.addna('cmm_parent', 'pdu')
                it.addraw('switch_controller')
            else:
                it.addraw('external_switch_controller')
        elif n.get('type', 'generic') == 'cdu':
            it.addraw('internal_name', cls._get_internal_name(n))
            it.addraw('device_type', 'cdu')
            it.addia('mgmt_bmc_net_name', 'cooldev0', 'network')
            it.addia('mgmt_bmc_net_ip', 'cooldev0', 'ip')
            if not it.addia('mgmt_bmc_net_macs', 'cooldev0', 'mac') and missingmac is not None:
                missingmac.append(n['name'])
                if fakemacs == True:
                    it.addraw('mgmt_bmc_net_macs', cls._fakemac(n, 'cooldev0'))
                else:
                    logging.debug("CDU %s is missing a mac", n['name'])
            cdutype = n.get('cdutype', 'mcdu').upper()
            # Note that for snmpv1 or v2c a username and password is not used, but add_rack forces you to specify something
            command = "/opt/cmu/pcim/tools/add_rack -n %s -t %s -i %s -c 2 -u user -p pass && grep -q %s /opt/cmu/pcim/layout.txt || echo %s >> /opt/cmu/pcim/layout.txt" % (n.name, cdutype, n['interfaces']['cooldev0']['ip'], n.name, n.name)
        elif n.get('type', 'generic') == 'rdhx':
            it.addraw('internal_name', cls._get_internal_name(n))
            it.addraw('device_type', 'rdhx')
            it.addia('mgmt_bmc_net_name', 'cooldev0', 'network')
            it.addia('mgmt_bmc_net_ip', 'cooldev0', 'ip')
            if not it.addia('mgmt_bmc_net_macs', 'cooldev0', 'mac') and missingmac is not None:
                missingmac.append(n['name'])
                if fakemacs == True:
                    it.addraw('mgmt_bmc_net_macs', cls._fakemac(n, 'cooldev0'))
                else:
                    logging.debug("RDHX %s is missing a mac", n['name'])
            # Note that for snmpv1 or v2c a username and password is not used, but add_rack forces you to specify something
            command = "/opt/cmu/pcim/tools/add_rack -n %s -t RDHX -i %s -c 2 -u user -p pass && grep -q %s /opt/cmu/pcim/layout.txt || echo %s >> /opt/cmu/pcim/layout.txt" % (n.name, n['interfaces']['cooldev0']['ip'], n.name, n.name)
        elif n.get('type', 'generic') == 'pdu':
            it.addraw('internal_name', cls._get_internal_name(n))
            it.addraw('device_type', 'pdu')
            it.addia('mgmt_bmc_net_name', 'pdu0', 'network')
            it.addia('mgmt_bmc_net_ip', 'pdu0', 'ip')
            if not it.addia('mgmt_bmc_net_macs', 'pdu0', 'mac') and missingmac is not None:
                missingmac.append(n.name)
                if fakemacs == True:
                    it.addraw('mgmt_bmc_net_macs', cls._fakemac(n, 'pdu0'))
            else:
                logging.debug("PDU %s is missing a mac", n.name)
        else:
            it.addraw('internal_name', cls._get_internal_name(n))
            cls._add_interfaces(n, it, fakemacs=fakemacs, missingmac=missingmac)
            if n.get('type', 'generic') == 'admin' or n.get('type', 'generic') == 'leader':
                it.addna('rootfs', 'rootfs', 'disk')
                if disk:
                    it.addraw('force_disk', '%s' % disk)
                else:
                    it.addna('force_disk', 'force_disk', '/dev/disk/by-path/pci-0000:06:00.0-scsi-0:1:0:0')
            elif n.get('type', 'generic') == 'compute':
                it.addna('rootfs', 'rootfs', 'nfs')
                it.addna('nfs_writable_type', 'tmpfs-overlay', 'tmpfs-overlay')
            else:
                it.addna('rootfs', 'rootfs', 'tmpfs')
            it.addna('architecture', 'arch', 'x86_64')
            if image:
                it.addraw('image', image)
            else:
                it.addna('image', 'image', 'unknown')
            it.addna('bmc_username', 'bmcuser', 'root')
            it.addna('bmc_password', 'bmcpassword', 'initial0')
            it.addraw('conserver_logging', 'yes')
            it.addraw('redundant_mgmt_network', 'yes')
            it.addraw('predictable_net_names', 'yes')
            it.addna('dhcp_bootfile', 'ipxe-direct')
            it.addna('transport', 'hpcm_transport', 'rsync')
            it.addna('console_device', 'console', 'ttyS0')
            if 'location' in n and n.get('location').isalnum():
                it.addraw('alias_groups', 'cm-geo-name:%s' % n['location'])
            if n['plugin'] == 'cray_ex' and n.get('type', 'generic') == 'compute':
                it.addna('card_type', 'bmccardtype', 'IPMI')
                it.addna('rack_nr', 'racknum')
                it.addna('chassis', 'chassis')
                it.addna('tray', 'slot')
                it.addna('node_nr', 'nodenum')
                it.addna('controller_nr', 'board')
                it.addna('node_controller', 'bmc')
                it.addraw('network_group', "rack%d" % n['racknum'])
                it.addraw('cmcinventory_managed', 'yes')
                it.addraw('alias_groups', 'cm-geo-name:%s' % n['xname'])
                if 'mac' not in n['interfaces']['bond0']:
                    if missingmac != None:
                        missingmac.append(n['name'])
                    logging.debug("Node %s is missing a mac", n['name'])
                    if fakemacs == True:
                        it.addraw('mgmt_net_macs', cls._fakemac(n))
                if 'leaderlist' in usersettings:
                    leaderidx = (n['nodeindex'] - usersettings['startnid']) % len(usersettings['leaderlist'])
                    it.addraw('su_leader', (usersettings['leaderlist'][leaderidx]))
            else:
                it.addna('card_type', 'bmccardtype', 'ILO')
        return ', '.join(it.paramlist), command

    @classmethod
    def _fakemac(cls, n, interface='bond0'):
        ''' Return a fake mac address. Might need a different algorithm'''
        try:
            ipstr = n['interfaces'][interface]['ip'].decode()
        except:
            ipstr = n['interfaces'][interface]['ip']
        ipint = int(ipaddress.ip_address(ipstr)) + (0x22 << 40)
        macstr = "%012x" % ipint
        output = ':'.join([macstr[i:i+2] for i in range(0, len(macstr), 2)])
        return output

    @classmethod
    def _get_internal_name(cls, n):
        if 'hpcm_servicenum' in n:
            servicenum = n['hpcm_servicenum']
        elif 'type' in n and n['type'] == 'admin':
            return 'admin'
        elif 'type' in n and n['type'] == 'cdu':
            if 'cooldevnum' in n:
                return 'cooldev%d' % n['cooldevnum']
            else:
                return 'cooldev%d' % n['nodeindex']
        elif 'type' in n and n['type'] == 'rdhx':
            if 'cooldevnum' in n:
                return 'cooldev%d' % n['cooldevnum']
            else:
                return 'cooldev%d' % (n['nodeindex'] + 100)
        elif 'type' in n and n['type'] == 'pdu':
            if 'pdunum' in n:
                return 'pdu%d' % n['pdunum']
            else:
                return 'pdu%d' % n['nodeindex']
        elif 'type' in n and n['type'] == 'compute' and n['plugin'] == 'cray_ex':
            servicenum = (2000000000 + n['racknum'] * 10000 +
                          n['chassis'] * 1000 + n['slot'] * 100 +
                          n['board'] * 10 + n['nodenum'])
        elif 'racknum' in n and 'slot' in n and n['plugin'] == 'cray_ex':
            servicenum = n['racknum'] * 100 + n['slot']
            if 'board' in n and n['board'] > 0:
                servicenum = servicenum * 10 + n['board']
        elif 'type' in n:
            nodetype = n['type']
            if nodetype == 'leader':
                servicenum = 200 + n['nodeindex']
            elif nodetype == 'service':
                servicenum = 300 + n['nodeindex']
            elif nodetype == 'login':
                servicenum = 400 + n['nodeindex']
            elif nodetype == 'gateway':
                servicenum = 500 + n['nodeindex']
            elif nodetype == 'utility':
                servicenum = 600 + n['nodeindex']
            else:
                servicenum = 700 + n['nodeindex']
        else:
            servicenum = 800 + n['nodeindex']
        return 'service%d' % servicenum

    @classmethod
    def _add_interfaces(cls, n, it, fakemacs=False, missingmac=None):
        dnets = dict()
        for interface in sorted(n['interfaces']):
            if interface == 'bmc':
                if 'mac' not in n['interfaces'][interface] or n['interfaces'][interface]['mac'] is None or n['interfaces'][interface]['mac'] == 'None':
                    logging.debug("There is no mac for %s interface %s", n['name'], interface)
                    if missingmac is not None:
                        missingmac.append(n['name'])
                    if fakemacs:
                        it.addraw('mgmt_bmc_net_macs', cls._fakemac(n, 'bmc'))
                else:
                    logging.debug("the mac is %s type %s", n['interfaces'][interface]['mac'], type(n['interfaces'][interface]['mac']))
                    it.addia('mgmt_bmc_net_macs', 'bmc', 'mac')
                it.addia('mgmt_bmc_net_ip', 'bmc', 'ip')
                it.addia('mgmt_bmc_net_name', 'bmc', 'network')
            elif interface == 'bond0':
                if 'mac' not in n['interfaces'][interface] or n['interfaces'][interface]['mac'] is None or n['interfaces'][interface]['mac'] == 'None':
                    logging.debug("There is no mac for %s %s", n['name'], interface)
                    if missingmac is not None:
                        missingmac.append(n['name'])
                    if fakemacs:
                        it.addraw('mgmt_net_macs', cls._fakemac(n, 'bond0'))
                else:
                    it.addia('mgmt_net_macs', 'bond0', 'mac')
                it.addia('mgmt_net_ip', 'bond0', 'ip')
                it.addia('mgmt_net_name', 'bond0', 'network')
                it.addraw('mgmt_net_bonding_mode', '802.3ad')
                it.addraw('mgmt_net_bonding_master', 'bond0')
                if 'bondmembers' in n['interfaces']['bond0']:
                    bondmembers = n['interfaces']['bond0']['bondmembers']
                else:
                    bondmembers = cls._get_bond0_bondmembers(n)
                if type(bondmembers) == list:
                    if len(bondmembers) > 1:
                        it.addraw('mgmt_net_bonding_mode', '802.3ad')
                    else:
                        it.addraw('mgmt_net_bonding_mode', 'active-backup')
                    bondmembers = ','.join(bondmembers)
                else:
                    it.addraw('mgmt_net_bonding_mode', 'active-backup')
                it.addraw('mgmt_net_interfaces', bondmembers)
            elif interface == 'ib0':
                it.addia('ib_0_ip', 'ib0', 'ip')
            elif interface == 'ib1':
                it.addia('ib_1_ip', 'ib1', 'ip')
            elif '.' in interface:
                logging.debug("Skipping vlan interface %s", interface)
            else:
                # This is a data network
                if 'hpcmnetwork' in  n['interfaces'][interface]:
                    net = n['interfaces'][interface]['hpcmnetwork']
                else:
                    net = n['interfaces'][interface]['network']
                if net not in dnets:
                    dnets[net] = {'interfaces': list(), 'ips': list(), 'ips6': list()}
                dnets[net]['interfaces'].append(interface)
                if 'ip' in n['interfaces'][interface]:
                    dnets[net]['ips'].append(n['interfaces'][interface]['ip'])
                if 'ip6' in n['interfaces'][interface]:
                    dnets[net]['ips6'].append(n['interfaces'][interface]['ip6'])
        dnetnum = 1
        for dnetname, dnet in dnets.items():
            it.addraw('data%d_net_name' % dnetnum, dnetname)
            it.addraw('data%d_net_interfaces' % dnetnum, ','.join(dnet['interfaces']))
            if len(dnet['ips']) > 0:
                it.addraw('data%d_net_ip' % dnetnum, ','.join(dnet['ips']))
            if len(dnet['ips6']) > 0:
                it.addraw('data%d_net_ipv6' % dnetnum, ','.join(dnet['ips6']))
            dnetnum = dnetnum + 1

    @classmethod
    def _get_bond0_bondmembers(cls, n):
        if n['plugin'] != 'cray_ex':
            return 'eth0'
        if 'mgmtinterface' in n:
            return n['mgmtinterface']

        global usersettings
        boardmap = { 'windom':       'enp65s0',
                     'antero':       'enp65s0',
                     'grizzly_peak': 'enp195s0',
                     'bard_peak':    'enp148s0',
                   }
        try:
            if 'bladetype' in n:
                return boardmap[n['bladetype']]
            if 'bladetype' in usersettings:
                return boardmap[usersettings['bladetype']]
        except KeyError:
            pass
        return 'eno1'

    @classmethod
    def _read_metadata(cls):
        git_checkout_path='/root/hpcm_data'
        hostname = socket.gethostname()
        filename = '%s/metadata/%s.yaml' % (git_checkout_path, hostname)
        try:
            logging.info("Loading metadata file '%s'", filename)
            with open(filename) as metadatafd:
                metadata = load(metadatafd, Loader=Loader) or {}
                return metadata
        except Exception as e:
            logging.error("Could not read metadata: %s", e)
            return {}

    @classmethod
    def exgenerate(cls, nodes, args):
        # mac_address=02:08:34:00:00:00, mgmtsw=d210sw1, vlans=3100, default_vlan=2100, bonding=manual, ports=1/1/1, redundant=yes, cmc_type=cmm, cmc_hostname=x2100c0
        # vlan=3100, mgmtsw=d210sw1, configured=no, chassis_type=cmm, vlan_type=hostctrl
        cabs_per_cdu = 3
        chassis = NodeSet(nodes)
        racklist = list(NodeSet(usersettings['racks']))
        vlans_map = dict()
        hostmgmtvlanmode = usersettings.get('hostmgmtvlanmode', 'rack-based')
        hostctrlvlanmode = usersettings.get('hostctrlvlanmode', 'rack-based')
        firstrack = int(racklist[0][1:])
        for cid in chassis:
            c = Node.find_node(cid)
            mac = c['interfaces']['me0']['mac']
            rack = c['rack']
            racknum = c['racknum']
            switch_in_row = (racknum%100)//cabs_per_cdu
            switch='d%dsw1' % (((racknum//100) * 10) + switch_in_row)
            cab_in_switch = (racknum % 100) % cabs_per_cdu
            ports = '1/1/%d' % (cab_in_switch*10 + c['chassis'] + 1)
            if hostctrlvlanmode == 'sequential':
                vlans = usersettings['hostctrlvlanstart'] + racklist.index(rack)
            else:
                vlans = racknum - firstrack + usersettings['hostctrlvlanstart']
            if vlans not in vlans_map:
                vlans_map[vlans] = { 'mgmtsw': switch,
                                     'configured': 'no',
                                     'chassis_type': 'cmm',
                                     'vlan_type': 'hostctrl'
                                   }
            if hostmgmtvlanmode == 'sequential':
                default_vlan = usersettings['hostmgmtvlanstart'] + racklist.index(rack)
            else:
                default_vlan = racknum - firstrack + usersettings['hostmgmtvlanstart']
            if default_vlan not in vlans_map:
                vlans_map[default_vlan] = { 'mgmtsw': switch,
                                            'configured': 'no',
                                            'chassis_type': 'cmm',
                                            'vlan_type': 'hostmgmt'
                                           }
            print("mac_address=%s, mgmtsw=%s, vlans=%d, default_vlan=%d, bonding=manual, ports=%s, redundant=yes, cmc_type=cmm, cmc_hostname=%s" % (mac, switch, vlans, default_vlan, ports, cid))
        for vlan in sorted(vlans_map):
            print("vlan=%s, %s" % (vlan, ', '.join(['%s=%s' % (k, v) for k, v in vlans_map[vlan].items()])))

    @classmethod
    def leaders(cls, nodes, args):
        if args.bmc is None:
            args.bmc = 'bond0.bmc'
        if args.alias is None:
            args.alias = 'bond0.head'
        if args.disk is None:
            args.disk = '/dev/disk/by-path/pci-0000:06:00.0-scsi-0:1:0:1'

        for nodename in nodes:
            node = Node.find_node(nodename)
            try:
                bmcip = node['interfaces'][args.bmc]['ip']
            except KeyError:
                logging.error('Could not find BMC IP for %s', nodename)
                return 1
            try:
                aliasip = node['interfaces'][args.alias]['ip']
            except KeyError:
                logging.error('Could not find Alias IP for %s', nodename)
                return 1

            print("%s,%s,%s,%s" % (node['name'], bmcip, aliasip, args.disk))

    @classmethod
    def racknetworks(cls, nodes, args):
        if System.setting('cray_ex', default=None) is not None:
            # Legacy cray_ex racknetwork support, leave unchanged for now
            cls.racknetworks_crayex(node, args)
            return

        for netname, network in Network.networks().items():
            has_ipv4 = True if 'network' in network else False
            has_ipv6 = True if 'network6' in network else False

            has_ipv4_racks = True if 'rackprefix' in network or 'racknetmask' in network else False
            has_ipv6_racks = True if 'rackprefix6' in network or 'racknetmask6' in network else False

            if not has_ipv4_racks and not has_ipv6_racks:
                continue

            # In HPCM, a given interface can only be a part of one network.
            # That means that if it has an ipv4 and an ipv6 address, the network
            # must have a matching subnets for both address families.
            # Iterate across the ipv4 networks and match it with the ipv6 one.
            # That means the ipv6 subnet count cannot be smaller than ipv4.
            if has_ipv4 and has_ipv6 and len(network['subnets']) > len(network['subnets6']):
                raise ValueError('Network %s has more ipv4 subnets than ipv6 - not currently supported' % netname)

            if 'racksinclude' in network:
                racksinclude = list(RangeSet(network['racksinclude']).intiter())
            else:
                if has_ipv4_racks:
                    racksinclude = range(len(network['subnets']))
                elif has_ipv6_racks:
                    racksinclude = range(len(network['subnets6']))

            for idx in racksinclude:
                if has_ipv4_racks:
                    subnet = network['subnets'][idx]
                if has_ipv6_racks:
                    subnet6 = network['subnets6'][idx]

                # Rarely, the racknetmask does not match the network prefix
                if 'racknetmask' in network:
                    subnet = ipaddress.ip_network('%s/%s' % (subnet.network_address, network['racknetmask']))

                parameters = [ "cm network add" ]
                # The --force parameter avoids questions
                parameters.append("--force")
                parameters.append("-w %s%d" % (netname, idx))
                if netname == 'head' or netname == 'hostmgmt':
                    parameters.append("-T mgmt")
                elif netname == 'head-bmc' or netname == 'hostctrl':
                    parameters.append("-T bmc")
                else:
                    parameters.append("-T data")

                if has_ipv4_racks:
                    parameters.append("-b %s" % subnet.network_address)
                    parameters.append("-m %s" % subnet.netmask)
                    if 'rackgateway' in network:
                        try:
                            if network['rackgateway'] == 'first':
                                gw = subnet[1]
                            elif network['rackgateway'] == 'last':
                                gw = subnet[-2]
                            else:
                                gw = subnet[int(network['rackgateway'])]
                        except:
                            gw = None
                        if gw is not None:
                            parameters.append("-g %s" % gw)
                if has_ipv6_racks:
                    parameters.append("-6b %s" % subnet6.network_address)
                    parameters.append("-6m /%s" % subnet6.prefixlen)
                    if 'rackgateway6' in network:
                        try:
                            if network['rackgateway6'] == 'first':
                                gw = subnet6[1]
                            elif network['rackgateway6'] == 'last':
                                gw = subnet6[-2]
                            else:
                                gw = subnet[int(network['rackgateway6'])]
                        except:
                            gw = None
                        if gw is not None:
                            parameters.append("-6g %s" % gw)
                if 'mtu' in network:
                    parameters.append("-M %d" % network['mtu'])
                parameters.append("-a")
                if idx != int(racksinclude[-1]):
                    parameters.append("--skip-update-config")
                print(" ".join(parameters))

    @classmethod
    def racknetworks_crayex(cls, nodes, args):
        global usersettings
        hostmgmtvlanmode = usersettings.get('hostmgmtvlanmode', 'rack-based')
        hostmgmtstart = usersettings.get('hostmgmtvlanstart', 2000)
        hostmgmtnet = Network.find_network('hostmgmt')
        hostctrlvlanmode = usersettings.get('hostctrlvlanmode', 'rack-based')
        hostctrlstart = usersettings.get('hostctrlvlanstart', 3000)
        hostctrlnet = Network.find_network('hostctrl')
        racks = NodeSet(usersettings['racks'])
        if 'emptyracks' in usersettings:
            emptyracks = NodeSet(usersettings['emptyracks'])
        else:
            emptyracks = list()
        numracks = len(racks)
        firstrack = int(racks[0][1:])
        for rackidx, rack in enumerate(racks):
            if rack in emptyracks:
                continue
            racknum = int(rack[1:])
            skip = " --skip-update-config"
            if hostmgmtvlanmode == 'sequential':
                hmvlan = rackidx + hostmgmtstart
            else:
                hmvlan = racknum - firstrack + hostmgmtstart
            print("cm network add -w hostmgmt%d -T mgmt -b %s -m %s -v %d -G -a --rack %d%s" % \
                (hmvlan, hostmgmtnet['ipobj'].network_address + rackidx * hostmgmtnet['rackaddresses'], hostmgmtnet['racknetmask'], hmvlan, rackidx + 1, skip))
            if rackidx == numracks - 1:
                skip = ""
            if hostctrlvlanmode == 'sequential':
                hcvlan = rackidx + hostctrlstart
            else:
                hcvlan = racknum - firstrack + hostctrlstart
            print("cm network add -w hostctrl%d -T mgmt-bmc -b %s -m %s -v %d -G -a --rack %d%s" % \
                (hcvlan, hostctrlnet['ipobj'].network_address + rackidx * hostctrlnet['rackaddresses'], hostctrlnet['racknetmask'], hcvlan, rackidx + 1, skip))

    @classmethod
    def repos(cls, nodes, args):
        repodir = '/opt/clmgr/repos/cm-repodata'
        repogroupdir = '/opt/clmgr/repos/cm-repogroups'
        metadata = cls._read_metadata()
        try:
            repos = metadata['repos']
        except KeyError:
            logging.error("repos section not found in metadata")
            return
        if not os.path.exists(repogroupdir):
            os.mkdir(repogroupdir)
        for repo in repos:
            path = '%s/%s' % (repodir, repo)
            typefile = '%s/repo-type' % path
            urlfile = '%s/repo-url' % path
            rpmfile = '%s/cm.rpmlist' % path
            priofile = '%s/priority' % path
            try:
                os.mkdir(path)
            except OSError as e:
                if e.errno == errno.EEXIST:
                    pass
                else:
                    raise
            if isinstance(repos[repo], dict):
                url = repos[repo]['url']
            else:
                url = repos[repo]
            with open(typefile, 'w') as filefd:
                filefd.write('repo-md')
            with open(urlfile, 'w') as filefd:
                filefd.write(url)
            if isinstance(repos[repo], dict) and 'priority' in repos[repo]:
                with open(priofile, 'w') as filefd:
                    filefd.write(str(repos[repo]['priority']))
            else:
                try:
                    os.unlink(priofile)
                except:
                    pass

            try:
                os.unlink(rpmfile)
            except:
                pass
            try:
                response = urllib.request.urlopen('%s/clusters/cm.rpmlist' % url, timeout=5).read().decode('utf-8')
                with open(rpmfile, 'w') as filefd:
                    filefd.write(response)
            except:
                pass
        try:
            images = metadata['images']
        except KeyError:
            logging.error("images section not found in metadata")
            return
        for image in set(images):
            if 'repos' not in images[image]:
                logging.error("repos section not found in image %s", image)
                return
            path = '%s/%s' % (repogroupdir, image)
            try:
                os.mkdir(path)
            except OSError as e:
                if e.errno == errno.EEXIST:
                    pass
                else:
                    raise
            for file in os.listdir(path):
                os.unlink('%s/%s' % (path,file))
            for repo in images[image]['repos']:
                src = '%s/%s' % (repodir, repo)
                dst = '%s/%s' % (path, repo)
                os.symlink(src, dst)
        os.system("crepo --recreate-rpmlists")

    @classmethod
    def run(cls, client):
        ''' Run the action for a single host (this is one instance of a parallel request '''
        action = client.command[1]
        client.output("Not yet implemented", stderr=True)
        return 1

if __name__ == '__main__':
    sys.exit(ConfCommand.run())
