import ast
import importlib.util
import pathlib
import unittest
import urllib.error
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

sync = load('sync', 'service/sync.py')
ui = load('ui_plugin', 'plugin/plugins/feather_spoolman.py')
SPOOL = {'id': 8, 'filament': {'material': 'PLA+', 'color_hex': '000000',
                              'name': 'RAPID Black', 'vendor': {'name': 'ELEGOO'}},
         'remaining_weight': 947}

def missing():
    return urllib.error.HTTPError('', 404, 'missing', None, None)

class SyncTests(unittest.TestCase):
    def test_create(self):
        with patch.object(sync, 'api', side_effect=[{'spool_id': 8}, SPOOL, missing(), {'spool_id': 8}, {}]) as api:
            sync.sync()
            self.assertEqual(api.call_args.args[1]['value'], sync.lane_for(8, SPOOL))
            self.assertEqual(api.call_args.args[1]['value']['material'], 'PLA')
    def test_unchanged(self):
        with patch.object(sync, 'api', side_effect=[{'spool_id': 8}, SPOOL, {'value': sync.lane_for(8,SPOOL)}, {'spool_id': 8}]) as api:
            sync.sync()
            self.assertEqual(api.call_count, 4)
    def test_clear(self):
        with patch.object(sync, 'api', side_effect=[{'spool_id': None}, {'value': {'lane': '0'}}, {'spool_id': None}, {}]) as api:
            sync.sync()
            api.assert_called_with(sync.KEY, method='DELETE')
    def test_already_clear(self):
        with patch.object(sync, 'api', side_effect=[{'spool_id': None}, missing(), {'spool_id': None}]) as api:
            sync.sync()
            self.assertEqual(api.call_count, 3)
    def test_changed_during_read(self):
        with patch.object(sync, 'api', side_effect=[{'spool_id': 8}, SPOOL, missing(), {'spool_id': 4}]) as api:
            with self.assertRaises(RuntimeError): sync.sync()
            self.assertEqual(api.call_count, 4)
    def test_offline(self):
        with patch.object(sync, 'api', side_effect=[{'spool_id': 8}, OSError('offline')]) as api:
            with self.assertRaises(OSError): sync.sync()
            self.assertEqual(api.call_count, 2)
    def test_invalid_color(self):
        self.assertEqual(sync.lane_for(1, {'filament': {'color_hex':'bad'}})['color'], '')

class UITests(unittest.TestCase):
    def test_normalize(self):
        rows = ui.normalize([dict(SPOOL, id=1, archived=True), dict(SPOOL, id=2, remaining_weight=0), SPOOL],8)
        self.assertEqual([r['id'] for r in rows], [8])
        self.assertEqual(rows[0]['color'], '000000')
    def test_active_archived_visible(self):
        self.assertEqual(ui.normalize([dict(SPOOL, archived=True)], 8)[0]['id'], 8)
    def test_reject_printing(self):
        with patch.object(ui, 'api', return_value={'status': {'print_stats': {'state':'printing'}}}) as api:
            with self.assertRaises(RuntimeError): ui.apply_spool(4)
            self.assertEqual(api.call_count, 1)
    def test_paused(self):
        with patch.object(ui, 'api', side_effect=[{'status': {'print_stats': {'state':'paused'}}}, {}, {'spool_id':4}]) as api:
            self.assertEqual(ui.apply_spool(4, paused=True), 4)
            api.assert_any_call(ui.SPOOL, {'spool_id':4})
    def test_python37_syntax(self):
        for p in (ROOT/'service/sync.py', ROOT/'plugin/plugins/feather_spoolman.py'):
            ast.parse(p.read_text(), feature_version=(3,7))

class ForgeXCompatTests(unittest.TestCase):
    class Manager:
        def __init__(self, native): self.native = native
        def peek(self, name): return self.native if name == 'filament' else None
    class Host:
        def __init__(self, native, legacy=None):
            self.feature_manager = ForgeXCompatTests.Manager(native)
            if legacy is not None: self.filament_from_pause = legacy
    class Native:
        def __init__(self, result, from_pause=None):
            self.result = result
            if from_pause is not None: self.from_pause = from_pause
        def _values(self, eventtime): return self.result

    def test_pause_flag_on_feature(self):
        self.assertTrue(ui.filament_from_pause(self.Host(self.Native(None, True))))
        self.assertFalse(ui.filament_from_pause(self.Host(self.Native(None, False), legacy=True)))
    def test_pause_flag_legacy_screen(self):
        self.assertTrue(ui.filament_from_pause(self.Host(self.Native(None), legacy=True)))
        self.assertFalse(ui.filament_from_pause(self.Host(None)))
    def test_values_current_shape(self):
        self.assertEqual(ui.filament_values(self.Native(({'r': 1}, 'sig')), 0), ({'r': 1}, 'sig'))
    def test_values_legacy_shape(self):
        self.assertEqual(ui.filament_values(self.Native(({}, {'r': 1}, 'sig')), 0), ({'r': 1}, 'sig'))

if __name__ == '__main__': unittest.main()
