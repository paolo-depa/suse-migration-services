import logging
from unittest.mock import patch, Mock, MagicMock, call

import requests
from pytest import raises

from suse_migration_services import network_check
from suse_migration_services.defaults import Defaults
from suse_migration_services.network_check import (
    DEFAULT_REGISTRATION_SERVER,
    NetworkNotReadyError,
    get_registration_server_url,
    probe,
    wait_for_network,
)

LOG_NAME = Defaults.get_migration_log_name()


class TestGetRegistrationServerUrl(object):
    def test_file_missing(self, tmp_path):
        missing = tmp_path / 'SUSEConnect'
        assert get_registration_server_url(str(missing)) == DEFAULT_REGISTRATION_SERVER

    def test_file_with_url(self, tmp_path):
        config = tmp_path / 'SUSEConnect'
        config.write_text('url: https://rmt.example.com\n')
        assert get_registration_server_url(str(config)) == 'https://rmt.example.com'

    def test_empty_file(self, tmp_path):
        config = tmp_path / 'SUSEConnect'
        config.write_text('')
        assert get_registration_server_url(str(config)) == DEFAULT_REGISTRATION_SERVER

    def test_file_without_url_key(self, tmp_path):
        config = tmp_path / 'SUSEConnect'
        config.write_text('insecure: false\n')
        assert get_registration_server_url(str(config)) == DEFAULT_REGISTRATION_SERVER

    @patch('suse_migration_services.network_check.yaml.safe_load')
    def test_load_exception(self, mock_safe_load, tmp_path, caplog):
        config = tmp_path / 'SUSEConnect'
        config.write_text('url: https://rmt.example.com\n')
        mock_safe_load.side_effect = Exception('broken')
        with caplog.at_level(logging.WARNING, logger=LOG_NAME):
            assert get_registration_server_url(str(config)) == DEFAULT_REGISTRATION_SERVER
        assert 'Loading {0} failed: Exception: broken'.format(config) in caplog.text


class TestProbe(object):
    @patch('suse_migration_services.network_check.requests.get')
    def test_probe_answered(self, mock_get):
        mock_get.return_value = Mock(status_code=404)
        assert probe('https://scc.suse.com') is True
        mock_get.assert_called_once_with(
            'https://scc.suse.com', timeout=network_check.PROBE_TIMEOUT
        )

    @patch('suse_migration_services.network_check.requests.get')
    def test_probe_connection_error(self, mock_get):
        mock_get.side_effect = requests.exceptions.ConnectionError('curl(7)')
        assert probe('https://scc.suse.com', timeout=1) is False
        mock_get.assert_called_once_with('https://scc.suse.com', timeout=1)


class TestWaitForNetwork(object):
    def setup_method(self, method):
        self.sleeps = []

    def sleeper(self, seconds):
        self.sleeps.append(seconds)

    @patch('suse_migration_services.network_check.get_registration_server_url')
    def test_reachable_immediately(self, mock_get_url, caplog):
        mock_get_url.return_value = 'https://scc.suse.com'
        probe_fn = Mock(return_value=True)
        with caplog.at_level(logging.INFO, logger=LOG_NAME):
            wait_for_network(sleeper=self.sleeper, probe_fn=probe_fn)
        mock_get_url.assert_called_once_with(network_check.DEFAULT_SUSECONNECT)
        probe_fn.assert_called_once_with('https://scc.suse.com')
        assert self.sleeps == []
        assert 'Waiting up to 120s for network (probing https://scc.suse.com)' in caplog.text
        assert 'Network reachable after 0s (probed https://scc.suse.com)' in caplog.text

    def test_reachable_after_polling(self, tmp_path, caplog):
        config = tmp_path / 'SUSEConnect'
        config.write_text('url: https://rmt.example.com\n')
        probe_fn = Mock(side_effect=[False, False, True])
        with caplog.at_level(logging.INFO, logger=LOG_NAME):
            wait_for_network(
                cap=20,
                interval=5,
                sleeper=self.sleeper,
                suseconnect_path=str(config),
                probe_fn=probe_fn,
            )
        assert probe_fn.call_args_list == [call('https://rmt.example.com')] * 3
        assert self.sleeps == [5, 5]
        assert 'Network reachable after 10s (probed https://rmt.example.com)' in caplog.text

    @patch('suse_migration_services.network_check.probe')
    @patch('suse_migration_services.network_check.get_registration_server_url')
    def test_not_reachable_raises(self, mock_get_url, mock_probe):
        mock_get_url.return_value = 'https://scc.suse.com'
        mock_probe.return_value = False
        with raises(NetworkNotReadyError) as issue:
            wait_for_network(cap=10, interval=5, sleeper=self.sleeper)
        assert 'Network not ready after 10s; probed https://scc.suse.com' in str(issue.value)
        assert mock_probe.call_count == 3
        assert self.sleeps == [5, 5]


class TestMigrateCallSite(object):
    @patch('suse_migration_services.units.migrate.MigrateSystem.duplicate_solver_test_case_data')
    @patch('suse_migration_services.units.migrate.MigrateSystem.is_single_rpmtrans_requested')
    @patch('suse_migration_services.logger.Logger.setup')
    @patch('suse_migration_services.units.migrate.Zypper.run')
    @patch('suse_migration_services.units.migrate.MigrationConfig')
    @patch('suse_migration_services.units.migrate.wait_for_network')
    def test_perform_waits_for_network_before_zypper(
        self,
        mock_wait_for_network,
        mock_MigrationConfig,
        mock_Zypper_run,
        mock_logger_setup,
        mock_is_single_rpmtrans_requested,
        mock_duplicate_solver_test_case_data,
    ):
        from suse_migration_services.units.migrate import MigrateSystem

        order = Mock()
        order.attach_mock(mock_wait_for_network, 'wait_for_network')
        order.attach_mock(mock_Zypper_run, 'zypper_run')
        migration_config = Mock()
        migration_config.get_preserve_info.return_value = None
        migration_config.is_zypper_migration_plugin_requested.return_value = False
        migration_config.get_zypper_migrate_args.return_value = []
        mock_MigrationConfig.return_value = migration_config
        mock_is_single_rpmtrans_requested.return_value = '0'
        with patch('builtins.open', create=True) as mock_open:
            mock_open.return_value = MagicMock()
            MigrateSystem().perform()
        mock_wait_for_network.assert_called_once_with()
        names = [entry[0] for entry in order.mock_calls]
        assert names.index('wait_for_network') < names.index('zypper_run')

    @patch('suse_migration_services.units.migrate.MigrateSystem.duplicate_solver_test_case_data')
    @patch('suse_migration_services.units.migrate.MigrateSystem.is_single_rpmtrans_requested')
    @patch('suse_migration_services.logger.Logger.setup')
    @patch('suse_migration_services.units.migrate.Zypper.run')
    @patch('suse_migration_services.units.migrate.MigrationConfig')
    @patch('suse_migration_services.units.migrate.wait_for_network')
    def test_perform_network_not_ready_fails_migration(
        self,
        mock_wait_for_network,
        mock_MigrationConfig,
        mock_Zypper_run,
        mock_logger_setup,
        mock_is_single_rpmtrans_requested,
        mock_duplicate_solver_test_case_data,
    ):
        from suse_migration_services.exceptions import DistMigrationZypperException
        from suse_migration_services.units.migrate import MigrateSystem

        mock_wait_for_network.side_effect = NetworkNotReadyError('Network not ready after 120s')
        migration_config = Mock()
        migration_config.get_preserve_info.return_value = None
        mock_MigrationConfig.return_value = migration_config
        mock_is_single_rpmtrans_requested.return_value = '0'
        with patch('builtins.open', create=True) as mock_open:
            mock_open.return_value = MagicMock()
            with raises(DistMigrationZypperException) as issue:
                MigrateSystem().perform()
        assert 'Network not ready after 120s' in str(issue.value)
        assert not mock_Zypper_run.called
