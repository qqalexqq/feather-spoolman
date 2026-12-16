import ast
import importlib.util
import pathlib
import unittest
import urllib.error
from unittest.mock import patch, Mock, MagicMock
from types import SimpleNamespace, ModuleType
import sys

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
    def host(self, stats_state='standby', ui_state='IDLE', cancel=False):
        stats = Mock()
        stats.get_status.return_value = {'state': stats_state}
        return SimpleNamespace(reactor=SimpleNamespace(monotonic=lambda: 1.0),
                               print_stats=stats, print_state=SimpleNamespace(name=ui_state),
                               cancel_requested=cancel, _require_idle=Mock())

    def test_idle_without_old_attribute(self):
        host = self.host()
        self.assertFalse(hasattr(host, 'filament_from_pause'))
        self.assertFalse(ui.filament_paused(host, SimpleNamespace(from_pause=False)))

    def test_live_paused(self):
        self.assertTrue(ui.filament_paused(self.host('paused'), SimpleNamespace(from_pause=True)))

    def test_inconsistent_or_unsafe_state(self):
        for stats, paused, cancel in [('printing', False, False),
                                      ('paused', False, False),
                                      ('standby', True, False),
                                      ('paused', True, True)]:
            with self.subTest(stats=stats, paused=paused, cancel=cancel):
                with self.assertRaises(RuntimeError):
                    ui.filament_paused(self.host(stats, cancel=cancel), SimpleNamespace(from_pause=paused))

    def feature_fixture(self):
        class Proxy:
            def __init__(self, host):
                self._host = host
            @property
            def page(self):
                return self._host.page
        pages = SimpleNamespace(FILAMENT_MATERIAL='material', FILAMENT_ACTION='action')
        modules = {name: ModuleType(name) for name in (
            'feather.features.manager', 'ff5m_ui.screen', 'ui', 'ui.components',
            'ui.header', 'ff5m_ui.filament.actions', 'ff5m_ui.filament.state')}
        modules['feather.features.manager'].FeatureHostProxy = Proxy
        modules['ff5m_ui.screen'].ScreenPage = pages
        modules['ui'].ThemeColor = object()
        modules['ui.components'].Button = MagicMock()
        modules['ui.header'].WireAction = MagicMock()
        modules['ff5m_ui.filament.actions'].FilamentCommand = SimpleNamespace(LOAD='load')
        modules['ff5m_ui.filament.state'].FilamentState = SimpleNamespace(READY='ready')
        host = self.host()
        host.page = pages.FILAMENT_ACTION
        native = SimpleNamespace(from_pause=False, _last_signature=None,
                                 _values=Mock(return_value=({'ready': True, 'temperature': 220.0}, (220.0, 220, 'PLA', True, False))),
                                 page_content=Mock(), resolve_semantic_action=Mock(),
                                 allows_action=Mock(), handle_action=Mock(),
                                 handle_semantic_action=Mock(return_value=True), back=Mock(),
                                 write_page_values=Mock())
        host.feature_manager = SimpleNamespace(peek=Mock(return_value=native))
        ctx = patch.dict(sys.modules, modules)
        ctx.start()
        self.addCleanup(ctx.stop)
        feature = ui.make_feature(host)
        return host, native, feature, pages

    def test_guard_context(self):
        host, native, feature, pages = self.feature_fixture()
        self.assertFalse(feature._guard_context(host.page))
        host._require_idle.assert_called_once_with()
        host.print_stats.get_status.return_value = {'state': 'paused'}
        native.from_pause = True
        self.assertTrue(feature._guard_context(host.page))
        with self.assertRaises(RuntimeError):
            feature._guard_context(pages.FILAMENT_MATERIAL)
        host.cancel_requested = True
        with self.assertRaises(RuntimeError):
            feature._guard_context(host.page)

    def test_attached_write_page_values_two_item_contract(self):
        host, native, feature, pages = self.feature_fixture()
        feature._attach_filament_header()
        custom = SimpleNamespace(state=Mock())
        feature.body_pages[(pages.FILAMENT_ACTION, False)] = custom
        # body_page imports modules even for cached layouts.
        with patch.dict(sys.modules, {'ui.layout': MagicMock(),
                                      'ff5m_ui.filament.action': MagicMock()}):
            native.write_page_values(host.page)
            custom.state.update.assert_called_once_with({'ready': True, 'temperature': 220.0})
            self.assertEqual(native._last_signature, (220.0, 220, 'PLA', True, False))
            native.write_page_values(host.page)
            self.assertEqual(custom.state.update.call_count, 1)

    def test_attached_load_reads_values_not_signature(self):
        host, native, feature, pages = self.feature_fixture()
        original = native.handle_semantic_action
        feature._attach_filament_header()
        feature._open_selector = Mock()
        action = SimpleNamespace(key='load')
        native._values.return_value = ({'ready': False}, (186.0, 220, 'PLA', False, False))
        with self.assertRaisesRegex(RuntimeError, 'target temperature'):
            native.handle_semantic_action(host.page, action)
        feature._open_selector.assert_not_called()
        original.assert_not_called()
        native._values.return_value = ({'ready': True}, (220.0, 220, 'PLA', True, False))
        self.assertTrue(native.handle_semantic_action(host.page, action))
        feature._open_selector.assert_called_once_with(host.page, for_load=True)
        original.assert_not_called()
        feature.load_approved_until = 10.0
        self.assertTrue(native.handle_semantic_action(host.page, action))
        original.assert_called_once_with(host.page, action)
        self.assertEqual(feature.load_approved_until, 0.0)

    def test_attached_paused_load_requires_live_pause(self):
        host, native, feature, pages = self.feature_fixture()
        native.from_pause = True
        host.print_stats.get_status.return_value = {'state': 'paused'}
        feature._attach_filament_header()
        feature._open_selector = Mock()
        action = SimpleNamespace(key='load')
        self.assertTrue(native.handle_semantic_action(host.page, action))
        feature._open_selector.assert_called_once_with(host.page, for_load=True)
        host.print_stats.get_status.return_value = {'state': 'printing'}
        with self.assertRaises(RuntimeError):
            native.handle_semantic_action(host.page, action)
        self.assertEqual(feature._open_selector.call_count, 1)

    def test_python37_syntax(self):
        for p in (ROOT/'service/sync.py', ROOT/'plugin/plugins/feather_spoolman.py'):
            ast.parse(p.read_text(), feature_version=(3,7))

if __name__ == '__main__': unittest.main()
