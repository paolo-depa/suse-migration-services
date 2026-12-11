# Copyright (c) 2026 SUSE Linux LLC.  All rights reserved.
#
# This file is part of suse-migration-services.
#
# suse-migration-services is free software: you can redistribute it and/or
# modify it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# suse-migration-services is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with suse-migration-services. If not, see <http://www.gnu.org/licenses/>
#
import glob
import logging
import os
import re
import sys
import time

# project
from suse_migration_services.defaults import Defaults
from suse_migration_services.logger import Logger

log = logging.getLogger(Defaults.get_migration_log_name())

BONDING_DIR = '/proc/net/bonding'

# LACP port state bits, see kernel include/uapi/linux/if_bonding.h
AD_IN_SYNC = 0x8  # 1 << 3
AD_COLLECTING = 0x10  # 1 << 4
AD_DISTRIBUTING = 0x20  # 1 << 5
AD_DEFAULTED = 0x40  # 1 << 6
AD_EXPIRED = 0x80  # 1 << 7

AD_CONVERGED_MASK = AD_IN_SYNC | AD_COLLECTING | AD_DISTRIBUTING
AD_FAILED_MASK = AD_DEFAULTED | AD_EXPIRED

TIMEOUT_8023AD = 120
TIMEOUT_OTHER = 30
POLL_INTERVAL = 1

ZERO_MAC = '00:00:00:00:00:00'

_PORT_STATE_HEX = re.compile(r'\((0x[0-9a-fA-F]+)\)')


def is_lacp_converged(port_state):
    """
    Return True if the given LACP partner port state indicates
    a synchronized, collecting and distributing port which is
    neither defaulted nor expired
    """
    return (port_state & AD_CONVERGED_MASK) == AD_CONVERGED_MASK and (
        port_state & AD_FAILED_MASK
    ) == 0


def parse_port_state(value):
    """
    Parse the value of a 'port state:' line. Supports both the
    plain integer form (e.g '63') and the descriptive form with a
    trailing hex value (e.g 'collecting, distributing, in_sync (0x3f)').
    Returns None if the value can not be parsed
    """
    value = value.strip()
    match = _PORT_STATE_HEX.search(value)
    try:
        if match:
            return int(match.group(1), 16)
        return int(value)
    except ValueError:
        return None


def is_8023ad_mode(bond_file_text):
    """
    Return True if the bond file content describes an 802.3ad bond
    """
    for line in bond_file_text.splitlines():
        if line.strip().startswith('Bonding Mode:'):
            return '802.3ad' in line
    return False


def parse_bond(bond_file_text):
    """
    Parse the content of /proc/net/bonding/<bond> into a dict:

    {
        'mode': str,
        'is_8023ad': bool,
        'partner_mac': str or None,  # from Active Aggregator Info
        'slaves': [
            {
                'name': str,
                'mii_up': bool,
                'partner_port_state': int or None
            }
        ]
    }
    """
    result = {
        'mode': '',
        'is_8023ad': False,
        'partner_mac': None,
        'slaves': [],
    }
    section = None
    slave = None
    for raw_line in bond_file_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        key, sep, value = line.partition(':')
        key = key.strip().lower()
        value = value.strip()
        if key == 'bonding mode':
            result['mode'] = value
            result['is_8023ad'] = '802.3ad' in value
        elif key == 'active aggregator info':
            section = 'aggregator'
        elif key == 'slave interface':
            slave = {
                'name': value,
                'mii_up': False,
                'partner_port_state': None,
            }
            result['slaves'].append(slave)
            section = 'slave'
        elif line.lower().startswith('details actor lacp pdu'):
            section = 'actor'
        elif line.lower().startswith('details partner lacp pdu'):
            section = 'partner'
        elif not sep:
            continue
        elif key == 'partner mac address' and section == 'aggregator':
            result['partner_mac'] = value.lower()
        elif key == 'mii status' and slave is not None and section == 'slave':
            slave['mii_up'] = value.lower() == 'up'
        elif key == 'port state' and slave is not None and section == 'partner':
            slave['partner_port_state'] = parse_port_state(value)
    return result


def _slave_summary(slaves):
    return ', '.join(
        '{0}({1})'.format(s['name'], 'up' if s['mii_up'] else 'down') for s in slaves
    ) or 'none'


def bond_converged(mode_is_8023ad, bond_file_text):
    """
    Evaluate whether the bond described by bond_file_text has
    converged. Returns a tuple (converged, reason)

    802.3ad: the active aggregator must have a non zero partner MAC
    address and every slave which is MII up must report a converged
    LACP partner port state (at least one such slave is required).
    On old kernels which do not provide the per slave LACP details
    the check falls back to: non zero partner MAC address and at
    least one slave with MII status up.

    Other modes: at least one slave with MII status up
    """
    info = parse_bond(bond_file_text)
    slaves = info['slaves']
    up_slaves = [s for s in slaves if s['mii_up']]
    if not mode_is_8023ad:
        if up_slaves:
            return (True, 'slaves: {0}'.format(_slave_summary(slaves)))
        return (False, 'no slave with MII status up, slaves: {0}'.format(_slave_summary(slaves)))

    partner_mac = info['partner_mac']
    if not partner_mac or partner_mac == ZERO_MAC:
        return (False, 'no LACP partner on active aggregator (Partner Mac Address: {0})'.format(
            partner_mac or 'missing'
        ))
    if not up_slaves:
        return (False, 'no slave with MII status up, slaves: {0}'.format(_slave_summary(slaves)))

    has_lacp_details = any(s['partner_port_state'] is not None for s in slaves)
    if not has_lacp_details:
        return (True, 'partner {0}, slaves: {1} (no per slave LACP details)'.format(
            partner_mac, _slave_summary(slaves)
        ))

    not_converged = []
    for s in up_slaves:
        state = s['partner_port_state']
        if state is None or not is_lacp_converged(state):
            not_converged.append('{0}(port state: {1})'.format(
                s['name'], 'unknown' if state is None else hex(state)
            ))
    if not_converged:
        return (False, 'LACP not converged on: {0}'.format(', '.join(not_converged)))
    return (True, 'partner {0}, slaves: {1}'.format(partner_mac, _slave_summary(slaves)))


def _read(path):
    with open(path) as handle:
        return handle.read()


def _wait_for_bond(bond_path, sleeper):
    bond_name = os.path.basename(bond_path)
    text = _read(bond_path)
    mode_is_8023ad = is_8023ad_mode(text)
    timeout = TIMEOUT_8023AD if mode_is_8023ad else TIMEOUT_OTHER
    mode = parse_bond(text)['mode'] or 'unknown'
    log.info('Waiting up to {0}s for bond {1} ({2}) to converge'.format(
        timeout, bond_name, mode
    ))
    elapsed = 0
    reason = ''
    while True:
        try:
            text = _read(bond_path)
            converged, reason = bond_converged(mode_is_8023ad, text)
        except Exception as issue:
            converged = False
            reason = 'failed to read {0}: {1}'.format(bond_path, issue)
            log.warning('Bond {0}: {1}'.format(bond_name, reason))
        if converged:
            log.info('Bond {0} ({1}) converged after {2}s: {3}'.format(
                bond_name, mode, elapsed, reason
            ))
            down_slaves = [s['name'] for s in parse_bond(text)['slaves'] if not s['mii_up']]
            if down_slaves:
                log.warning('Bond {0} is degraded, slaves down: {1}'.format(
                    bond_name, ', '.join(down_slaves)
                ))
            return
        if elapsed >= timeout:
            break
        sleeper(POLL_INTERVAL)
        elapsed += POLL_INTERVAL
    log.error('Bond {0} ({1}) did not converge within {2}s: {3}'.format(
        bond_name, mode, timeout, reason
    ))
    try:
        log.error('Content of {0}:\n{1}'.format(bond_path, _read(bond_path)))
    except Exception as issue:
        log.error('Failed to read {0}: {1}'.format(bond_path, issue))


def wait_for_bonds(bonding_dir=BONDING_DIR, sleeper=time.sleep):
    """
    Wait (bounded) for all bond devices to converge. Never raises,
    problems are only logged.
    """
    try:
        bond_paths = sorted(glob.glob(os.path.join(bonding_dir, '*')))
    except Exception as issue:
        log.warning('Failed to list bond interfaces: {0}'.format(issue))
        return
    if not bond_paths:
        log.info('No bond interfaces found, skipping bond convergence wait.')
        return
    for bond_path in bond_paths:
        try:
            _wait_for_bond(bond_path, sleeper)
        except Exception as issue:
            log.warning('Skipping bond convergence check for {0}: {1}'.format(
                bond_path, issue
            ))


def main():
    """
    DistMigration wait for bond convergence

    Wait until all bonding interfaces have converged (e.g LACP
    negotiation with the switch partner completed) before the
    migration proceeds. A timeout is logged but not fatal.
    """
    try:
        Logger.setup()
        wait_for_bonds()
    except Exception as issue:
        log.warning('Bond convergence wait failed: {0}'.format(issue))
    sys.exit(0)
