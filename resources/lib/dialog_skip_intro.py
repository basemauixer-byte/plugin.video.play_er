"""Skip Intro playback state and Skip Credits-style prompt."""

import json
from math import ceil, isfinite
import sqlite3
from threading import Thread, Timer
import time
from uuid import uuid4

import xbmc
import xbmcgui

from resources.lib.data_paths import data_path
from resources.lib.skip_intro import (
    SKIP_SEPARATOR, IntroRange, IntroStore, episode_mark, format_position, intro_delay,
    parse_position, prompt_bounds, seek_payload, skip_episode_label, timing_verification,
)
from resources.lib.playback_identity import stream_key
from resources.lib.utils_logging import log


def _store():
    return IntroStore(data_path('SKIP-INTRO.db'))


_RESET_PROPERTY = 'play_er.skip_intro_reset'
_SETUP_IDLE_SECONDS = 300


def request_reset(addon, kind='intro'):
    """Send an explicit remeasure command to the owner of the playing episode."""
    notify = xbmcgui.Dialog().notification
    window = xbmcgui.Window(10000)
    player = xbmc.Player()
    try:
        meta = json.loads(window.getProperty('play_er.current_meta') or '{}')
        owner = window.getProperty('play_er.monitor_owner')
        if (not owner or meta.get('media_type') != 'episode' or not meta.get('tmdb_id')
                or not player.isPlayingVideo() or not addon.getSettingBool(f'enable_skip_{kind}')):
            notify(addon.getLocalizedString(33118), addon.getLocalizedString(33153))
            return
        path = stream_key(player.getPlayingFile())
        if not path:
            notify(addon.getLocalizedString(33118), addon.getLocalizedString(33153))
            return
        command = json.dumps([owner, path, time.monotonic() + 20, uuid4().hex, kind])
        window.setProperty(_RESET_PROPERTY, command)
        request = {'jsonrpc': '2.0', 'id': 1, 'method': 'Player.Seek', 'params': seek_payload(0)}
        result = json.loads(xbmc.executeJSONRPC(json.dumps(request)))
        if 'result' not in result and player.getTime() > 2:
            if window.getProperty(_RESET_PROPERTY) == command:
                window.clearProperty(_RESET_PROPERTY)
            notify(addon.getLocalizedString(33118), addon.getLocalizedString(33154))
            return
        if xbmc.getCondVisibility('Player.Paused'):
            xbmc.executeJSONRPC(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'Player.PlayPause',
                                            'params': {'playerid': 1, 'play': True}}))
    except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
        log(f'SKIP INTRO - Reset request failed: {type(exc).__name__}', xbmc.LOGWARNING)
        notify(addon.getLocalizedString(33118), addon.getLocalizedString(33154))


_TIMING = (
    ('skip_intro_before', 33135, 0, 60),
    ('skip_intro_after', 33136, 0, 60),
)


def _timing(addon):
    return tuple(min(upper, max(lower, addon.getSettingInt(key)))
                 for key, _, lower, upper in _TIMING)


def _recap_timing(addon):
    return (min(60, max(0, addon.getSettingInt('skip_recap_before'))),
            min(60, max(0, addon.getSettingInt('skip_recap_after'))))


def _episode_store(kind):
    return IntroStore(data_path('SKIP-INTRO.db'), kind=kind)


def disable_episode_skip(kind, episode):
    if episode:
        _episode_store(kind).disable(*episode)


def load_episode_marks(meta, *, recap, credits):
    """Read local episode marks once, when playback takes ownership."""
    episode = episode_mark(meta)
    if episode is None:
        return {}
    decisions = {}
    from resources.lib.smart_skip import Decision

    for kind, enabled in (('recap', recap), ('credits', credits)):
        if not enabled:
            continue
        try:
            interval, active = _episode_store(kind).read(episode[0])
            key = 'outro' if kind == 'credits' else kind
            if not active:
                decisions[key] = Decision('protected')
            elif interval is not None:
                decisions[key] = Decision('exact', round(interval.start * 1000), round(interval.end * 1000),
                                          confirm=False, source='manual')
        except (OSError, sqlite3.Error, ValueError) as exc:
            log(f'SKIP {kind.upper()} - Could not read manual mark: {type(exc).__name__}', xbmc.LOGWARNING)
    return decisions


def manage_skip_marks(addon, kind=None):
    """Edit a saved marker or measure the current episode from the player."""
    gui = xbmcgui.Dialog()
    text = addon.getLocalizedString
    kinds = ('intro', 'recap', 'credits')
    if kind is None:
        selected = gui.select(text(33193), [f'SKIP {item.upper()}' for item in kinds])
        if selected < 0:
            return False
        kind = kinds[selected]
    window = xbmcgui.Window(10000)
    player = xbmc.Player()
    try:
        try:
            meta = json.loads(window.getProperty('play_er.current_meta') or '{}')
            owner = window.getProperty('play_er.monitor_owner')
            path = stream_key(player.getPlayingFile()) if player.isPlayingVideo() else ''
        except (RuntimeError, ValueError):
            meta, owner, path = {}, '', ''
        current = None
        if owner and path and meta.get('media_type') == 'episode' and meta.get('tmdb_id'):
            if kind == 'intro':
                current = str(meta['tmdb_id']), meta.get('tv_show_title') or meta.get('showtitle') or str(meta['tmdb_id'])
            else:
                current = episode_mark(meta)
        store = _store() if kind == 'intro' else _episode_store(kind)
        options = [text(33207)]
        if current:
            options.append(text(33210 if kind == 'credits' else 33206))
        if kind == 'credits':
            options.append(text(33209))
        selected = gui.select(text(33193), options)
        if selected == 0:
            _manage_series(gui, text, store, current, kind=kind)
        elif selected > 0 and kind == 'credits' and selected == len(options) - 1:
            value = gui.input(f'{text(33209)} (10–600 S)', str(addon.getSettingInt('skip_credits_trigger')))
            if value and value.isascii() and value.isdecimal() and len(value) <= 3 and 10 <= int(value) <= 600:
                addon.setSettingInt('skip_credits_trigger', int(value))
        elif selected > 0 and current:
            if (owner == window.getProperty('play_er.monitor_owner') and player.isPlayingVideo()
                    and path == stream_key(player.getPlayingFile())):
                if kind != 'credits':
                    request_reset(addon, kind)
                    return True
                store.save(*current, IntroRange(player.getTime(), player.getTotalTime()))
                gui.notification(text(33193), text(33211))
    except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
        _storage_error(addon, exc)
    return False


def manage_intro(addon, current=None, *, offer=False, series_only=False):
    """Edit profile timing and per-series markers on demand."""
    text = addon.getLocalizedString
    gui = xbmcgui.Dialog()
    store = _store()
    try:
        if series_only:
            _manage_series(gui, text, store, current)
            return
        while True:
            timing = _timing(addon)
            options = [f'{text(label)} · {value} s'
                       for (_, label, _, _), value in zip(_TIMING, timing)]
            playback_options = [text(33123), text(33125)] if offer else []
            action = gui.select(text(33134), [*playback_options, *options, text(33119)])
            if action < 0:
                return
            if playback_options and action == 0:
                return 'edit'
            if playback_options and action == 1:
                store.disable(*current)
                return
            action -= len(playback_options)
            if action == len(_TIMING):
                _manage_series(gui, text, store, current)
                continue
            key, label, lower, upper = _TIMING[action]
            value = gui.input(f'{text(label)} ({lower}–{upper} s)', str(timing[action]))
            if not value:
                continue
            if value.isascii() and value.isdecimal() and len(value) <= 2 and lower <= int(value) <= upper:
                addon.setSettingInt(key, int(value))
            else:
                gui.notification(text(33118), text(33142))
    except (OSError, sqlite3.Error, ValueError) as exc:
        _storage_error(addon, exc)


def _manage_series(gui, text, store, current, *, kind='intro'):
    while True:
        rows = store.series()
        saved_ids = {row[0] for row in rows}
        if current is not None and current[0] not in saved_ids:
            rows.insert(0, (*current, None, True))
        if not rows:
            gui.notification(text(33119), text(33132))
            return
        labels = []
        for _, title, intro, enabled in rows:
            times = text(33137)
            if intro:
                times = format_position(intro.start)
                if kind != 'credits':
                    times += f'–{format_position(intro.end)}'
            labels.append(f'{title.upper()} · {times} · {text(33138 if enabled else 33139)}')
        selection = gui.select(text(33119), labels)
        if selection < 0:
            return

        ident, title, intro, enabled = rows[selection]
        options = [text(33123), text(33125 if enabled else 33143)]
        if ident in saved_ids:
            options.append(text(33147))
        action = gui.select(labels[selection], options)
        if action == 0:
            _edit_times(gui, text, store, ident, title, intro, kind=kind)
        elif action == 1:
            if enabled:
                store.disable(ident, title)
            else:
                store.enable(ident)
        elif action == 2 and gui.yesno(text(33147), f'{title}\n{text(33148)}'):
            store.delete(ident)


def _edit_times(gui, text, store, ident, title, intro, *, kind='intro'):
    start = gui.input(text(33140), format_position(intro.start) if intro else '00:00')
    if not start:
        return
    try:
        position = parse_position(start)
        if kind == 'credits':
            # Only the start is used for credits, whose end is the current duration.
            interval = IntroRange(position, position + 1)
        else:
            end = gui.input(text(33141), format_position(intro.end) if intro else '00:00')
            if not end:
                return
            interval = IntroRange(position, parse_position(end))
    except (ValueError, OverflowError):
        gui.notification(text(33118), text(33144))
        return
    store.edit(ident, title, interval)


def _storage_error(addon, error):
    log(f'SKIP INTRO - {type(error).__name__}: {error}', xbmc.LOGWARNING)
    xbmcgui.Dialog().notification(addon.getLocalizedString(33118),
                                  addon.getLocalizedString(33131))


class SkipIntroDialog(xbmcgui.WindowXMLDialog):
    def onInit(self):
        if self.session.done or self.session.dialog is not self:
            self.close()
            return
        self.setProperty('intro.heading', self.session.segment.upper())
        self.setProperty('play_er.episode_label', self.session.episode_label)
        self.window_id = xbmcgui.getCurrentWindowDialogId()
        self.ready = True
        art = self.session.art or next((image for key in ('landscape', 'thumb', 'fanart', 'poster')
                                        if (image := xbmc.getInfoLabel(f'VideoPlayer.Art({key})'))), '')
        self.setProperty('intro.art', art)
        self.setFocusId(3012)
        if self.session.mode == 'setup' and not self.session.estimated_length:
            self._setup_deadline = time.monotonic() + _SETUP_IDLE_SECONDS
            self._schedule_setup_timeout(_SETUP_IDLE_SECONDS)
        self.session.render()
        log(f'SKIP INTRO - {self.session.mode} dialog ready', xbmc.LOGINFO)

    def onClick(self, control_id):
        actions = {3012: 'primary', 3016: 'disable', 3017: 'settings'}
        if control_id in actions:
            self._note_setup_activity()
            self.session.choose(self, actions[control_id])

    def onAction(self, action):
        if action.getId() in (9, 10, 92, 110, 284, 513):
            self.session.choose(self, 'cancel')
        else:
            self._note_setup_activity()

    def close(self):
        self._setup_deadline = None
        timer, self._setup_timer = getattr(self, '_setup_timer', None), None
        if timer is not None:
            timer.cancel()
        super().close()

    def _note_setup_activity(self):
        if getattr(self, '_setup_deadline', None) is not None:
            self._setup_deadline = time.monotonic() + _SETUP_IDLE_SECONDS

    def _schedule_setup_timeout(self, delay):
        self._setup_timer = Timer(delay, self._check_setup_timeout)
        self._setup_timer.daemon = True
        self._setup_timer.start()

    def _check_setup_timeout(self):
        deadline = self._setup_deadline
        if deadline is None or self.session.dialog is not self:
            return
        remaining = deadline - time.monotonic()
        if remaining > 0:
            self._schedule_setup_timeout(remaining)
            return
        self.session.choose(self, 'cancel')
        if self.session.dialog is self:
            self.session.close()


class IntroSession:
    """One session for the owned playback item, driven by its progress timer."""

    def __init__(self, addon, player, series_id, title, art, is_current, seek, rewind, *,
                 intro_enabled=True, episode=None, metadata=None):
        self.addon = addon
        self.player = player
        self.intro_enabled = intro_enabled
        self.episode = episode
        self.source = 'manual'
        self.samples = 0
        self.series_id = series_id
        self.title = title
        self.episode_label = skip_episode_label(metadata or {}, addon.getLocalizedString, series_fallback=title)
        self.art = art
        self.is_current = is_current
        self.seek = seek
        self.rewind = rewind
        self.loaded = False
        self.deferred = False
        self.confirm_only = False
        self.estimated = False
        self.estimated_length = 0
        self.offer_after = None
        self.offer_armed = None
        self.next_intro = None
        self.next_recap = None
        self.segment = 'intro'
        self.seek_target = None
        self.range = None
        self.mode = None
        self.dialog = None
        self.mark = None
        self.done = False
        self.remaining = 0
        self.opening_deadline = 0
        self.opening_token = None
        self.manual_seek = False
        self.skip_requested = False
        self.seeking = False
        self.managing = False
        self.before, self.after = _timing(addon)

    def _auto_confirm(self):
        return (self.addon.getSetting(f'skip_{self.segment}_default') != 'POKRACOVAT'
                and (not self.estimated or self.addon.getSettingBool(f'skip_{self.segment}_estimate_auto')))

    def _needs_confirmation(self):
        if not self.confirm_only:
            return False
        if self.estimated:
            return not self._auto_confirm()
        return not self.addon.getSettingBool(f'skip_{self.segment}_unverified_auto')

    def close(self):
        self.done = True
        self._dismiss_dialog()

    def _dismiss_dialog(self):
        self.opening_token = None
        dialog, self.dialog = self.dialog, None
        if dialog is not None:
            try:
                dialog.close()
            except RuntimeError as exc:
                log(f'SKIP INTRO - Dialog close failed: {exc}', xbmc.LOGWARNING)

    def on_seek(self, position, offset=0):
        target, self.seek_target = self.seek_target, None
        if target is not None and abs(position - target) <= .25:
            return
        self.offer_armed = False
        if self.mode != 'offer' or self.done or self.seeking or self.range is None:
            return
        opening, closing = prompt_bounds(self.range.start, self.range.end, self.before, self.offer_after or self.after)
        if position < opening:
            self.mode = None
            self._dismiss_dialog()
        elif position >= closing or abs(offset) > 2:
            self.manual_seek = True
            self._finish_segment(position)
            log('SKIP INTRO - Offer cancelled by playback seek', xbmc.LOGINFO)

    def _open(self, mode):
        self.mode = mode
        token = self.opening_token = object()
        self.opening_deadline = time.monotonic() + 5
        Thread(target=self._run_dialog, args=(mode, token), daemon=True).start()

    def _run_dialog(self, mode, token):
        if self.done or self.opening_token is not token or not self.is_current():
            return
        try:
            suffix = '-af3' if xbmc.getSkinDir() == 'skin.arctic.fuse.3' else ''
            layout = '-setup' if mode == 'setup' else ''
            dialog = SkipIntroDialog(f'script-play_er-skip-intro{layout}{suffix}.xml',
                                     self.addon.getAddonInfo('path'), 'Default', '1080i')
            dialog.session = self
            dialog.ready = False
            if self.done or self.opening_token is not token or not self.is_current():
                return
            self.dialog = dialog
            # Keep Kodi's GUI callback loop alive on the thread owning the window.
            dialog.doModal()
        except RuntimeError as exc:
            log(f'SKIP INTRO - Dialog failed: {exc}', xbmc.LOGWARNING)
            if self.opening_token is token:
                self.close()

    def render(self):
        dialog = self.dialog
        if dialog is None or not dialog.ready:
            return
        text = self.addon.getLocalizedString
        setup = self.mode == 'setup'
        if setup:
            if self.estimated_length:
                status = text(33160)
            else:
                status = text(33126) if self.mark is None else format_position(self.mark)
        elif self._needs_confirmation():
            status = f'{text(33161 if self.estimated else 33162)}{SKIP_SEPARATOR}{ceil(self.remaining)} S'
        else:
            status = f'{text(33128 if self._auto_confirm() else 33180)} {ceil(self.remaining)} S'
            if self.estimated:
                status = f'{text(33163)}{SKIP_SEPARATOR}{status}'
        dialog.setProperty('intro.status', status)
        if setup or self.range:
            verification, source = timing_verification(
                text, self.source, estimated=self.estimated or bool(self.estimated_length),
                unverified=self.confirm_only and not self.estimated, samples=self.samples,
            )
            dialog.setProperty('intro.summary', verification if not setup or self.estimated_length else '')
            dialog.setProperty('intro.detail', source)
        if setup:
            primary = 'START' if self.mark is None else 'STOP'
            if self.estimated_length:
                primary = f'SKIP ~{round(self.estimated_length)} s'
            dialog.setProperty('intro.primary', primary)
            dialog.setProperty('intro.disable', 'DISABLE')
            dialog.setProperty('intro.settings', 'SETUP')
        else:
            opening, closing = prompt_bounds(self.range.start, self.range.end, self.before, self.offer_after or self.after)
            dialog.getControl(3014).setPercent(min(100, 100 * self.remaining / (closing - opening)))

    def choose(self, dialog, action):
        try:
            if self.done or dialog is not self.dialog or not self.is_current():
                return
            if action == 'cancel':
                self._finish_segment(self.player.getTime())
            elif action == 'settings':
                self._manage()
            elif action == 'disable':
                segment = self.segment
                self._finish_segment(self.player.getTime())
                if segment == 'recap':
                    disable_episode_skip('recap', self.episode)
                else:
                    _store().disable(self.series_id, self.title)
            elif self.mode == 'offer':
                self.skip_requested = True
                log('SKIP INTRO - SKIP selected', xbmc.LOGINFO)
            elif self.estimated_length:
                position = self.player.getTime()
                end = position + self.estimated_length
                if 0 <= position < end < self.player.getTotalTime():
                    self.range = IntroRange(position, end)
                    self.skip_requested = True
            else:
                position = self.player.getTime()
                if not self.is_current() or not isfinite(position) or position < 0:
                    return
                if self.mark is None:
                    self.mark = position
                    self.render()
                    return
                if not self.mark < position < self.player.getTotalTime():
                    xbmcgui.Dialog().notification(self.addon.getLocalizedString(33118),
                                                  self.addon.getLocalizedString(33130))
                    return
                interval = IntroRange(self.mark, position)
                if self.segment == 'recap' and self.episode:
                    _episode_store('recap').save(*self.episode, interval)
                else:
                    _store().save(self.series_id, self.title, interval)
                self._finish_segment(position)
        except (OSError, sqlite3.Error) as exc:
            _storage_error(self.addon, exc)
        except (RuntimeError, ValueError) as exc:
            log(f'SKIP INTRO - {type(exc).__name__}: {exc}', xbmc.LOGWARNING)

    def _skip(self, automatic):
        if self.done or self.seeking or self.manual_seek or self.range is None:
            return False
        self.seeking = True
        try:
            interval = self.range
            if automatic and self.estimated:
                # A conservative landing point leaves the last seconds intact.
                if interval.end - interval.start <= self.after + 3:
                    return False
                interval = IntroRange(interval.start, interval.end - 3)
            self.seek_target = interval.end
            if not self.seek(interval, automatic, self.before, self.after):
                self.seek_target = None
                return False
            self._finish_segment(interval.end)
            return True
        finally:
            self.seeking = False

    def _manage(self):
        if self.managing:
            return
        self.managing = True
        try:
            if self.segment == 'recap':
                if self.mode == 'offer' and self.episode:
                    self._start_marking()
                elif self.episode:
                    gui = xbmcgui.Dialog()
                    _manage_series(gui, self.addon.getLocalizedString,
                                   _episode_store('recap'), self.episode, kind='recap')
                return
            result = manage_intro(self.addon, (self.series_id, self.title), offer=self.mode == 'offer')
            if self.done or not self.is_current():
                self.close()
                return
            if self.mode == 'offer':
                if result != 'edit':
                    self._finish_segment(self.player.getTime())
                    return
                self._start_marking()
                return
            self.before, self.after = _timing(self.addon)
            interval, enabled = _store().read(self.series_id)
            if not enabled or interval != self.range:
                self.close()
        finally:
            self.managing = False

    def _start_marking(self):
        self.mode = 'setup'
        self.mark = None
        self.estimated_length = 0
        self._dismiss_dialog()
        self.rewind(self.range)
        self._open('setup')

    def remeasure(self, kind='intro'):
        if not self.is_current() or (kind == 'recap' and not self.episode):
            return
        self._dismiss_dialog()
        self.done = False
        self.intro_enabled = True
        self.loaded = True
        self.mark = None
        self.skip_requested = False
        self.manual_seek = False
        self.deferred = False
        self.confirm_only = False
        self.estimated = False
        self.estimated_length = 0
        self.offer_after = None
        self.offer_armed = None
        self.next_intro = self.next_recap = None
        self.segment = kind
        self.source = 'manual'
        self.range = None
        self.seek_target = None
        self.before, self.after = _recap_timing(self.addon) if kind == 'recap' else _timing(self.addon)
        self._open('setup')

    def check_reset(self, owner, position):
        window = xbmcgui.Window(10000)
        raw = window.getProperty(_RESET_PROPERTY)
        if not raw:
            return False
        try:
            requested_owner, path, expires, _, *target = json.loads(raw)
            kind = target[0] if target else 'intro'
            valid = (kind in ('intro', 'recap') and requested_owner == owner and path == stream_key(self.player.getPlayingFile())
                     and time.monotonic() <= expires and self.is_current())
        except (RuntimeError, TypeError, ValueError):
            valid = False
        if valid and position > 2:
            return True
        if window.getProperty(_RESET_PROPERTY) != raw:
            return False
        window.clearProperty(_RESET_PROPERTY)
        if valid:
            self.remeasure(kind)
        return valid

    def begin(self, *, defer=False):
        """Show first-time marking as soon as the episode is identified."""
        if self.done or self.loaded or not self.is_current():
            return
        self.loaded = True
        self.deferred = defer
        if self.intro_enabled:
            try:
                self.range, enabled = _store().read(self.series_id)
                self.intro_enabled = enabled
            except (OSError, ValueError, sqlite3.Error) as exc:
                log(f'SKIP INTRO - {type(exc).__name__}: {exc}', xbmc.LOGWARNING)
                self.intro_enabled = False
        if not self.intro_enabled and not defer:
            self.close()
        elif self.range is None and not defer:
            self._offer_manual_setup()

    def _offer_manual_setup(self):
        if self.addon.getSettingBool('skip_intro_skip_manual'):
            self.close()
        else:
            self._open('setup')

    def _finish_segment(self, position):
        next_intro, next_recap = self.next_intro, self.next_recap
        if self.done or (next_intro is None and next_recap is None):
            self.close()
            return 15
        self._dismiss_dialog()
        self.next_intro = self.next_recap = None
        self.mode = None
        self.manual_seek = False
        self.skip_requested = False
        self.offer_after = None
        self.offer_armed = None
        self.confirm_only = False
        self.estimated = False
        if next_recap is not None:
            recap, initial_position = next_recap
            if position * 1000 >= recap.end or not self.addon.getSettingBool('enable_skip_recap'):
                self.close()
            else:
                self._use_recap(recap, position, initial_position)
        else:
            decision, self.range, initial_position = next_intro
            self.segment = 'intro'
            self.before, self.after = _timing(self.addon)
            self.deferred = True
            self.use_automatic(decision, position, initial_position)
        return 15 if self.done else .25

    def _use_recap(self, recap, position, initial_position):
        self.segment = 'recap'
        self.source = recap.source
        self.samples = recap.samples
        self.before, self.after = _recap_timing(self.addon)
        self.range = IntroRange(recap.start / 1000, recap.end / 1000)
        self.confirm_only = recap.confirm or recap.kind == 'estimate'
        self.estimated = recap.kind == 'estimate'
        self._prepare_timing(position, initial_position)

    def _prepare_timing(self, position, initial_position):
        if self.range is None:
            return
        if self.after == 0:
            # The first playback sample can already be past a marker at 00:00.
            if self.offer_armed is None:
                self.offer_armed = initial_position <= (self.range.start or 1)
        elif (self.offer_armed is not False
              and initial_position < self.range.start + self.after <= position < self.range.end):
            # Give an early episode a prompt even if lookup ran through its opening window.
            self.offer_after = position - self.range.start + self.after

    def use_automatic(self, decision, position, initial_position, *, recap=None):
        if not self.deferred or self.done:
            return
        self.deferred = False
        self.source = decision.source if decision else 'manual'
        self.samples = decision.samples if decision else 0
        intro = self.range if decision is None else None
        if decision and decision.kind in ('exact', 'estimate'):
            intro = IntroRange(decision.start / 1000, decision.end / 1000)
        if not self.intro_enabled:
            intro = None
        if recap and recap.kind in ('exact', 'estimate') and position * 1000 < recap.end:
            if intro is None or recap.end <= round(intro.start * 1000):
                self.next_intro = decision, self.range, initial_position
                self._use_recap(recap, position, initial_position)
                return
            if round(intro.end * 1000) <= recap.start:
                self.next_recap = recap, initial_position
        if not self.intro_enabled or (decision and decision.kind in ('absent', 'protected')):
            self.close()
            return
        if decision and decision.kind in ('exact', 'estimate'):
            self.range = IntroRange(decision.start / 1000, decision.end / 1000)
            self.confirm_only = decision.confirm
            self.estimated = decision.kind == 'estimate'
        elif decision and decision.kind == 'length':
            # Leave a little of the sequence at the end if the estimate is long.
            self.estimated_length = max(2, decision.end / 1000 - 3)
            self._open('setup')
        elif self.range is None:
            self._offer_manual_setup()
        self._prepare_timing(position, initial_position)

    def update(self, position, duration):
        """Return the requested next progress interval, bounded by the player."""
        if self.done or self.managing or self.deferred:
            return 15
        if not self.is_current():
            self.close()
            return 15
        self.begin()
        if self.done:
            return 15
        if self.mode != 'setup' and self.addon.getSetting(f'enable_skip_{self.segment}') == 'false':
            return self._finish_segment(position)

        zero_due = False
        if self.after == 0 and self.range is not None and self.mode != 'setup':
            start = self.range.start
            if position < start:
                self.offer_armed = True
            elif self.offer_armed is None:
                self._prepare_timing(position, position)
            zero_due = self.offer_armed and start <= position < self.range.end < duration

        dialog = self.dialog
        if not zero_due and dialog is None and self.opening_token is not None:
            if time.monotonic() < self.opening_deadline:
                return .25
            return self._finish_segment(position)
        if not zero_due and dialog is not None and (
            (self.mode == 'setup' and dialog.ready
             and not xbmc.getCondVisibility(f'Window.IsVisible({dialog.window_id})'))
            or (not dialog.ready and time.monotonic() >= self.opening_deadline)
        ):
            return self._finish_segment(position)
        if self.mode == 'setup':
            if self.estimated_length and self.skip_requested:
                if position >= self.range.end:
                    self.close()
                elif not self._skip(automatic=False):
                    return .25
                return 15
            return 1 if dialog is not None and not dialog.ready or self.estimated_length else 15
        state, delay = intro_delay(self.range, position, duration, before=self.before,
                                   after=self.offer_after or self.after)
        if state == 'skip' and self.after > 0 and self.offer_armed and self.mode != 'offer':
            # A late progress sample can jump over a short prompt entirely.
            self.offer_after = position - self.range.start + self.after
            state, delay = intro_delay(self.range, position, duration, before=self.before,
                                       after=self.offer_after)
        if self.skip_requested and state in ('offer', 'skip'):
            return 15 if self._skip(automatic=False) and self.done else .25
        if state == 'offer':
            self.remaining = delay
            if dialog is None:
                self._open('offer')
            else:
                self.render()
            return max(0.1, min(1, delay))
        if state == 'wait':
            # Small clock corrections can briefly move back before the window.
            self.offer_armed = True
            return max(0.1, min(15, delay))
        timeout_due = zero_due if self.after == 0 else dialog is not None
        if state == 'skip' and timeout_due:
            # Opening the Kodi window is asynchronous. Let it finish before
            # considering the timeout action, within the opening deadline above.
            if not zero_due and not dialog.ready:
                return .25
            if self._needs_confirmation():
                log('SKIP INTRO - Timeout: segment requires confirmation', xbmc.LOGINFO)
            elif not self._auto_confirm():
                log('SKIP INTRO - Timeout: configured to continue', xbmc.LOGINFO)
            else:
                if xbmc.getCondVisibility('Player.Paused'):
                    return 1
                return 15 if self._skip(automatic=True) and self.done else .25
        return self._finish_segment(position)
