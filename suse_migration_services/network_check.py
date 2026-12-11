# Copyright (c) 2018 SUSE Linux LLC.  All rights reserved.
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
import logging
import os
import time

import requests
import yaml

# project
from suse_migration_services.defaults import Defaults

DEFAULT_REGISTRATION_SERVER = 'https://scc.suse.com'
DEFAULT_SUSECONNECT = '/etc/SUSEConnect'
NETWORK_CAP = 120  # seconds
NETWORK_POLL_INTERVAL = 5  # seconds
PROBE_TIMEOUT = 5  # seconds, per-probe

log = logging.getLogger(Defaults.get_migration_log_name())


class NetworkNotReadyError(Exception):
    """
    Raised if the network did not become reachable within the cap
    """


def get_registration_server_url(suseconnect_path=DEFAULT_SUSECONNECT):
    """
    Return the registration server url from the SUSEConnect config,
    or the default SCC url if it is missing, empty or unreadable
    """
    if os.path.isfile(suseconnect_path):
        try:
            with open(suseconnect_path, 'r') as config:
                scc_data = yaml.safe_load(config) or {}
            url = scc_data.get('url')
            if url:
                return url
        except Exception as issue:
            log.warning(
                'Loading {0} failed: {1}: {2}'.format(suseconnect_path, type(issue).__name__, issue)
            )
    return DEFAULT_REGISTRATION_SERVER


def probe(url, timeout=PROBE_TIMEOUT):
    """
    Return True if any server answered at url, False on a
    connection-level failure
    """
    try:
        requests.get(url, timeout=timeout)
        return True
    except requests.exceptions.RequestException:
        return False


def wait_for_network(
    cap=NETWORK_CAP,
    interval=NETWORK_POLL_INTERVAL,
    sleeper=time.sleep,
    suseconnect_path=DEFAULT_SUSECONNECT,
    probe_fn=None,
):
    """
    Poll the registration server until it answers or cap is reached

    :raises NetworkNotReadyError: if no answer within cap seconds
    """
    url = get_registration_server_url(suseconnect_path)
    check = probe_fn or probe
    log.info('Waiting up to {0}s for network (probing {1})'.format(cap, url))
    elapsed = 0
    while True:
        if check(url):
            log.info('Network reachable after {0}s (probed {1})'.format(elapsed, url))
            return
        if elapsed >= cap:
            raise NetworkNotReadyError('Network not ready after {0}s; probed {1}'.format(cap, url))
        sleeper(interval)
        elapsed += interval
