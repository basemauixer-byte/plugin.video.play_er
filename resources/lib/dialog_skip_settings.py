"""Playback skip settings using the Stream Dashboard controls and theme."""
import sqlite3

import xbmc
import xbmcaddon
import xbmcgui

from resources.lib.utils_settings import get_setting_int_with_bounds, get_setting_str
from resources.lib.utils_theme import apply_dialog_theme


class SkipSettingsDialog(xbmcgui.WindowXMLDialog):
    TOGGLES = {
        101: ('enable_skip_intro', 33184),
        104: ('skip_intro_estimate_auto', 33187),
        108: ('skip_intro_unverified_auto', 33197),
        109: ('skip_intro_skip_manual', 33245),
        201: ('enable_skip_recap', 33184),
        203: ('skip_recap_estimate_auto', 33187),
        206: ('skip_recap_unverified_auto', 33197),
        301: ('enable_skip_credits', 33184),
        304: ('skip_credits_estimate_auto', 33187),
        308: ('skip_credits_unverified_auto', 33197),
        309: ('skip_credits_manual_fallback', 33239),
    }
    CHOICES = {
        207: ('skip_recap_mode', 33185, 'AUTOMATIC', 'MANUAL', 33203, 33204),
        102: ('skip_intro_mode', 33185, 'AUTOMATIC', 'MANUAL', 33203, 33204),
        103: ('skip_intro_default', 33186, 'PRESKOCIT', 'POKRACOVAT', 33196, 33202),
        202: ('skip_recap_default', 33186, 'PRESKOCIT', 'POKRACOVAT', 33196, 33202),
        302: ('skip_credits_mode', 33185, 'AUTOMATIC', 'MANUAL', 33203, 33204),
        303: ('skip_credits_default', 33186, 'PRESKOCIT', 'POKRACOVAT', 33196, 33202),
    }
    TIMES = {
        105: ('skip_intro_before', 33188, 2, 0, 60, 1),
        106: ('skip_intro_after', 33189, 0, 0, 60, 1),
        204: ('skip_recap_before', 33188, 2, 0, 60, 1),
        205: ('skip_recap_after', 33189, 0, 0, 60, 1),
        305: ('skip_credits_before', 33188, 5, 0, 60, 1),
        306: ('skip_credits_autoclose', 33189, 0, 0, 60, 1),
    }

    def __init__(self, *args):
        super().__init__()
        self.addon = xbmcaddon.Addon('plugin.video.play_er')
        self.next_action = None
        self.recap_status = ''
        self._values = {}

    def onInit(self):
        apply_dialog_theme(self)
        self.setProperty('play_er.recap_status', self.recap_status)
        for control_id in (*self.TOGGLES, *self.CHOICES):
            self._update_button(control_id)
        for control_id, (key, label, default, minimum, maximum, step) in self.TIMES.items():
            value = get_setting_int_with_bounds(self.addon, key, default, minimum, maximum)
            self.getControl(control_id).setInt(value, minimum, step, maximum)
            self._values[control_id] = value
            self._time_label(control_id, label, value)

    def _time_label(self, control_id, label, value):
        text = self.addon.getLocalizedString(label)
        self.getControl(control_id + 500).setLabel(f'[B]{text}  [COLOR limegreen]{value} S[/COLOR][/B]')

    def _update_button(self, control_id):
        if control_id in self.TOGGLES:
            key, label = self.TOGGLES[control_id]
            active = self.addon.getSettingBool(key)
            value = 'ON' if active else 'OFF'
            color = 'limegreen' if active else 'red'
        else:
            key, label, first, second, first_label, second_label = self.CHOICES[control_id]
            selected = second if get_setting_str(self.addon, key, first) == second else first
            value = self.addon.getLocalizedString(first_label if selected == first else second_label)
            highlighted = 'AUTOMATIC' if key.endswith('_mode') else first
            color = 'limegreen' if selected == highlighted else 'orange'
        text = self.addon.getLocalizedString(label)
        self.getControl(control_id).setLabel(f'[B]{text} : [COLOR {color}]{value}[/COLOR][/B]')

    def _save_slider(self, control_id):
        if control_id not in self._values:
            return
        value = self.getControl(control_id).getInt()
        if value != self._values[control_id]:
            key, label, *_ = self.TIMES[control_id]
            self.addon.setSettingInt(key, value)
            self._values[control_id] = value
            self._time_label(control_id, label, value)

    def onClick(self, control_id):
        if control_id in self.TOGGLES:
            key, _ = self.TOGGLES[control_id]
            self.addon.setSettingBool(key, not self.addon.getSettingBool(key))
            self._update_button(control_id)
        elif control_id in self.CHOICES:
            key, _, first, second, *_ = self.CHOICES[control_id]
            value = first if get_setting_str(self.addon, key, first) != first else second
            self.addon.setSetting(key, value)
            self._update_button(control_id)
        elif control_id in (501, 502):
            self.next_action = 'manage' if control_id == 502 else 'stream'
            self.close()
        else:
            self._save_slider(control_id)

    def onAction(self, action):
        if action.getId() in (9, 10, 92, 110, 284, 513):
            self.close()
        else:
            try:
                self._save_slider(self.getFocusId())
            except RuntimeError:
                pass


def show_skip_settings(addon):
    from resources.lib.dialog_skip_intro import _episode_store, manage_skip_marks

    while True:
        dialog = SkipSettingsDialog('script-play_er-dialog_skip_settings.xml',
                                    addon.getAddonInfo('path'), 'Default', '1080i')
        try:
            count = sum(interval is not None
                        for kind in ('intro', 'recap', 'credits')
                        for _, _, interval, _ in _episode_store(kind).series())
            status = f'[COLOR limegreen]{count}[/COLOR]'
        except (OSError, sqlite3.Error, ValueError):
            status = '—'
        dialog.recap_status = f'{addon.getLocalizedString(33248)} : {status}'
        dialog.doModal()
        action = dialog.next_action
        del dialog
        if action != 'manage':
            return action
        xbmc.sleep(300)
        if manage_skip_marks(addon):
            return None
