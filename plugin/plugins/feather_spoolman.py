# Feather Spoolman v0.4.0, for Forge-X 73fb4d6b. SPDX-License-Identifier: GPL-3.0-or-later
import logging
import re
import threading

BASE = 'http://127.0.0.1:7125'
SPOOL = '/server/spoolman/spool_id'
PROXY = '/server/spoolman/proxy'
PAGE_SIZE = 4
LOG = logging.getLogger(__name__)


def api(path, data=None):
    import json
    from urllib.request import Request, urlopen
    body = None if data is None else json.dumps(data).encode('utf-8')
    req = Request(BASE + path, data=body,
                  headers={'Content-Type': 'application/json'})
    with urlopen(req, timeout=5) as response:
        raw = response.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError('Inventory response too large')
    return json.loads(raw.decode('utf-8'))['result']


def clean(value, limit=80):
    return ' '.join(str(value or '').split())[:limit]


def normalize(spools, active):
    if not isinstance(spools, list):
        raise ValueError('Expected spool inventory list')
    rows = []
    for spool in spools:
        sid = spool['id']
        if spool.get('archived') and sid != active:
            continue
        f = spool.get('filament') or {}
        weight = spool.get('remaining_weight')
        if isinstance(weight, (int, float)) and weight <= 0 and sid != active:
            continue
        color = str(f.get('color_hex') or '').lstrip('#')
        if not re.fullmatch('[0-9a-fA-F]{6}', color):
            color = None
        rows.append(dict(id=sid, name=clean(f.get('name')) or 'Unnamed',
                         vendor=clean((f.get('vendor') or {}).get('name')),
                         material=clean(f.get('material'), 24) or 'Unknown',
                         color=color, weight=weight))
    rows.sort(key=lambda s: (s['id'] != active, s['material'].lower(),
                             s['name'].lower(), s['id']))
    return rows


def fetch():
    active = api(SPOOL)['spool_id']
    rows = normalize(api(PROXY, {'request_method': 'GET', 'path': '/v1/spool'}), active)
    return active, rows


def fetch_active_label():
    sid = api(SPOOL)['spool_id']
    if sid is None:
        return 'No spool'
    spool = api(PROXY, {'request_method': 'GET', 'path': '/v1/spool/%s' % sid})
    f = spool.get('filament') or {}
    name = clean(f.get('name'), 80) or 'Unnamed'
    if len(name) > 18:
        name = name[:15] + '...'
    return '#%s %s' % (sid, name)


def apply_spool(sid, paused=False):
    state = api('/printer/objects/query?print_stats')['status']['print_stats']['state']
    allowed = ('paused',) if paused else ('standby', 'complete', 'cancelled', 'error')
    if state not in allowed:
        raise RuntimeError('Printer state changed; spool not updated')
    api(SPOOL, {'spool_id': sid})
    active = api(SPOOL)['spool_id']
    if active != sid:
        raise RuntimeError('Moonraker did not confirm the spool')
    return active


def filament_from_pause(host):
    # Forge-X 1.4.2 moved the flag from the screen to the filament feature.
    native = host.feature_manager.peek('filament')
    if native is not None and hasattr(native, 'from_pause'):
        return bool(native.from_pause)
    return bool(getattr(host, 'filament_from_pause', False))


def filament_values(native, eventtime):
    # Forge-X 1.4.2 returns (values, signature); earlier builds returned
    # (status, values, signature).
    result = native._values(eventtime)
    return result[-2], result[-1]


def make_feature(host):
    from feather.features.manager import FeatureHostProxy
    from ff5m_ui.screen import ScreenPage
    from ui import ThemeColor

    filament_pages = (ScreenPage.FILAMENT_MATERIAL, ScreenPage.FILAMENT_ACTION)

    class SpoolFeature(FeatureHostProxy):
        name = 'user_spoolman'
        def __init__(self):
            super().__init__(host)
            self.opened = False
            self.rows = []
            self.active = None
            self.selection = None
            self.selected = False
            self.filter = 'All'
            self.offset = 0
            self.job = None
            self.error = ''
            self.token = 0
            self.header_token = 0
            self.header_busy = False
            self.header_label = 'Spool: ...'
            self.header_feature = None
            self.body_pages = {}
            self.body_failed = set()
            self.load_prompt = False
            self.load_approved_until = 0.0
            self.selector_page = None

        def reset(self):
            self.token += 1
            self.opened = False
            self.selector_page = None
            self.load_prompt = False
            self.load_approved_until = 0.0
            self.rows = []
            self.selection = None
            self.selected = False
            self.filter = 'All'
            self.offset = 0
            self.error = ''
            # Keep outstanding job marked until its callback; never launch a second worker.

        def selector_visible(self):
            return self.opened and self.page == self.selector_page

        def _guard_context(self, page):
            if page != self.page:
                raise RuntimeError('Filament page changed')
            if page in filament_pages and filament_from_pause(self._host):
                state = self._host.print_stats.get_status(self._host.reactor.monotonic())['state']
                if state != 'paused' or self._host.print_state.name != 'PAUSED' or self._host.cancel_requested:
                    raise RuntimeError('Requires a paused print')
                return True
            self._host._require_idle()
            return False

        def _open_selector(self, page, for_load=False):
            self._guard_context(page)
            self.reset()
            self.opened = True
            self.selector_page = page
            self.load_prompt = for_load
            if self.job or self.header_busy:
                self._host._render_screen()
            else:
                self.start_job('fetch', fetch)

        def _close_selector(self, confirmed=False):
            for_load = self.load_prompt
            active = next((row for row in self.rows if row['id'] == self.active), None)
            page = self.page
            self.reset()
            if confirmed and for_load and page == ScreenPage.FILAMENT_ACTION:
                self.load_approved_until = self._host.reactor.monotonic() + 120
            if page in filament_pages:
                self.header_token += 1
                self.header_label = ('#%s %s' % (active['id'], clean(active['name'], 18)) if active else 'Spool: ...')
                if self.header_feature:
                    self.header_feature._last_signature = None
                self._refresh_filament_header()
            self._host._render_screen()

        def _attach_filament_header(self):
            native = self._host.feature_manager.peek('filament')
            if native is None or native is self.header_feature:
                return native is not None
            from ui.components import Button
            from ui.header import WireAction
            from ff5m_ui.filament.actions import FilamentCommand
            from ff5m_ui.filament.state import FilamentState
            original = native.page_content
            original_render = getattr(native, "render", None)
            original_resolve = native.resolve_semantic_action
            original_allows = native.allows_action
            original_handle = native.handle_action
            original_semantic = native.handle_semantic_action
            original_back = native.back
            original_values = native.write_page_values

            def shortcut():
                return Button(WireAction('spool.open'), 'SELECT SPOOL',
                              font='JetBrainsMono Bold 8pt').height(44)

            def body_page(page):
                # Native UI components and original semantic actions, but a
                # separate body layout. Never replace the emergency header.
                from ui.layout import Column, Row, PageTree, Spacer
                if page == ScreenPage.FILAMENT_MATERIAL:
                    from ff5m_ui.filament.material import page as m
                    profiles = tuple(native._profiles())
                    key = (page, profiles)
                    if key not in self.body_pages:
                        if not profiles:
                            return None
                        cols = min(3, len(profiles))
                        count = (len(profiles) + cols - 1) // cols
                        gap = 12
                        height = min(124, (300 - gap * (count + 1)) // count)
                        if height < 55:
                            return None  # unusual custom preset count: native fallback
                        width = min(350, (730 - 20 * (cols - 1)) // cols)
                        rows = []
                        for start in range(0, len(profiles), cols):
                            buttons = [m._button(mat, temp, start+i, width, height)
                                       for i, (mat, temp) in enumerate(profiles[start:start+cols])]
                            rows.append(Row(*buttons, gap=20).size(
                                len(buttons)*width + (len(buttons)-1)*20, height
                            ).align(horizontal='center'))
                        root = Column(*(rows + [Spacer(), shortcut().width(500).align(horizontal='center')]), gap=gap).padding(10)
                        self.body_pages[key] = PageTree(root, m.CONTENT, page_id=m.AppPage.FILAMENT_MATERIAL)
                else:
                    from ff5m_ui.filament.action import page as m
                    paused = filament_from_pause(self._host)
                    key = (page, paused)
                    if key not in self.body_pages:
                        status = m._status_card()
                        left = Column(status, shortcut(), gap=8).width(280)
                        buttons = Column(
                            m._action_button(m.LOAD, '01  LOAD', 'FEED FILAMENT', m.ActionRef.LOAD),
                            m._action_button(m.UNLOAD, '02  UNLOAD', 'RETRACT FILAMENT', m.ActionRef.UNLOAD),
                            m._action_button(m.PURGE, '03  PURGE', 'CLEAR THE NOZZLE', m.ActionRef.PURGE),
                            gap=16).height(260).ref(m.ActionRef.ACTIONS)
                        finish = Button(m.RESUME if paused else m.DONE,
                                        'CONTINUE PRINT' if paused else 'DONE', state='selected').style(m.UiStyle.BUTTON_BOLD_12).height(54).ref(m.ActionRef.FINISH)
                        right = Column(buttons, Spacer(), finish)
                        root = Row(left, right, gap=20).padding(8).ref(m.ActionRef.ROOT)
                        self.body_pages[key] = PageTree(root, m.CONTENT, page_id=m.AppPage.FILAMENT_ACTION, styles=m.UI_STYLES)
                        native._last_signature = None
                return self.body_pages[key]

            def safe_body(page):
                if page in self.body_failed:
                    return None
                try:
                    return body_page(page)
                except Exception:
                    self.body_failed.add(page)
                    LOG.exception('Feather Spoolman body layout failed; native page retained')
                    return None

            def page_content(page):
                if self.selector_visible():
                    return None
                content = original(page)
                if content is None or page not in filament_pages:
                    return content
                tree, title, back = content
                custom = safe_body(page)
                # Shorter header avoids colliding with emergency ABORT.
                prefix = 'MATERIAL' if page == ScreenPage.FILAMENT_MATERIAL else title
                label = self.header_label
                if len(label) > 16:
                    label = label[:13] + '...'
                return custom if custom is not None else tree, '%s | %s' % (prefix, label), back

            def render(page):
                if self.selector_visible():
                    return self.render(page)
                if original_render is not None:
                    return original_render(page)

            def resolve(page, wire):
                if self.selector_visible() or wire == 'spool.open':
                    return None
                return original_resolve(page, wire)

            def allows(page, action):
                if self.selector_visible() or action == 'spool.open':
                    return self.allows_action(page, action)
                return original_allows(page, action)

            def handle(page, action):
                if self.selector_visible() or action == 'spool.open':
                    return self.handle_action(page, action)
                return original_handle(page, action)

            def semantic(page, action):
                if self.selector_visible():
                    return True
                if page == ScreenPage.FILAMENT_ACTION and getattr(action, 'key', None) == FilamentCommand.LOAD:
                    now = self._host.reactor.monotonic()
                    self._guard_context(page)
                    if not filament_values(native, now)[0][FilamentState.READY]:
                        raise RuntimeError('Nozzle has not reached the target temperature')
                    if self.load_approved_until > now:
                        self.load_approved_until = 0.0
                        return original_semantic(page, action)
                    self._open_selector(page, for_load=True)
                    return True
                self.load_approved_until = 0.0
                return original_semantic(page, action)

            def back(page):
                if self.selector_visible():
                    return self.back(page)
                self.load_approved_until = 0.0
                return original_back(page)

            def values(page):
                if self.selector_visible():
                    return
                if page != ScreenPage.FILAMENT_ACTION:
                    return original_values(page)
                custom = safe_body(page)
                if custom is None:
                    return original_values(page)
                # Use the native computation including selected target,
                # heating/cooling status and temperature readiness.
                current, signature = filament_values(native, self._host.reactor.monotonic())
                if signature != native._last_signature:
                    custom.state.update(current)
                    native._last_signature = signature

            native.page_content = page_content
            native.render = render
            native.resolve_semantic_action = resolve
            native.allows_action = allows
            native.handle_action = handle
            native.handle_semantic_action = semantic
            native.back = back
            native.write_page_values = values
            self.header_feature = native
            return True

        def _refresh_filament_header(self):
            if self.header_busy or self.job or self.opened or self.page not in filament_pages:
                return
            self.header_busy = True
            token = self.header_token
            reactor = self._host.reactor

            def worker():
                try:
                    label = fetch_active_label()
                except Exception as exc:
                    label = 'Spool unavailable'
                    LOG.warning('Feather Spoolman header: %s', exc)

                def finish(eventtime):
                    self.header_busy = False
                    if self.selector_visible():
                        if not self.job:
                            self.start_job('fetch', fetch)
                        return
                    if self.page not in filament_pages:
                        return
                    if token != self.header_token:
                        self._refresh_filament_header()
                        return
                    self.header_label = label
                    try:
                        self._host._render_screen()
                    except Exception:
                        LOG.exception('Feather Spoolman header redraw failed')

                reactor.register_async_callback(finish)

            try:
                threading.Thread(target=worker, name='feather-spool-header', daemon=True).start()
            except Exception:
                self.header_busy = False
                self.header_label = 'Spool unavailable'
                LOG.exception('Feather Spoolman header worker failed')

        def on_page_changed(self, old, new):
            if old != new:
                self.reset()
            if new in filament_pages:
                if not self._attach_filament_header():
                    return
                if old not in filament_pages:
                    self.header_token += 1
                    self.header_label = 'Spool: ...'
                    self._refresh_filament_header()
            elif old in filament_pages:
                self.header_token += 1
                self.header_label = 'Spool: ...'

        def on_print_state_changed(self, old, new, stats_state):
            if new != old:
                self.reset()

        def deactivate(self):
            self.reset()
            self.header_token += 1
            self.header_label = 'Spool: ...'

        def back(self, page):
            if self.opened:
                if self.job == 'apply':
                    return True
                self._close_selector()
            else:
                self._host._show_page(ScreenPage.IDLE_HOME)
            return True

        def allows_action(self, page, action):
            if page not in (ScreenPage.MAIN_MENU,) + filament_pages:
                return False
            if not self.opened and page in filament_pages:
                return action == 'spool.open'
            if not self.opened:
                return action in ('nav.back', 'nav.files', 'nav.control',
                                  'nav.filament', 'nav.network',
                                  'menu.component_benchmark.tap', 'spool.open')
            if action == 'nav.back':
                return True
            if self.job or self.header_busy:
                return False
            return (action in ('spool.refresh', 'spool.filter', 'spool.prev',
                               'spool.next', 'spool.clear', 'spool.apply', 'spool.keep')
                    or action.startswith('spool.pick.'))

        def materials(self):
            return ['All'] + sorted(set(s['material'] for s in self.rows))

        def visible(self):
            return [s for s in self.rows if self.filter == 'All' or s['material'] == self.filter]

        def start_job(self, kind, work):
            if self.job:
                return
            self.job = kind
            self.error = ''
            token = self.token
            reactor = self._host.reactor
            def worker():
                result, error = None, None
                try:
                    result = work()
                except Exception as exc:
                    error = clean(exc, 100)
                    LOG.warning('Feather Spoolman %s: %s', kind, exc)
                def finish(eventtime):
                    self.job = None
                    if token != self.token or not self.selector_visible():
                        # Reopening while a cancelled read finishes: start a fresh read.
                        if self.selector_visible():
                            self.start_job('fetch', fetch)
                        elif self.page in filament_pages:
                            self._refresh_filament_header()
                        return
                    if error:
                        self.error = error
                        if kind == 'apply':
                            # Outcome may be unknown after a timeout; require refresh.
                            self.rows = []
                            self.selected = False
                    elif kind == 'fetch':
                        self.active, self.rows = result
                        self.selection = self.active
                        self.selected = False
                        if self.filter not in self.materials():
                            self.filter = 'All'
                        self.offset = 0
                    else:
                        self.active = result
                        self.rows.sort(key=lambda s: (s['id'] != result, s['material'].lower(), s['name'].lower(), s['id']))
                        self.selected = False
                        self.offset = 0
                        if self.page in filament_pages:
                            self._close_selector(confirmed=True)
                            return
                    try:
                        self._host._render_screen()
                    except Exception:
                        LOG.exception('Feather Spoolman redraw failed')
                reactor.register_async_callback(finish)
            try:
                threading.Thread(target=worker, name='feather-spoolman', daemon=True).start()
            except Exception as exc:
                self.job = None
                self.error = clean(exc, 100)
            self._host._render_screen()

        def handle_action(self, page, action):
            if not self.allows_action(page, action):
                return False
            paused = self._guard_context(page)
            if action == 'spool.open':
                self._open_selector(page)
                return True
            if action == 'spool.keep':
                if page in filament_pages:
                    self._close_selector(confirmed=True)
                return True
            if action == 'spool.refresh':
                self.selected = False
                self.rows = []
                self.start_job('fetch', fetch)
                return True
            if action == 'spool.filter':
                filters = self.materials()
                self.filter = filters[(filters.index(self.filter)+1) % len(filters)]
                self.offset = 0
            elif action == 'spool.prev':
                self.offset = max(0, self.offset - PAGE_SIZE)
            elif action == 'spool.next':
                if self.offset + PAGE_SIZE < len(self.visible()):
                    self.offset += PAGE_SIZE
            elif action == 'spool.clear':
                self.selection = None
                self.selected = True
            elif action.startswith('spool.pick.'):
                sid = int(action.rsplit('.', 1)[1])
                if sid in [s['id'] for s in self.visible()[self.offset:self.offset+PAGE_SIZE]]:
                    self.selection = sid
                    self.selected = True
            elif action == 'spool.apply':
                if self.selected and not self.error:
                    sid = self.selection
                    self.start_job('apply', lambda: apply_spool(sid, paused))
                return True
            else:
                return False
            self._host._render_screen()
            return True

        def render(self, page):
            r = self._host.renderer
            if not self.opened:
                c = r.begin_page('MAIN MENU', back=True)
                c.append(r.action_hitbox('menu.component_benchmark.tap', 170, 7, 450, 46))
                for action, x, y, label in (
                    ('nav.files',22,76,'PRINT FILES'), ('nav.control',410,76,'CONTROL'),
                    ('nav.filament',22,186,'FILAMENT'), ('nav.network',410,186,'NETWORK'),
                ):
                    c += r.button(action,x,y,368,96,label,font='JetBrainsMono 12pt')
                c += r.button('spool.open',22,296,756,100,'SPOOLMAN',font='JetBrainsMono 12pt')
                r.send(c)
                return
            c = r.begin_page('SELECT SPOOL FOR LOAD' if self.load_prompt else 'SPOOLMAN', back=True)
            def text(x,y,label,color=ThemeColor.TEXT,width=730):
                c.append(r.text(x,y,label,color,'JetBrainsMono 8pt','left','middle',max_width=width,truncate=True))
            def button(action,x,y,w,h,label,enabled=True,state='enabled'):
                c.extend(r.button(action,x,y,w,h,label,state=state if enabled else 'disabled',font='JetBrainsMono 8pt'))
            active = next((s for s in self.rows if s['id']==self.active), None)
            label = 'None' if self.active is None else '#%s %s' % (self.active, active['name'] if active else '')
            if self.error or self.job == 'fetch' or self.header_busy:
                label = 'Unknown'
            text(24,73,'ACTIVE: ' + label,ThemeColor.SECONDARY,500)
            button('spool.refresh',622,59,156,35,'REFRESH',not self.job and not self.header_busy)
            if self.job or self.header_busy:
                text(24,145,'Setting active spool...' if self.job=='apply' else 'Loading inventory...')
            elif self.error:
                text(24,135,'Spoolman request failed:',ThemeColor.WARNING)
                text(24,165,self.error,ThemeColor.WARNING)
                text(24,195,'Tap REFRESH to retry.')
                if page in filament_pages:
                    button('spool.keep',22,397,756,42,'KEEP CURRENT (UNVERIFIED)')
            else:
                visible = self.visible()
                for i,s in enumerate(visible[self.offset:self.offset+PAGE_SIZE]):
                    y=100+i*61
                    sid=s['id']
                    chosen=self.selected and self.selection==sid
                    if s['color']:
                        c.append(r.fill(26,y+8,40,40,s['color']))
                        c.append(r.stroke(26,y+8,40,40,ThemeColor.BORDER,2))
                    weight=s['weight']
                    grams='%d g' % round(weight) if isinstance(weight,(float,int)) else '? g'
                    label='#%s %s%s' % (sid,s['name'], ' (ACTIVE)' if sid==self.active else '')
                    detail='%s | %s | %s' % (s['material'],s['vendor'],grams)
                    state='selected' if chosen or (not self.selected and sid==self.active) else 'enabled'
                    # Keep weight visible even for very long filament names.
                    c.extend(r.button('spool.pick.%s'%sid,78,y,700,54,label[:65],state=state,font='JetBrainsMono 8pt',subtitle=detail[:75]))
                if not visible:
                    text(24,150,'No matching spools')
                button('spool.prev',22,350,132,38,'< PREV',self.offset>0)
                button('spool.filter',164,350,300,38,'TYPE: '+self.filter[:16])
                counter='%s-%s / %s'%(self.offset+1 if visible else 0,min(len(visible),self.offset+PAGE_SIZE),len(visible))
                # Center the page count within its own column; align NEXT to the right edge.
                font='JetBrainsMono 8pt'
                counter_x=474 + max(0, (162-r.text_width(counter,font))//2)
                text(counter_x,369,counter,width=162)
                button('spool.next',646,350,132,38,'NEXT >',self.offset+PAGE_SIZE<len(visible))
                in_filament = page in filament_pages
                if in_filament:
                    button('spool.keep',22,397,250,42,'KEEP CURRENT')
                    button('spool.clear',282,397,160,42,'NO SPOOL',True,'selected' if self.selected and self.selection is None else 'enabled')
                else:
                    button('spool.clear',22,397,250,42,'NO SPOOL',True,'selected' if self.selected and self.selection is None else 'enabled')
                label='APPLY' if not self.selected else ('CLEAR ACTIVE SPOOL' if self.selection is None else 'USE SPOOL #%s'%self.selection)
                button('spool.apply',452 if in_filament else 282,397,326 if in_filament else 496,42,label,self.selected,'primary')
            r.send(c)
    return SpoolFeature()


class FeatherSpoolman:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.printer.register_event_handler('klippy:ready', self.ready)

    def ready(self):
        try:
            from ff5m_ui.screen import ScreenPage
            screen = self.printer.lookup_object('feather_screen', None)
            if screen is None:
                return
            manager = screen.feature_manager
            owner = manager.owner_name(ScreenPage.MAIN_MENU)
            if owner == 'user_spoolman':
                return
            if owner is not None:
                LOG.warning('Feather Spoolman disabled: MAIN_MENU is owned by %s', owner)
                return
            feature = make_feature(screen)
            manager._instances[feature.name] = feature
            manager._owners[ScreenPage.MAIN_MENU] = feature.name
            LOG.info('Feather Spoolman v0.4.0 installed')
        except Exception:
            LOG.exception('Feather Spoolman registration failed; original menu retained')


def load_config(config):
    return FeatherSpoolman(config)
