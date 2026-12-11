import logging
from unittest.mock import patch

from suse_migration_services.defaults import Defaults
from suse_migration_services.units import wait_bond
from suse_migration_services.units.wait_bond import (
    AD_COLLECTING,
    AD_DEFAULTED,
    AD_DISTRIBUTING,
    AD_EXPIRED,
    AD_IN_SYNC,
    TIMEOUT_8023AD,
    TIMEOUT_OTHER,
    bond_converged,
    is_8023ad_mode,
    is_lacp_converged,
    main,
    parse_bond,
    parse_port_state,
    wait_for_bonds,
)

LOG_NAME = Defaults.get_migration_log_name()

HEADER_8023AD = """Ethernet Channel Bonding Driver: v5.14.0

Bonding Mode: IEEE 802.3ad Dynamic link aggregation
Transmit Hash Policy: layer2 (0)
MII Status: up
MII Polling Interval (ms): 100

802.3ad info
LACP active: on
LACP rate: slow
Aggregator selection policy (ad_select): stable
System priority: 65535
System MAC address: 52:54:00:aa:bb:cc
Active Aggregator Info:
\tAggregator ID: 1
\tNumber of ports: 2
\tActor Key: 9
\tPartner Key: 1
\tPartner Mac Address: {partner_mac}
"""

SLAVE_8023AD = """
Slave Interface: {name}
MII Status: {mii}
Speed: 1000 Mbps
Duplex: full
Link Failure Count: 0
Permanent HW addr: 52:54:00:aa:bb:01
Slave queue ID: 0
Aggregator ID: 1
Actor Churn State: none
Partner Churn State: none
details actor lacp pdu:
    system priority: 65535
    system mac address: 52:54:00:aa:bb:cc
    port key: 9
    port priority: 255
    port number: 1
    port state: 61
details partner lacp pdu:
    system priority: 32768
    system mac address: 00:11:22:33:44:55
    oper key: 1
    port priority: 32768
    port number: 1
    port state: {port_state}
"""

SLAVE_OLD_KERNEL = """
Slave Interface: {name}
MII Status: {mii}
Speed: 1000 Mbps
Duplex: full
Link Failure Count: 0
Permanent HW addr: 52:54:00:aa:bb:01
Aggregator ID: 1
"""

HEADER_ACTIVE_BACKUP = """Ethernet Channel Bonding Driver: v5.14.0

Bonding Mode: fault-tolerance (active-backup)
Primary Slave: None
Currently Active Slave: eth0
MII Status: up
MII Polling Interval (ms): 100
"""

SLAVE_OTHER = """
Slave Interface: {name}
MII Status: {mii}
Speed: 1000 Mbps
Duplex: full
Link Failure Count: 0
"""

PARTNER_MAC = '00:11:22:33:44:55'
ZERO_MAC = '00:00:00:00:00:00'


def bond_8023ad(partner_mac=PARTNER_MAC, slaves=None):
    if slaves is None:
        slaves = [
            ('eth0', 'up', '63'),
            ('eth1', 'up', 'collecting, distributing, in_sync (0x3c)'),
        ]
    text = HEADER_8023AD.format(partner_mac=partner_mac)
    for name, mii, port_state in slaves:
        text += SLAVE_8023AD.format(name=name, mii=mii, port_state=port_state)
    return text


def bond_old_kernel(partner_mac=PARTNER_MAC, slaves=(('eth0', 'up'), ('eth1', 'down'))):
    text = HEADER_8023AD.format(partner_mac=partner_mac)
    for name, mii in slaves:
        text += SLAVE_OLD_KERNEL.format(name=name, mii=mii)
    return text


def bond_other(slaves=(('eth0', 'up'), ('eth1', 'down'))):
    text = HEADER_ACTIVE_BACKUP
    for name, mii in slaves:
        text += SLAVE_OTHER.format(name=name, mii=mii)
    return text


CONVERGED_8023AD = bond_8023ad()
NOT_CONVERGED_8023AD = bond_8023ad(partner_mac=ZERO_MAC)
DEGRADED_8023AD = bond_old_kernel()
CONVERGED_OTHER = bond_other()
NOT_CONVERGED_OTHER = bond_other(slaves=(('eth0', 'down'), ('eth1', 'down')))


class Sleeper:
    def __init__(self, on_call=None):
        self.calls = []
        self.on_call = on_call

    def __call__(self, seconds):
        self.calls.append(seconds)
        if self.on_call:
            self.on_call(len(self.calls))


def records(caplog, level):
    return [r.getMessage() for r in caplog.records if r.levelno == level]


class TestPureHelpers:
    def test_is_lacp_converged_true(self):
        assert is_lacp_converged(63)
        assert is_lacp_converged(AD_IN_SYNC | AD_COLLECTING | AD_DISTRIBUTING)
        assert is_lacp_converged(0x3c)

    def test_is_lacp_converged_defaulted(self):
        assert not is_lacp_converged(0x7c)
        assert not is_lacp_converged(0x3c | AD_DEFAULTED)

    def test_is_lacp_converged_expired(self):
        assert not is_lacp_converged(0x3c | AD_EXPIRED)

    def test_is_lacp_converged_missing_in_sync(self):
        assert not is_lacp_converged(AD_COLLECTING | AD_DISTRIBUTING)
        assert not is_lacp_converged(AD_IN_SYNC | AD_COLLECTING)
        assert not is_lacp_converged(0)

    def test_parse_port_state_integer(self):
        assert parse_port_state('63') == 63
        assert parse_port_state('  61 ') == 61

    def test_parse_port_state_hex(self):
        assert parse_port_state('collecting, distributing, in_sync (0x3c)') == 0x3c
        assert parse_port_state('defaulted (0x7c)') == 0x7c

    def test_parse_port_state_unparseable(self):
        assert parse_port_state('collecting, distributing') is None
        assert parse_port_state('') is None

    def test_is_8023ad_mode(self):
        assert is_8023ad_mode(CONVERGED_8023AD)
        assert not is_8023ad_mode(CONVERGED_OTHER)
        assert not is_8023ad_mode('MII Status: up\n')

    def test_parse_bond_8023ad(self):
        info = parse_bond(CONVERGED_8023AD)
        assert info['is_8023ad']
        assert info['mode'] == 'IEEE 802.3ad Dynamic link aggregation'
        assert info['partner_mac'] == PARTNER_MAC
        assert info['slaves'] == [
            {'name': 'eth0', 'mii_up': True, 'partner_port_state': 63},
            {'name': 'eth1', 'mii_up': True, 'partner_port_state': 0x3c},
        ]

    def test_parse_bond_ignores_lines_before_slave(self):
        text = 'Bonding Mode: balance-rr\nMII Status: up\nport state: 63\nfoo\n'
        info = parse_bond(text)
        assert not info['is_8023ad']
        assert info['slaves'] == []
        assert info['partner_mac'] is None

    def test_bond_converged_8023ad_missing_partner_mac(self):
        text = 'Bonding Mode: IEEE 802.3ad Dynamic link aggregation\n'
        converged, reason = bond_converged(True, text)
        assert not converged
        assert 'missing' in reason

    def test_bond_converged_8023ad_zero_partner_mac(self):
        converged, reason = bond_converged(True, NOT_CONVERGED_8023AD)
        assert not converged
        assert ZERO_MAC in reason

    def test_bond_converged_8023ad_no_slave_up(self):
        text = bond_old_kernel(slaves=(('eth0', 'down'),))
        converged, reason = bond_converged(True, text)
        assert not converged
        assert 'no slave with MII status up' in reason
        assert 'eth0(down)' in reason

    def test_bond_converged_8023ad_no_slaves(self):
        text = bond_old_kernel(slaves=())
        converged, reason = bond_converged(True, text)
        assert not converged
        assert 'slaves: none' in reason

    def test_bond_converged_8023ad_defaulted_port_state(self):
        text = bond_8023ad(slaves=[('eth0', 'up', '63'), ('eth1', 'up', 'defaulted (0x7c)')])
        converged, reason = bond_converged(True, text)
        assert not converged
        assert 'eth1(port state: 0x7c)' in reason

    def test_bond_converged_8023ad_unknown_port_state(self):
        text = bond_8023ad(slaves=[('eth0', 'up', '63'), ('eth1', 'up', 'garbage')])
        converged, reason = bond_converged(True, text)
        assert not converged
        assert 'eth1(port state: unknown)' in reason

    def test_bond_converged_8023ad_down_slave_not_checked(self):
        text = bond_8023ad(slaves=[('eth0', 'up', '63'), ('eth1', 'down', '0x7c (0x7c)')])
        converged, reason = bond_converged(True, text)
        assert converged
        assert 'eth1(down)' in reason

    def test_bond_converged_8023ad_old_kernel(self):
        converged, reason = bond_converged(True, DEGRADED_8023AD)
        assert converged
        assert 'no per slave LACP details' in reason

    def test_bond_converged_other(self):
        assert bond_converged(False, CONVERGED_OTHER)[0]
        converged, reason = bond_converged(False, NOT_CONVERGED_OTHER)
        assert not converged
        assert 'no slave with MII status up' in reason


class TestWaitForBonds:
    def setup_method(self, method):
        self.sleeper = Sleeper()

    def test_no_bond_files(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger=LOG_NAME)
        wait_for_bonds(bonding_dir=str(tmp_path), sleeper=self.sleeper)
        assert self.sleeper.calls == []
        assert 'No bond interfaces found' in ' '.join(records(caplog, logging.INFO))

    def test_missing_bonding_dir(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger=LOG_NAME)
        wait_for_bonds(bonding_dir=str(tmp_path / 'nonexistent'), sleeper=self.sleeper)
        assert self.sleeper.calls == []
        assert 'No bond interfaces found' in ' '.join(records(caplog, logging.INFO))

    @patch('suse_migration_services.units.wait_bond.glob.glob')
    def test_glob_fails(self, mock_glob, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger=LOG_NAME)
        mock_glob.side_effect = OSError('boom')
        wait_for_bonds(bonding_dir=str(tmp_path), sleeper=self.sleeper)
        assert self.sleeper.calls == []
        assert 'Failed to list bond interfaces: boom' in records(caplog, logging.WARNING)

    def test_8023ad_converged_first_poll(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger=LOG_NAME)
        (tmp_path / 'bond0').write_text(CONVERGED_8023AD)
        wait_for_bonds(bonding_dir=str(tmp_path), sleeper=self.sleeper)
        assert self.sleeper.calls == []
        infos = records(caplog, logging.INFO)
        assert 'Waiting up to {0}s for bond bond0'.format(TIMEOUT_8023AD) in infos[0]
        assert 'Bond bond0 (IEEE 802.3ad Dynamic link aggregation) converged after 0s' in infos[1]
        assert records(caplog, logging.WARNING) == []
        assert records(caplog, logging.ERROR) == []

    def test_8023ad_converges_after_polls(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger=LOG_NAME)
        bond = tmp_path / 'bond0'
        bond.write_text(NOT_CONVERGED_8023AD)

        def on_call(count):
            if count == 3:
                bond.write_text(CONVERGED_8023AD)

        sleeper = Sleeper(on_call)
        wait_for_bonds(bonding_dir=str(tmp_path), sleeper=sleeper)
        assert len(sleeper.calls) == 3
        assert 'converged after 3s' in records(caplog, logging.INFO)[-1]
        assert records(caplog, logging.ERROR) == []

    def test_8023ad_timeout(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger=LOG_NAME)
        (tmp_path / 'bond0').write_text(NOT_CONVERGED_8023AD)
        wait_for_bonds(bonding_dir=str(tmp_path), sleeper=self.sleeper)
        assert len(self.sleeper.calls) == TIMEOUT_8023AD
        errors = records(caplog, logging.ERROR)
        assert len(errors) == 2
        assert 'did not converge within {0}s'.format(TIMEOUT_8023AD) in errors[0]
        assert 'no LACP partner on active aggregator' in errors[0]
        assert errors[1] == 'Content of {0}:\n{1}'.format(
            tmp_path / 'bond0', NOT_CONVERGED_8023AD
        )

    def test_8023ad_converged_degraded(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger=LOG_NAME)
        (tmp_path / 'bond0').write_text(DEGRADED_8023AD)
        wait_for_bonds(bonding_dir=str(tmp_path), sleeper=self.sleeper)
        assert self.sleeper.calls == []
        assert 'converged after 0s' in records(caplog, logging.INFO)[-1]
        assert records(caplog, logging.WARNING) == [
            'Bond bond0 is degraded, slaves down: eth1'
        ]
        assert records(caplog, logging.ERROR) == []

    def test_other_converged(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger=LOG_NAME)
        (tmp_path / 'bond0').write_text(CONVERGED_OTHER)
        wait_for_bonds(bonding_dir=str(tmp_path), sleeper=self.sleeper)
        assert self.sleeper.calls == []
        infos = records(caplog, logging.INFO)
        assert 'Waiting up to {0}s for bond bond0'.format(TIMEOUT_OTHER) in infos[0]
        assert 'Bond bond0 (fault-tolerance (active-backup)) converged' in infos[1]
        assert records(caplog, logging.ERROR) == []

    def test_custom_named_bond_discovered(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger=LOG_NAME)
        (tmp_path / 'tbond').write_text(CONVERGED_OTHER)
        wait_for_bonds(bonding_dir=str(tmp_path), sleeper=self.sleeper)
        assert self.sleeper.calls == []
        infos = records(caplog, logging.INFO)
        assert 'Waiting up to {0}s for bond tbond'.format(TIMEOUT_OTHER) in infos[0]
        assert 'Bond tbond (fault-tolerance (active-backup)) converged after 0s' in infos[1]
        assert records(caplog, logging.ERROR) == []

    def test_other_timeout(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger=LOG_NAME)
        (tmp_path / 'bond0').write_text(NOT_CONVERGED_OTHER)
        wait_for_bonds(bonding_dir=str(tmp_path), sleeper=self.sleeper)
        assert len(self.sleeper.calls) == TIMEOUT_OTHER
        errors = records(caplog, logging.ERROR)
        assert 'did not converge within {0}s'.format(TIMEOUT_OTHER) in errors[0]
        assert NOT_CONVERGED_OTHER in errors[1]

    def test_unknown_mode(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger=LOG_NAME)
        (tmp_path / 'bond0').write_text(SLAVE_OTHER.format(name='eth0', mii='up'))
        wait_for_bonds(bonding_dir=str(tmp_path), sleeper=self.sleeper)
        assert 'Bond bond0 (unknown) converged' in records(caplog, logging.INFO)[-1]

    def test_multiple_bonds_one_not_converged(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger=LOG_NAME)
        (tmp_path / 'bond0').write_text(CONVERGED_8023AD)
        (tmp_path / 'bond1').write_text(NOT_CONVERGED_OTHER)
        (tmp_path / 'bond2').write_text(CONVERGED_OTHER)
        wait_for_bonds(bonding_dir=str(tmp_path), sleeper=self.sleeper)
        assert len(self.sleeper.calls) == TIMEOUT_OTHER
        infos = ' '.join(records(caplog, logging.INFO))
        assert 'Bond bond0 (IEEE 802.3ad' in infos
        assert 'Bond bond2 (fault-tolerance' in infos
        assert 'Bond bond1 (fault-tolerance (active-backup)) converged' not in infos
        errors = records(caplog, logging.ERROR)
        assert len(errors) == 2
        assert errors[0].startswith('Bond bond1 ')
        assert NOT_CONVERGED_OTHER in errors[1]

    def test_bond_file_vanishes_while_polling(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger=LOG_NAME)
        bond = tmp_path / 'bond0'
        bond.write_text(NOT_CONVERGED_OTHER)

        def on_call(count):
            if count == 1:
                bond.unlink()

        sleeper = Sleeper(on_call)
        wait_for_bonds(bonding_dir=str(tmp_path), sleeper=sleeper)
        assert len(sleeper.calls) == TIMEOUT_OTHER
        warnings = records(caplog, logging.WARNING)
        assert len(warnings) == TIMEOUT_OTHER
        assert warnings[0].startswith('Bond bond0: failed to read')
        errors = records(caplog, logging.ERROR)
        assert 'failed to read' in errors[0]
        assert errors[1].startswith('Failed to read {0}:'.format(bond))

    def test_bond_unreadable(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger=LOG_NAME)
        (tmp_path / 'bond0').mkdir()
        (tmp_path / 'bond1').write_text(CONVERGED_OTHER)
        wait_for_bonds(bonding_dir=str(tmp_path), sleeper=self.sleeper)
        assert self.sleeper.calls == []
        warnings = records(caplog, logging.WARNING)
        assert warnings[0].startswith(
            'Skipping bond convergence check for {0}:'.format(tmp_path / 'bond0')
        )
        assert 'Bond bond1 (fault-tolerance' in records(caplog, logging.INFO)[-1]


class TestMain:
    @patch('suse_migration_services.units.wait_bond.wait_for_bonds')
    @patch('suse_migration_services.logger.Logger.setup')
    def test_main(self, mock_Logger_setup, mock_wait_for_bonds):
        try:
            main()
        except SystemExit as exit_status:
            assert exit_status.code == 0
        else:
            raise AssertionError('main() did not call sys.exit')
        mock_Logger_setup.assert_called_once_with()
        mock_wait_for_bonds.assert_called_once_with()

    @patch('suse_migration_services.units.wait_bond.wait_for_bonds')
    @patch('suse_migration_services.logger.Logger.setup')
    def test_main_never_fails(self, mock_Logger_setup, mock_wait_for_bonds, caplog):
        caplog.set_level(logging.DEBUG, logger=LOG_NAME)
        mock_wait_for_bonds.side_effect = Exception('boom')
        try:
            main()
        except SystemExit as exit_status:
            assert exit_status.code == 0
        else:
            raise AssertionError('main() did not call sys.exit')
        assert 'Bond convergence wait failed: boom' in records(caplog, logging.WARNING)

    def test_default_bonding_dir(self):
        assert wait_bond.BONDING_DIR == '/proc/net/bonding'
