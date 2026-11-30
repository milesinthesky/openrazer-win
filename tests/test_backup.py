"""Tests for the one-file backup (export/import, v1.7.6)."""
import json
import os
import tempfile
import unittest

from openrazer_win.backup import (
    BACKUP_FORMAT, MANAGED_FILES, SAFETY_FILE, BackupError, export_backup,
    import_backup, read_backup,
)


class BackupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.out = os.path.join(self.dir, 'out')
        os.makedirs(self.out)

    def tearDown(self):
        self.tmp.cleanup()

    def write_config(self, files):
        for name, content in files.items():
            full = os.path.join(self.dir, name)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, 'w', encoding='utf-8') as handle:
                json.dump(content, handle)

    def test_export_then_import_round_trip(self):
        original = {
            'profiles.json': {'SERIAL1': [{'name': 'FPS', 'saved': '2026-11-29', 'zones': {}}]},
            'appwatch.json': {'enabled': True, 'rules': [{'exe': 'cs2.exe', 'profile': 'FPS'}],
                              'ignored': ['synapse.exe'], 'recent': [{'exe': 'game.exe', 'seen': 'x'}]},
            'settings.json': {'auto_keep_active_profile': False},
            'macros.json': {'SERIAL1': {'MOUSE4': {'keys': ['LEFTCTRL', 'C']}}},
            'studio/settings.json': {'app_rules': [{'exe': 'valheim.exe', 'serial': 'SERIAL1', 'profile': 'Games'}],
                                     'default_profiles': {'SERIAL1': 'Bureau'}, 'auto_switch': True},
        }
        self.write_config(original)
        backup = os.path.join(self.out, 'backup.json')
        result = export_backup(backup, self.dir)
        self.assertEqual(result['files'], sorted(original))
        payload = read_backup(backup)
        self.assertEqual(payload['format'], BACKUP_FORMAT)
        self.assertEqual(payload['files'], original)
        # Wipe the folder, then restore.
        for name in original:
            os.unlink(os.path.join(self.dir, name))
        restored = import_backup(backup, self.dir)
        self.assertEqual(sorted(restored['files']), sorted(original))
        for name, content in original.items():
            with open(os.path.join(self.dir, name), encoding='utf-8') as handle:
                self.assertEqual(json.load(handle), content)

    def test_export_skips_missing_files(self):
        self.write_config({'settings.json': {'auto_keep_active_profile': True}})
        backup = os.path.join(self.out, 'backup.json')
        result = export_backup(backup, self.dir)
        self.assertEqual(result['files'], ['settings.json'])
        self.assertEqual(read_backup(backup)['files'], {'settings.json': {'auto_keep_active_profile': True}})

    def test_import_keeps_safety_copy_of_what_was_there(self):
        self.write_config({'settings.json': {'auto_keep_active_profile': True}})
        backup = os.path.join(self.out, 'backup.json')
        export_backup(backup, self.dir)
        with open(os.path.join(self.dir, 'settings.json'), 'w', encoding='utf-8') as handle:
            json.dump({'auto_keep_active_profile': False}, handle)
        import_backup(backup, self.dir)
        # The file was restored...
        with open(os.path.join(self.dir, 'settings.json'), encoding='utf-8') as handle:
            self.assertEqual(json.load(handle), {'auto_keep_active_profile': True})
        # ...and the previous content is in the safety file.
        safety = read_backup(os.path.join(self.dir, SAFETY_FILE))
        self.assertEqual(safety['files']['settings.json'], {'auto_keep_active_profile': False})

    def test_import_into_empty_folder_writes_without_safety_file(self):
        empty = os.path.join(self.dir, 'empty')
        backup = os.path.join(self.out, 'backup.json')
        self.write_config({'profiles.json': {'S': []}})
        export_backup(backup, self.dir)
        import_backup(backup, empty)
        self.assertTrue(os.path.isfile(os.path.join(empty, 'profiles.json')))
        self.assertFalse(os.path.exists(os.path.join(empty, SAFETY_FILE)))

    def test_read_backup_rejects_non_backups(self):
        bad = os.path.join(self.out, 'bad.json')
        with open(bad, 'w', encoding='utf-8') as handle:
            handle.write('{"hello": "world"}')
        with self.assertRaises(BackupError):
            read_backup(bad)
        with self.assertRaises(BackupError):
            read_backup(os.path.join(self.out, 'missing.json'))
        with open(bad, 'w', encoding='utf-8') as handle:
            handle.write('{nope')
        with self.assertRaises(BackupError):
            read_backup(bad)

    def test_read_backup_rejects_unknown_files_and_newer_format(self):
        backup = os.path.join(self.out, 'backup.json')
        with open(backup, 'w', encoding='utf-8') as handle:
            json.dump({'format': BACKUP_FORMAT, 'format_version': 1,
                       'files': {'daemon.log': 'x'}}, handle)
        with self.assertRaises(BackupError):
            read_backup(backup)
        with open(backup, 'w', encoding='utf-8') as handle:
            json.dump({'format': BACKUP_FORMAT, 'format_version': 99,
                       'files': {'settings.json': {}}}, handle)
        with self.assertRaises(BackupError):
            read_backup(backup)
        with self.assertRaises(BackupError):
            import_backup(backup, self.dir)

    def test_import_only_writes_managed_files(self):
        backup = os.path.join(self.out, 'backup.json')
        with open(backup, 'w', encoding='utf-8') as handle:
            json.dump({'format': BACKUP_FORMAT, 'format_version': 1,
                       'files': {'settings.json': {'auto_keep_active_profile': False}}}, handle)
        import_backup(backup, self.dir)
        self.assertFalse(os.path.exists(os.path.join(self.dir, 'profiles.json')))
        with open(os.path.join(self.dir, 'settings.json'), encoding='utf-8') as handle:
            self.assertEqual(json.load(handle), {'auto_keep_active_profile': False})

    def test_managed_files_cover_the_daemon_state(self):
        for name in ('profiles.json', 'appwatch.json', 'settings.json', 'persistence.json',
                     'macros.json', 'snaptap.json', 'integrations.json', 'studio/settings.json'):
            self.assertIn(name, MANAGED_FILES)


# -- through the daemon's RPC layer ------------------------------------------


def test_daemon_backup_rpc_round_trip(tmp_path):
    import pytest
    from openrazer_win.daemon.protocol import RpcError

    from .test_live_profiles import MOUSE, by_pid, make_service
    service = make_service(tmp_path)
    service.start()
    try:
        serial = by_pid(service, MOUSE).serial
        service.rpc_profile_save(serial, 'Gaming')
        service.rpc_settings_set(auto_keep_active_profile=False)
        backup = str(tmp_path / 'out' / 'backup.json')
        result = service.rpc_backup_export(backup)
        assert 'profiles.json' in result['files']
        assert 'settings.json' in result['files']
        # Change the live state, then bring the backup back.
        service.rpc_settings_set(auto_keep_active_profile=True)
        service.rpc_profile_delete(serial, 'Gaming')
        assert service.rpc_profile_list(serial) == []
        imported = service.rpc_backup_import(backup)
        assert 'profiles.json' in imported['files']
        assert [p['name'] for p in service.rpc_profile_list(serial)] == ['Gaming']
        assert service.rpc_settings_get() == {'auto_keep_active_profile': False}
        assert os.path.isfile(tmp_path / SAFETY_FILE)
        with pytest.raises(RpcError):
            service.rpc_backup_import(str(tmp_path / 'not-a-backup.json'))
        with pytest.raises(RpcError):
            service.rpc_backup_export('')
    finally:
        service.stop()


def test_daemon_appwatch_prompt_rpc(tmp_path):
    import time

    import pytest

    from openrazer_win.appwatch import AppWatchConfig, AppWatcher
    from openrazer_win.daemon.protocol import RpcError

    from .test_live_profiles import MOUSE, by_pid, make_service
    service = make_service(tmp_path)
    service.start()
    try:
        serial = by_pid(service, MOUSE).serial
        path = str(tmp_path / 'appwatch.json')
        AppWatchConfig({'enabled': True, 'debounce_s': 0.05, 'rules': []}).save(path)
        service.appwatch = AppWatcher(service, path=path, foreground=lambda: 'game.exe',
                                      now=time.monotonic, sleep=lambda _s: None,
                                      fullscreen=lambda: True, process_path=lambda: '')
        service.appwatch.tick()
        time.sleep(0.3)
        service.appwatch.tick()
        info = service.rpc_appwatch_pending()
        assert info['pending']['exe'] == 'game.exe'
        assert info['prompt_unknown'] is True
        assert [e['exe'] for e in info['recent']] == ['game.exe']
        service.rpc_profile_save(serial, 'Gaming')
        service.rpc_appwatch_resolve('game.exe', 'assign', profile='Gaming', device=serial)
        after = service.rpc_appwatch_pending()
        assert after['pending'] is None
        assert after['recent'] == []
        assert AppWatchConfig.load(path).rule_for('game.exe', serial, '')['profile'] == 'Gaming'
        with pytest.raises(RpcError):
            service.rpc_appwatch_resolve('game.exe', 'nope')
        with pytest.raises(RpcError):
            service.rpc_appwatch_set_prompt('yes')
        assert service.rpc_appwatch_set_prompt(False) == {'prompt_unknown': False}
        assert AppWatchConfig.load(path).prompt_unknown is False
        assert service.rpc_appwatch_set_enabled(False) == {'enabled': False}
        assert AppWatchConfig.load(path).enabled is False
        with pytest.raises(RpcError):
            service.rpc_appwatch_set_enabled('yes')
        service.rpc_appwatch_set_default('Bureau', serial)
        assert AppWatchConfig.load(path).default_profiles[serial] == 'Bureau'
        service.rpc_appwatch_set_default(None, serial)
        assert serial not in AppWatchConfig.load(path).default_profiles
    finally:
        service.stop()


if __name__ == '__main__':
    unittest.main()
