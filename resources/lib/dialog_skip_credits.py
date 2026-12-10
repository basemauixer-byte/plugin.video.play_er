"""Credits transition using the shared PLAY.ER skip prompt."""
import math
import threading
import time

import xbmc
import xbmcgui

from resources.lib.skip_intro import skip_episode_label
from resources.lib.utils_logging import log


class SkipCreditsDialog(xbmcgui.WindowXMLDialog):
    def __init__(self, *args, **kwargs):
        super().__init__()
        self.result = None
        self.ready = threading.Event()
        self._result_lock = threading.Lock()
        self.deadline = None
        self._initial_focus_pending = True

    def configure(self, meta, addon, timeout, default_action, is_current, *,
                  estimated, playback_remaining, window_length):
        self.meta = meta
        self.addon = addon
        self.timeout = max(0, timeout if window_length is None else window_length)
        self.default_action = 'PRESKOCIT' if default_action == 'PRESKOCIT' else 'POKRACOVAT'
        self.is_current = is_current
        self.estimated = estimated
        self.playback_remaining = playback_remaining

    def onInit(self):
        meta = self.meta
        art = meta.get('art') or {}
        still = meta.get('credits_still')
        image = f'https://image.tmdb.org/t/p/w780{still}' if still else ''
        landscape = image or art.get('tvshow.landscape') or art.get('landscape') or meta.get('landscape') or ''
        self.setProperty('play_er.episode_label', skip_episode_label(meta, self.addon.getLocalizedString))
        self.setProperty('thumb', landscape)
        self.setProperty('landscape', landscape)
        self.setProperty('poster', art.get('tvshow.poster') or meta.get('poster') or '')
        self.setProperty('fanart', art.get('tvshow.fanart') or meta.get('fanart') or '')
        text = self.addon.getLocalizedString
        self.setProperty('play_er.timeout_action', text(33128 if self.default_action == 'PRESKOCIT' else 33180))
        self.setProperty('play_er.estimated', text(33163) if self.estimated else '')
        self.setProperty('remaining', str(math.ceil(self.timeout)))
        self.getControl(3014).setPercent(100 if self.timeout else 0)
        self.setFocusId(3012)
        self.deadline = time.monotonic() + self.timeout
        self.window_id = xbmcgui.getCurrentWindowDialogId()
        self.ready.set()

    def finish(self, result):
        with self._result_lock:
            if self.result is not None:
                return
            self.result = result
        self.close()

    def tick(self, now):
        if self.result is not None:
            return
        if not self.is_current():
            self.finish('POKRACOVAT')
            return
        # onInit runs while AF3 is closing the previous video OSD. Recover
        # missing focus once after the first frames, never steal a valid selection
        # or focus from another dialog opened above this one.
        if (self._initial_focus_pending and self.ready.is_set()
                and now >= self.deadline - self.timeout + 0.2
                and xbmcgui.getCurrentWindowDialogId() == self.window_id):
            try:
                focused = self.getFocusId()
            except RuntimeError:
                focused = -1
            if focused not in (3012, 3013, 3015):
                self.setFocusId(3012)
            self._initial_focus_pending = False
        remaining = max(0, self.playback_remaining() if self.playback_remaining else self.deadline - now)
        self.setProperty('remaining', str(math.ceil(remaining)))
        self.getControl(3014).setPercent(min(100, 100 * remaining / self.timeout) if self.timeout else 0)
        if remaining <= 0 and not (
                (self.playback_remaining or self.timeout == 0) and xbmc.getCondVisibility('Player.Paused')):
            self.finish(self.default_action)

    def onClick(self, controlId):
        if controlId == 3012:
            self.finish('PRESKOCIT')
        elif controlId == 3015:
            self.finish('MENU')
        elif controlId == 3013:
            self.finish('POKRACOVAT')

    def onAction(self, action):
        if action.getId() in (3, 9, 10, 13, 92, 110, 284, 513):
            self.finish('POKRACOVAT')


def show_skip_credits(meta, addon, timeout, default_action, is_current, *,
                      estimated=False, playback_remaining=None, window_length=None):
    """Wait for UI choice without pausing playback; never act on another item."""
    default_action = 'PRESKOCIT' if default_action == 'PRESKOCIT' else 'POKRACOVAT'

    def zero_timeout_due():
        return (timeout == 0 and (playback_remaining is None or playback_remaining() <= 0)
                and not xbmc.getCondVisibility('Player.Paused'))

    if not is_current():
        return 'POKRACOVAT'
    if zero_timeout_due():
        return default_action if is_current() else 'POKRACOVAT'

    af3 = xbmc.getSkinDir() == 'skin.arctic.fuse.3'
    filename = 'script-play_er-skip-credits-af3.xml' if af3 else 'script-play_er-skip-credits.xml'
    dialog = SkipCreditsDialog(filename, addon.getAddonInfo('path'), 'Default', '1080i')
    dialog.configure(meta, addon, timeout, default_action, is_current, estimated=estimated,
                     playback_remaining=playback_remaining, window_length=window_length)
    monitor = xbmc.Monitor()
    try:
        if not is_current():
            return 'POKRACOVAT'
        dialog.show()
        startup_deadline = time.monotonic() + 5
        while not dialog.ready.is_set():
            if zero_timeout_due():
                return default_action if is_current() and dialog.result is None else 'POKRACOVAT'
            if monitor.waitForAbort(0.05) or not is_current() or time.monotonic() >= startup_deadline:
                return 'POKRACOVAT'
        if dialog.result is None:
            if zero_timeout_due():
                return default_action if is_current() else 'POKRACOVAT'
            if timeout > 0 and playback_remaining is not None and playback_remaining() <= 0:
                return 'POKRACOVAT'
        window_id = dialog.window_id
        while dialog.result is None:
            if monitor.abortRequested() or not is_current():
                return 'POKRACOVAT'
            if not xbmc.getCondVisibility(f'Window.IsVisible({window_id})'):
                return 'POKRACOVAT'
            dialog.tick(time.monotonic())
            if dialog.result is None and monitor.waitForAbort(0.1):
                return 'POKRACOVAT'
        if dialog.result == 'MENU':
            # Open the database manager after the playback prompt closes.
            dialog.close()
            if not monitor.waitForAbort(0.3) and is_current():
                from resources.lib.dialog_skip_intro import manage_skip_marks
                manage_skip_marks(addon, 'credits')
            return 'POKRACOVAT'
        return dialog.result if is_current() else 'POKRACOVAT'
    except Exception as exc:
        log(f'SKIP CREDITS - Dialog error: {exc}', xbmc.LOGWARNING)
        return 'POKRACOVAT'
    finally:
        dialog.close()
