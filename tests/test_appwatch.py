"""Tests for the daemon-side appwatch (per-app profile switching, v1.7.1)."""
import os
import tempfile
import unittest
from types import SimpleNamespace

from openrazer_win.appwatch import AppWatchConfig, AppWatcher, normalize_exe


class NormalizeExeTest(unittest.TestCase):
    def test_cases(self):
        self.assertEqual(normalize_exe('CS2'), 'cs2.exe')
        self.assertEqual(normalize_exe(r'C:\Games\cs2.exe'), 'cs2.exe')
        self.assertEqual(normalize_exe('Cyberpunk2077.EXE'), 'cyberpunk2077.exe')
        self.assertEqual(normalize_exe(None), '')
        self.assertEqual(normalize_exe(''), '')


class ConfigTest(unittest.TestCase):
    def test_defaults_and_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'appwatch.json')
            cfg = AppWatchConfig()
            self.assertFalse(cfg.enabled)
            cfg.enabled = True
            cfg.rules.append({'exe': 'cs2.exe', 'profile': 'FPS', 'device': None})
            cfg.default_profiles['00c3'] = 'Bureau'
            cfg.save(path)
            loaded = AppWatchConfig.load(path)
            self.assertTrue(loaded.enabled)
            self.assertEqual(loaded.rules[0]['profile'], 'FPS')
            self.assertEqual(loaded.default_profiles['00c3'], 'Bureau')

    def test_missing_and_broken_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = AppWatchConfig.load(os.path.join(tmp, 'nope.json'))
            self.assertFalse(missing.enabled)
            bad = os.path.join(tmp, 'bad.json')
            with open(bad, 'w') as handle:
                handle.write('{nope')
            self.assertFalse(AppWatchConfig.load(bad).enabled)

    def test_rule_for(self):
        cfg = AppWatchConfig({'rules': [
            {'exe': 'cs2.exe', 'profile': 'FPS', 'device': None},
            {'exe': 'game.exe', 'profile': 'RPG', 'device': '00c3'},
        ]})
        rule = cfg.rule_for('CS2.EXE', 'UNKNOWN_153200C3_0000', 'Razer DeathAdder V3 Pro')
        self.assertEqual(rule['profile'], 'FPS')
        rule = cfg.rule_for('game.exe', 'UNKNOWN_153200C3_0000', 'Razer DeathAdder V3 Pro')
        self.assertEqual(rule['profile'], 'RPG')
        self.assertIsNone(cfg.rule_for('game.exe', 'OTHER_SERIAL', 'Other Mouse'))
        self.assertIsNone(cfg.rule_for('unknown.exe', 'X', 'Y'))
        self.assertIsNone(cfg.rule_for(None, 'X', 'Y'))

    def test_default_for_matches_serial_or_name(self):
        cfg = AppWatchConfig({'default_profiles': {'00c3': 'Bureau', 'deathadder': 'Home'}})
        self.assertEqual(cfg.default_for('UNKNOWN_153200C3_0000', 'Razer DeathAdder V3 Pro'), 'Bureau')
        self.assertEqual(cfg.default_for('OTHER', 'Razer DeathAdder V3 Pro'), 'Home')
        self.assertIsNone(cfg.default_for('OTHER', 'Other'))


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def advance(self, dt):
        self.t += dt


class FakeService:
    def __init__(self, serials=(('UNKNOWN_153200C3_0000', 'Razer DeathAdder V3 Pro'),), fail=False,
                 product_id=0x00C3):
        self.manager = SimpleNamespace(
            devices=[SimpleNamespace(serial=s, name=n, product_id=product_id) for s, n in serials])
        self.applied = []
        self.fail = fail

    def rpc_profile_load(self, serial, name):
        if self.fail:
            raise RuntimeError('device gone')
        self.applied.append((serial, name))
        return {'name': name}


class SequenceForeground:
    def __init__(self, exes):
        self.exes = list(exes)
        self.i = 0

    def __call__(self):
        value = self.exes[min(self.i, len(self.exes) - 1)]
        self.i += 1
        return value


def make_watcher(tmp, rules, enabled=True, fail=False, foreground=None):
    path = os.path.join(tmp, 'appwatch.json')
    cfg = AppWatchConfig({'enabled': enabled, 'debounce_s': 2.5, 'rules': rules,
                          'default_profiles': {'00c3': 'Bureau'}})
    cfg.save(path)
    clock = FakeClock()
    service = FakeService(fail=fail)
    watcher = AppWatcher(service, path=path,
                         foreground=foreground or SequenceForeground(['explorer.exe']),
                         now=clock.now, sleep=lambda _s: None)
    return watcher, service, clock, path


class WatcherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_disabled_does_nothing(self):
        watcher, service, clock, _ = make_watcher(
            self.tmp.name, [{'exe': 'cs2.exe', 'profile': 'FPS'}], enabled=False,
            foreground=SequenceForeground(['cs2.exe'] * 5))
        for _ in range(5):
            watcher.tick()
            clock.advance(2.0)
        self.assertEqual(service.applied, [])

    def test_applies_after_debounce(self):
        watcher, service, clock, _ = make_watcher(
            self.tmp.name, [{'exe': 'cs2.exe', 'profile': 'FPS'}],
            foreground=SequenceForeground(['cs2.exe'] * 5))
        watcher.tick()
        clock.advance(1.0)
        watcher.tick()
        self.assertEqual(service.applied, [])
        clock.advance(1.6)
        watcher.tick()
        self.assertEqual(service.applied, [('UNKNOWN_153200C3_0000', 'FPS')])

    def test_debounce_resets_on_change(self):
        watcher, service, clock, _ = make_watcher(
            self.tmp.name,
            [{'exe': 'a.exe', 'profile': 'PA'}, {'exe': 'b.exe', 'profile': 'PB'}],
            foreground=SequenceForeground(['a.exe', 'b.exe', 'a.exe', 'a.exe']))
        watcher.tick()
        clock.advance(1.0)
        watcher.tick()
        clock.advance(1.0)
        watcher.tick()
        self.assertEqual(service.applied, [])
        clock.advance(2.6)
        watcher.tick()
        self.assertEqual(service.applied, [('UNKNOWN_153200C3_0000', 'PA')])

    def test_same_profile_not_reapplied(self):
        watcher, service, clock, _ = make_watcher(
            self.tmp.name, [{'exe': 'cs2.exe', 'profile': 'FPS'}],
            foreground=SequenceForeground(['cs2.exe'] * 6))
        for _ in range(6):
            watcher.tick()
            clock.advance(2.0)
        self.assertEqual(service.applied, [('UNKNOWN_153200C3_0000', 'FPS')])

    def test_default_when_leaving_ruled_app(self):
        watcher, service, clock, _ = make_watcher(
            self.tmp.name, [{'exe': 'cs2.exe', 'profile': 'FPS'}],
            foreground=SequenceForeground(['cs2.exe'] * 3 + ['explorer.exe'] * 3))
        for _ in range(3):
            watcher.tick()
            clock.advance(2.0)
        self.assertEqual(service.applied, [('UNKNOWN_153200C3_0000', 'FPS')])
        for _ in range(3):
            watcher.tick()
            clock.advance(2.0)
        self.assertEqual(service.applied[-1], ('UNKNOWN_153200C3_0000', 'Bureau'))

    def test_failed_apply_retried(self):
        watcher, service, clock, _ = make_watcher(
            self.tmp.name, [{'exe': 'cs2.exe', 'profile': 'FPS'}], fail=True,
            foreground=SequenceForeground(['cs2.exe'] * 4))
        for _ in range(2):
            watcher.tick()
            clock.advance(2.0)
        self.assertEqual(service.applied, [])
        service.fail = False
        for _ in range(2):
            watcher.tick()
            clock.advance(2.0)
        self.assertEqual(service.applied, [('UNKNOWN_153200C3_0000', 'FPS')])

    def test_rule_scoped_to_other_device_not_applied(self):
        watcher, service, clock, _ = make_watcher(
            self.tmp.name, [{'exe': 'cs2.exe', 'profile': 'FPS', 'device': '0x9999'}],
            foreground=SequenceForeground(['cs2.exe'] * 4))
        for _ in range(4):
            watcher.tick()
            clock.advance(2.0)
        self.assertEqual(service.applied, [])

    def test_config_reload_on_change(self):
        watcher, service, clock, path = make_watcher(
            self.tmp.name, [], enabled=True,
            foreground=SequenceForeground(['cs2.exe'] * 4))
        for _ in range(2):
            watcher.tick()
            clock.advance(2.0)
        self.assertEqual(service.applied, [])
        cfg = AppWatchConfig.load(path)
        cfg.rules.append({'exe': 'cs2.exe', 'profile': 'FPS'})
        cfg.save(path)
        os.utime(path, (clock.t + 10, clock.t + 10))
        watcher.tick()
        clock.advance(2.0)
        watcher.tick()
        self.assertEqual(service.applied, [('UNKNOWN_153200C3_0000', 'FPS')])


class PromptConfigTest(unittest.TestCase):
    def test_prompt_unknown_defaults_on_and_round_trips(self):
        self.assertTrue(AppWatchConfig().prompt_unknown)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'appwatch.json')
            cfg = AppWatchConfig({'prompt_unknown': False, 'ignored': ['CS2.exe', '']})
            cfg.save(path)
            loaded = AppWatchConfig.load(path)
            self.assertFalse(loaded.prompt_unknown)
            self.assertEqual(loaded.ignored, ['cs2.exe'])
            self.assertTrue(loaded.is_ignored('cs2.EXE'))
            loaded.unignore('cs2.exe')
            self.assertFalse(loaded.is_ignored('cs2.exe'))
            loaded.ignore('Game.exe')
            self.assertTrue(loaded.is_ignored('GAME.EXE'))


def make_prompt_watcher(tmp, rules=(), foreground=None, enabled=True, extra=None, serials=None,
                        fullscreen=lambda: True, process_path=lambda: ''):
    path = os.path.join(tmp, 'appwatch.json')
    data = {'enabled': enabled, 'debounce_s': 1.5, 'rules': [dict(r) for r in rules],
            'default_profiles': {'00c3': 'Bureau'}}
    data.update(extra or {})
    AppWatchConfig(data).save(path)
    clock = FakeClock()
    if serials is None:
        serials = (('UNKNOWN_153200C3_0000', 'Razer DeathAdder V3 Pro'),)
    service = FakeService(serials=serials)
    watcher = AppWatcher(service, path=path,
                         foreground=foreground or SequenceForeground(['game.exe'] * 6),
                         now=clock.now, sleep=lambda _s: None,
                         fullscreen=fullscreen, process_path=process_path)
    return watcher, service, clock, path


def tick_n(watcher, clock, n):
    for _ in range(n):
        watcher.tick()
        clock.advance(2.0)


class PromptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_unknown_exe_sets_pending_once(self):
        watcher, service, clock, _ = make_prompt_watcher(self.tmp.name)
        tick_n(watcher, clock, 3)
        pending = watcher.pending()
        self.assertIsNotNone(pending)
        self.assertEqual(pending['exe'], 'game.exe')
        seq = pending['seq']
        tick_n(watcher, clock, 3)
        self.assertEqual(watcher.pending()['seq'], seq)
        # Another unknown app asks again.
        watcher._foreground = SequenceForeground(['other.exe'] * 4)
        tick_n(watcher, clock, 3)
        self.assertEqual(watcher.pending()['exe'], 'other.exe')
        self.assertNotEqual(watcher.pending()['seq'], seq)

    def test_known_exe_does_not_prompt(self):
        watcher, service, clock, _ = make_prompt_watcher(
            self.tmp.name, rules=[{'exe': 'game.exe', 'profile': 'FPS'}],
            foreground=SequenceForeground(['game.exe'] * 4))
        tick_n(watcher, clock, 4)
        self.assertIsNone(watcher.pending())

    def test_system_exe_never_prompts(self):
        watcher, service, clock, _ = make_prompt_watcher(
            self.tmp.name, foreground=SequenceForeground(['explorer.exe'] * 4))
        tick_n(watcher, clock, 4)
        self.assertIsNone(watcher.pending())

    def test_prompt_off_or_watcher_off_or_no_devices_no_prompt(self):
        watcher, _, clock, _ = make_prompt_watcher(
            self.tmp.name, extra={'prompt_unknown': False})
        tick_n(watcher, clock, 3)
        self.assertIsNone(watcher.pending())
        watcher, _, clock, _ = make_prompt_watcher(self.tmp.name, enabled=False)
        tick_n(watcher, clock, 3)
        self.assertIsNone(watcher.pending())
        watcher, _, clock, _ = make_prompt_watcher(self.tmp.name, serials=())
        tick_n(watcher, clock, 3)
        self.assertIsNone(watcher.pending())

    def test_ignored_exe_does_not_prompt(self):
        watcher, _, clock, _ = make_prompt_watcher(
            self.tmp.name, extra={'ignored': ['game.exe']})
        tick_n(watcher, clock, 3)
        self.assertIsNone(watcher.pending())

    def test_resolve_assign_links_rule_and_applies(self):
        watcher, service, clock, path = make_prompt_watcher(self.tmp.name)
        tick_n(watcher, clock, 2)
        self.assertEqual(watcher.pending()['exe'], 'game.exe')
        result = watcher.resolve('game.exe', 'assign', profile='FPS',
                                 device='UNKNOWN_153200C3_0000')
        self.assertIsNone(watcher.pending())
        self.assertEqual(result['rule']['exe'], 'game.exe')
        cfg = AppWatchConfig.load(path)
        self.assertEqual(cfg.rules[-1]['profile'], 'FPS')
        self.assertEqual(cfg.rules[-1]['device'], 'UNKNOWN_153200C3_0000')
        self.assertIn(('UNKNOWN_153200C3_0000', 'FPS'), service.applied)
        # And the watcher now treats the app as known.
        tick_n(watcher, clock, 2)
        self.assertIsNone(watcher.pending())

    def test_resolve_never_ignores_and_persists(self):
        watcher, service, clock, path = make_prompt_watcher(self.tmp.name)
        tick_n(watcher, clock, 2)
        watcher.resolve('game.exe', 'never')
        self.assertIsNone(watcher.pending())
        self.assertIn('game.exe', AppWatchConfig.load(path).ignored)
        # A fresh watcher on the same file does not ask again either.
        clock2 = FakeClock()
        watcher2 = AppWatcher(service, path=path,
                              foreground=SequenceForeground(['game.exe'] * 4),
                              now=clock2.now, sleep=lambda _s: None)
        tick_n(watcher2, clock2, 3)
        self.assertIsNone(watcher2.pending())

    def test_resolve_ignore_skips_for_this_session_only(self):
        watcher, _, clock, path = make_prompt_watcher(self.tmp.name)
        tick_n(watcher, clock, 2)
        self.assertEqual([e['exe'] for e in watcher.config.recent], ['game.exe'])
        watcher.resolve('game.exe', 'ignore')
        self.assertIsNone(watcher.pending())
        # Out of the recent list, not in the persisted ignored list...
        self.assertEqual(AppWatchConfig.load(path).recent, [])
        self.assertEqual(AppWatchConfig.load(path).ignored, [])
        # ...and not asked about again this session.
        tick_n(watcher, clock, 3)
        self.assertIsNone(watcher.pending())
        self.assertEqual(watcher.config.recent, [])
        # A fresh watcher (new daemon session) sees it again.
        clock2 = FakeClock()
        watcher2 = AppWatcher(watcher._service, path=path,
                              foreground=SequenceForeground(['game.exe'] * 4),
                              now=clock2.now, sleep=lambda _s: None,
                              fullscreen=lambda: True, process_path=lambda: '')
        tick_n(watcher2, clock2, 3)
        self.assertEqual([e['exe'] for e in watcher2.config.recent], ['game.exe'])

    def test_resolve_rejects_bad_action(self):
        watcher, _, clock, _ = make_prompt_watcher(self.tmp.name)
        tick_n(watcher, clock, 2)
        with self.assertRaises(ValueError):
            watcher.resolve('game.exe', 'explode')
        with self.assertRaises(ValueError):
            watcher.resolve('game.exe', 'assign')

    def test_set_prompt_persists(self):
        watcher, _, _, path = make_prompt_watcher(self.tmp.name)
        self.assertEqual(watcher.set_prompt(False), {'prompt_unknown': False})
        self.assertFalse(AppWatchConfig.load(path).prompt_unknown)
        tick_n(watcher, FakeClock(), 0)

    def test_unlink_removes_the_rule(self):
        watcher, _, clock, path = make_prompt_watcher(self.tmp.name)
        tick_n(watcher, clock, 2)
        watcher.resolve('game.exe', 'assign', profile='FPS', device='UNKNOWN_153200C3_0000')
        self.assertEqual(len(AppWatchConfig.load(path).rules), 1)
        result = watcher.resolve('game.exe', 'unlink', device='UNKNOWN_153200C3_0000')
        self.assertEqual(result['removed'], 1)
        self.assertEqual(AppWatchConfig.load(path).rules, [])
        # Unlinking again is a no-op.
        self.assertEqual(watcher.resolve('game.exe', 'unlink', device='UNKNOWN_153200C3_0000')['removed'], 0)

    def test_dismiss_keeps_the_recent_entry_but_does_not_reask(self):
        watcher, _, clock, path = make_prompt_watcher(self.tmp.name)
        tick_n(watcher, clock, 2)
        self.assertEqual(watcher.pending()['exe'], 'game.exe')
        watcher.resolve('game.exe', 'dismiss')
        self.assertIsNone(watcher.pending())
        # Still in the list, so it can be linked later...
        self.assertEqual([e['exe'] for e in AppWatchConfig.load(path).recent], ['game.exe'])
        # ...but not asked about again this session.
        tick_n(watcher, clock, 3)
        self.assertIsNone(watcher.pending())

    def test_pending_stays_until_answered(self):
        # The prompt modal stays open even when the app leaves the front
        # (Studio bringing itself forward must not close it either).
        watcher, _, clock, path = make_prompt_watcher(self.tmp.name)
        tick_n(watcher, clock, 2)
        self.assertIsNotNone(watcher.pending())
        watcher._foreground = SequenceForeground(['explorer.exe'] * 3)
        tick_n(watcher, clock, 2)
        self.assertIsNotNone(watcher.pending())
        # The app stays in the recent list.
        self.assertEqual([e['exe'] for e in AppWatchConfig.load(path).recent], ['game.exe'])

    def test_own_window_in_front_switches_nothing(self):
        watcher, service, clock, _ = make_prompt_watcher(
            self.tmp.name, rules=[{'exe': 'game.exe', 'profile': 'Games'}],
            foreground=SequenceForeground(['game.exe'] * 3 + ['openrazer-studio.exe'] * 3))
        tick_n(watcher, clock, 3)
        self.assertEqual(service.applied, [('UNKNOWN_153200C3_0000', 'Games')])
        tick_n(watcher, clock, 3)   # our own window in front: no fallback, no prompt
        self.assertEqual(service.applied, [('UNKNOWN_153200C3_0000', 'Games')])
        self.assertIsNone(watcher.pending())

    def test_unignore_removes_from_ignored_and_session_skip(self):
        watcher, _, clock, path = make_prompt_watcher(self.tmp.name)
        tick_n(watcher, clock, 2)
        watcher.resolve('game.exe', 'never')
        self.assertIn('game.exe', AppWatchConfig.load(path).ignored)
        self.assertIn('game.exe', watcher._session_skip)
        watcher.resolve('game.exe', 'unignore')
        self.assertNotIn('game.exe', AppWatchConfig.load(path).ignored)
        self.assertNotIn('game.exe', watcher._session_skip)

    def test_old_default_timings_are_remapped(self):
        cfg = AppWatchConfig({'poll_interval_s': 1.0, 'debounce_s': 1.5})
        self.assertEqual(cfg.poll_interval_s, 0.5)
        self.assertEqual(cfg.debounce_s, 0.8)
        cfg = AppWatchConfig({})
        self.assertEqual((cfg.poll_interval_s, cfg.debounce_s), (0.5, 0.8))
        cfg = AppWatchConfig({'poll_interval_s': 3.0, 'debounce_s': 4.0})
        self.assertEqual((cfg.poll_interval_s, cfg.debounce_s), (3.0, 4.0))

    def test_set_enabled_persists(self):
        watcher, _, _, path = make_prompt_watcher(self.tmp.name)
        self.assertEqual(watcher.set_enabled(False), {'enabled': False})
        self.assertFalse(AppWatchConfig.load(path).enabled)


class RecentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_unknown_exe_is_recorded_and_persisted(self):
        watcher, _, clock, path = make_prompt_watcher(self.tmp.name)
        tick_n(watcher, clock, 3)
        recent = AppWatchConfig.load(path).recent
        self.assertEqual([e['exe'] for e in recent], ['game.exe'])
        self.assertTrue(recent[0]['seen'])
        # Seen again: still one entry.
        tick_n(watcher, clock, 3)
        self.assertEqual(len(AppWatchConfig.load(path).recent), 1)

    def test_known_system_and_ignored_exes_are_not_recorded(self):
        watcher, _, clock, _ = make_prompt_watcher(
            self.tmp.name, rules=[{'exe': 'game.exe', 'profile': 'FPS'}],
            foreground=SequenceForeground(['game.exe', 'explorer.exe', 'dwm.exe']))
        for _ in range(6):
            watcher.tick()
            clock.advance(2.0)
        self.assertEqual(watcher.config.recent, [])
        watcher2, _, clock2, _ = make_prompt_watcher(
            self.tmp.name, extra={'ignored': ['other.exe']},
            foreground=SequenceForeground(['other.exe'] * 4))
        tick_n(watcher2, clock2, 3)
        self.assertEqual(watcher2.config.recent, [])

    def test_recent_is_capped_and_oldest_dropped(self):
        watcher, _, _, _ = make_prompt_watcher(self.tmp.name)
        for i in range(25):
            watcher._note_recent('app{0:02d}.exe'.format(i))
        self.assertEqual(len(watcher.config.recent), 20)
        self.assertEqual(watcher.config.recent[0]['exe'], 'app05.exe')
        self.assertEqual(watcher.config.recent[-1]['exe'], 'app24.exe')

    def test_prompt_off_still_records_recent(self):
        watcher, _, clock, _ = make_prompt_watcher(
            self.tmp.name, extra={'prompt_unknown': False})
        tick_n(watcher, clock, 3)
        self.assertIsNone(watcher.pending())
        self.assertEqual([e['exe'] for e in watcher.config.recent], ['game.exe'])

    def test_assign_and_forget_drop_recent(self):
        watcher, service, clock, path = make_prompt_watcher(self.tmp.name)
        tick_n(watcher, clock, 2)
        self.assertEqual([e['exe'] for e in watcher.config.recent], ['game.exe'])
        watcher.resolve('game.exe', 'assign', profile='FPS', device='UNKNOWN_153200C3_0000')
        self.assertEqual(AppWatchConfig.load(path).recent, [])
        tick_n(watcher, clock, 2)  # known now, not re-recorded
        self.assertEqual(watcher.config.recent, [])
        watcher._note_recent('other.exe')
        watcher._cfg.save(path)
        watcher.resolve('other.exe', 'forget')
        self.assertEqual(AppWatchConfig.load(path).recent, [])


class GameDetectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_not_fullscreen_and_no_launcher_path_is_not_a_game(self):
        watcher, _, clock, _ = make_prompt_watcher(
            self.tmp.name, fullscreen=lambda: False, process_path=lambda: r'C:\Tools\app.exe')
        tick_n(watcher, clock, 3)
        self.assertIsNone(watcher.pending())
        self.assertEqual(watcher.config.recent, [])

    def test_launcher_path_makes_a_windowed_game_count(self):
        watcher, _, clock, _ = make_prompt_watcher(
            self.tmp.name, fullscreen=lambda: False,
            process_path=lambda: r'C:\Program Files (x86)\Steam\steamapps\common\CS2\game\cs2.exe')
        tick_n(watcher, clock, 3)
        self.assertEqual([e['exe'] for e in watcher.config.recent], ['game.exe'])
        self.assertEqual(watcher.pending()['exe'], 'game.exe')

    def test_own_exes_are_never_listed_even_fullscreen(self):
        watcher, _, clock, _ = make_prompt_watcher(
            self.tmp.name, foreground=SequenceForeground(['openrazer-studio.exe'] * 4),
            fullscreen=lambda: True)
        tick_n(watcher, clock, 4)
        self.assertIsNone(watcher.pending())
        self.assertEqual(watcher.config.recent, [])

    def test_recent_load_drops_own_and_system_exes(self):
        cfg = AppWatchConfig({'recent': [
            {'exe': 'openrazer-studio.exe', 'seen': '2026-11-29T21:34:14+00:00'},
            {'exe': 'explorer.exe', 'seen': 'x'},
            {'exe': 'game.exe', 'seen': 'y'}]})
        self.assertEqual([e['exe'] for e in cfg.recent], ['game.exe'])

    def test_set_default_sets_and_clears_and_applies(self):
        watcher, service, clock, path = make_prompt_watcher(
            self.tmp.name,
            rules=[{'exe': 'game.exe', 'profile': 'Games', 'device': 'UNKNOWN_153200C3_0000'}],
            foreground=SequenceForeground(['game.exe'] * 3 + ['explorer.exe'] * 3))
        watcher.set_default('Bureau', 'UNKNOWN_153200C3_0000')
        self.assertEqual(AppWatchConfig.load(path).default_profiles['UNKNOWN_153200C3_0000'], 'Bureau')
        for _ in range(3):
            watcher.tick()
            clock.advance(2.0)
        for _ in range(3):
            watcher.tick()
            clock.advance(2.0)
        self.assertEqual(service.applied, [('UNKNOWN_153200C3_0000', 'Games'),
                                           ('UNKNOWN_153200C3_0000', 'Bureau')])
        watcher.set_default(None, 'UNKNOWN_153200C3_0000')
        self.assertNotIn('UNKNOWN_153200C3_0000', AppWatchConfig.load(path).default_profiles)

    def test_unmatched_selector_warns_once(self):
        watcher, _, clock, _ = make_prompt_watcher(
            self.tmp.name, rules=[{'exe': 'game.exe', 'profile': 'FPS', 'device': 'ffff'}])
        tick_n(watcher, clock, 3)
        self.assertIn('ffff', watcher._warned)
        self.assertNotIn('00c3', watcher._warned)   # matches the fake device's pid

    def test_pid_hex_selector_matches_rules_and_defaults(self):
        # A rule made with `appwatch add game.exe FPS -d 00c3` must match the
        # device whose product id is 1532:00c3, whatever its serial says.
        cfg = AppWatchConfig({'rules': [{'exe': 'game.exe', 'profile': 'FPS', 'device': '00c3'}],
                              'default_profiles': {'00c3': 'Bureau'}})
        rule = cfg.rule_for('game.exe', 'PM2517H26600324', 'Razer DeathAdder V3 Pro', '00c3')
        self.assertIsNotNone(rule)
        self.assertEqual(cfg.default_for('PM2517H26600324', 'Razer DeathAdder V3 Pro', '00c3'), 'Bureau')
        self.assertIsNone(cfg.rule_for('game.exe', 'PM2517H26600324', 'Razer DeathAdder V3 Pro', '00b7'))
        self.assertIsNone(cfg.default_for('PM2517H26600324', 'Other', '00b7'))
        # ... and it applies through the watcher.
        watcher, service, clock, _ = make_prompt_watcher(
            self.tmp.name, rules=[{'exe': 'game.exe', 'profile': 'FPS', 'device': '00c3'}],
            foreground=SequenceForeground(['game.exe'] * 4))
        watcher._service.manager.devices[0].serial = 'PM2517H26600324'
        tick_n(watcher, clock, 4)
        self.assertIn(('PM2517H26600324', 'FPS'), service.applied)


if __name__ == '__main__':
    unittest.main()
