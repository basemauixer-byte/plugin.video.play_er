"""Kodi's quick settings and local preview for episode notifications."""
import datetime
import html
import io
import json
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree as ET

import xbmcaddon
import xbmcgui

from episode_availability import EPISODE_WATCH_PATH, STATUS_PROPERTY, Runtime, Settings
from resources.lib.telegram_bot import RICH_REJECTION, card_banner, credentials, request
from resources.lib.telegram_episode_menu import DEMO_EPISODE
from resources.lib.telegram_templates import TEXT, account_report, backup_caption, language, render, rich_card
from resources.lib.utils_theme import apply_dialog_theme


SETTING_IDS = (
    'episode_watch_enabled', 'episode_watch_source', 'episode_watch_mode',
    'episode_watch_provider', 'episode_watch_kodi', 'episode_watch_telegram',
    'episode_watch_telegram_style', 'episode_watch_telegram_menu', 'episode_watch_telegram_play',
    'episode_watch_pause',
)
TELEGRAM_SETTINGS = ('episode_watch_telegram_style', 'episode_watch_telegram_menu',
                     'episode_watch_telegram_play')
BACK_ACTIONS = (9, 10, 92, 110, 284, 513)


@dataclass(frozen=True)
class PanelSetting:
    key: str
    label: int
    default: str
    options: tuple

    def value(self, addon):
        value = addon.getSetting(self.key)
        return value if any(value == choice for choice, _ in self.options) else self.default

    def save(self, addon, value):
        if not any(value == choice for choice, _ in self.options):
            return False
        addon.setSetting(self.key, value)
        return True


def controls(path):
    category = ET.parse(path).find(".//category[@id='episode_watch']")
    rows = []
    for key in SETTING_IDS:
        node = category.find(f".//setting[@id='{key}']")
        if node.get('type') == 'boolean':
            options = (('false', 35640), ('true', 35641))
        else:
            options = tuple((option.text, int(option.get('label')))
                            for option in node.findall('constraints/options/option'))
        rows.append(PanelSetting(key, int(node.get('label')), node.findtext('default'), options))
    return rows


def open_dashboard():
    addon = xbmcaddon.Addon('plugin.video.play_er')
    dialog = TelegramDashboardXML('script-play_er-dialog_telegram.xml',
                                  addon.getAddonInfo('path'), 'Default', '1080i')
    dialog.doModal()
    detailed = dialog.detailed
    del dialog
    if detailed:
        addon.openSettings()


class TelegramDashboardXML(xbmcgui.WindowXMLDialog):
    def __new__(cls, filename, script_path, skin, resolution):
        return super().__new__(cls, filename, script_path, skin, resolution)

    def __init__(self, filename, script_path, skin, resolution):
        super().__init__()
        self.addon = xbmcaddon.Addon('plugin.video.play_er')
        self.rows = controls(Path(self.addon.getAddonInfo('path')) / 'resources/settings.xml')
        self.visible_rows = []
        self.items = []
        self.preview_phase = 'available'
        self.detailed = False

    def localized(self, ident):
        text = self.addon.getLocalizedString(ident)
        if not text and 35656 <= ident <= 35666:
            # Kodi can retain the previous add-on's PO strings after an in-place update.
            locale = 'cs_cz' if language(self.addon) == 'cs' else 'en_gb'
            path = (Path(self.addon.getAddonInfo('path')) / 'resources/language'
                    / f'resource.language.{locale}' / 'strings.po')
            match = re.search(rf'^msgctxt "#{ident}"\nmsgid ("[^\n]*")\nmsgstr ("[^\n]*")$',
                              path.read_text(encoding='utf-8'), re.M)
            if match:
                text = json.loads(match[2]) or json.loads(match[1])
        return re.sub(r'\[/?(?:B|COLOR(?: [^\]]+)?)\]', '',
                      text).strip().lstrip('►').strip()

    def onInit(self):
        apply_dialog_theme(self)
        for control, label in ((2014, 35656), (2015, 35657), (2016, 35660)):
            self.getControl(control).setLabel(self.localized(label))
        self.refresh()
        self.setFocusId(1000)

    def refresh(self, selected=None):
        config = Settings.from_addon(self.addon)
        self.visible_rows = [
            row for row in self.rows
            if (row.key in SETTING_IDS[:2] or config.enabled)
            and (row.key not in TELEGRAM_SETTINGS or 'telegram' in config.channels)
            and (row.key != 'episode_watch_telegram_play' or config.telegram_menu)
        ]
        listing = self.getControl(1000)
        listing.reset()
        self.items = [
            xbmcgui.ListItem(label=self.localized(row.label),
                             label2=self.localized(dict(row.options)[row.value(self.addon)]))
            for row in self.visible_rows
        ]
        listing.addItems(self.items)
        if selected is not None:
            selection = next((i for i, row in enumerate(self.visible_rows) if row.key == selected), 0)
            listing.selectItem(selection)
        self.getControl(2001).setText(self.status_text(config))
        self.getControl(2002).setText(self.preview_text(config))

    def status_text(self, config):
        if not config.enabled:
            return self.localized(35642)
        raw = xbmcgui.Window(10000).getProperty(STATUS_PROPERTY)
        try:
            snapshot = json.loads(raw) if raw else {}
            if snapshot.get('config') != repr(config):
                return self.localized(35643)
        except (ValueError, AttributeError):
            return self.localized(35643)

        def stamp(key):
            value = snapshot.get(key)
            return datetime.datetime.fromtimestamp(value).strftime('%d.%m. %H:%M') if value else '—'

        return '\n'.join((f'{config.source.upper()} · {config.provider.upper()}',
                          f'{self.localized(35644)}  {stamp("last_run")}',
                          f'{self.localized(35645)}  {stamp("next_run")}',
                          f'{self.localized(35646)}  {snapshot.get("pending", 0)}'))

    def sample_episode(self):
        return {
            **DEMO_EPISODE,
            'title': self.localized(35647),
            'still_path': '/ydlY3iPfeOAvu8gVqrxPoMvzNCn.jpg',
            'backdrop_path': '/tsRy63Mu5cu8etL1X7ZLyf7UP1M.jpg',
            'poster_path': '/ggFHVNu6YYI5L9pCfOacjizRGt.jpg',
            'source_labels': ['[1.4 GB] Breaking Bad S01E01 · 1080P',
                              '[680 MB] Breaking Bad S01E01 · 720P'],
            'share_query': 'Breaking Bad S01E01',
            'test': True,
        }

    def preview_text(self, config):
        code = language(self.addon)
        card = render(TEXT[code], self.sample_episode(), 'S01E01', self.preview_phase, config.provider)
        return html.unescape(re.sub(r'</?(?:b|i|code)>', '', card))

    def send_test(self, session):
        import xbmcvfs

        destination = credentials(self.addon)
        if not all(destination):
            return False
        runtime = Runtime(self.addon, lambda: False, xbmcvfs.translatePath(EPISODE_WATCH_PATH))
        settings = Settings.from_addon(self.addon)
        return bool(runtime.notify(session, self.sample_episode(), self.preview_phase, 'telegram', settings,
                                   lambda: credentials(self.addon) == destination))

    def send_demo(self, session, kind):
        token, chat = credentials(self.addon)
        if not token or not chat:
            return False
        common = {'chat_id': chat, 'disable_notification': True}
        banner = card_banner(self.addon)
        if kind == 'report':
            sample = {'db_name': 'PLAY.ER-DEMO', 'db_user': 'demo-user',
                      'db_host': '192.0.2.1', 'db_port': '3306'}
            message = account_report(lambda key: sample.get(key, 'DEMO'))
            legacy_method, field, files = 'sendMessage', 'text', None
        else:
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as output:
                output.writestr('README.txt', self.localized(35665) + '\n')
            message = backup_caption(
                datetime.datetime.now().strftime('%Y-%m-%d %H:%M'), 0, 1)
            files = {'document': ('PLAY.ER-TEST.zip', archive.getvalue(), 'application/zip')}
            legacy_method, field = 'sendDocument', 'caption'
        rich_files = {**(files or {}), 'photo': banner} if banner else files
        status, result = request(session, token, 'sendRichMessage',
                                 rich_message=rich_card(message, attachments=rich_files or ()),
                                 files=rich_files, **common)
        if status in RICH_REJECTION:
            status, result = request(session, token, legacy_method, parse_mode='HTML',
                                     files=files, **common, **{field: message})
        return status == 200 and result.get('ok') is True

    def show_delivery_result(self):
        import requests

        dialog = xbmcgui.Dialog()
        if not all(credentials(self.addon)):
            dialog.ok('TELEGRAM', self.localized(35653))
            return
        tests = [xbmcgui.ListItem(label=self.localized(i)) for i in (35661, 35662, 35663)]
        choice = dialog.select(self.localized(35650), tests, useDetails=True)
        if choice not in (0, 1, 2):
            return
        try:
            with requests.Session() as session:
                sent = self.send_test(session) if choice == 0 else self.send_demo(
                    session, 'report' if choice == 1 else 'backup')
        except (requests.RequestException, ValueError):
            sent = False
        dialog.ok('TELEGRAM', self.localized(35651 if sent else 35652))

    def configure_backup(self):
        dialog = xbmcgui.Dialog()
        heading = self.localized(35660)
        path = Path(self.addon.getAddonInfo('path')) / 'resources/settings.xml'
        xml = ET.parse(path)
        slots = []
        for prefix, browse_type in (('backup_path_', 0), ('backup_file_', 1)):
            for index in range(1, 6):
                key = f'{prefix}{index}'
                node = xml.find(f".//setting[@id='{key}']")
                label = self.localized(int(node.get('label')))
                slots.append((key, browse_type, label, self.addon.getSetting(key)))
        choice = dialog.select(heading, [xbmcgui.ListItem(label=label, label2=value or '—')
                                         for _, _, label, value in slots], useDetails=True)
        if not 0 <= choice < len(slots):
            return
        key, browse_type, label, old = slots[choice]
        options = [self.localized(35664)]
        if old:
            options.append(self.localized(35666))
        action = dialog.select(label, options)
        if action == 0:
            selected = dialog.browseSingle(browse_type, label, 'files', '', False, False, old)
            if selected and selected != old:
                self.addon.setSetting(key, selected)
        elif action == 1 and old:
            self.addon.setSetting(key, '')

    def send_account_or_backup(self, control_id):
        import xbmc

        if not all(credentials(self.addon)):
            xbmcgui.Dialog().ok('TELEGRAM', self.localized(35653))
            return
        action, prompt = {2014: ('send_accounts', 35658), 2015: ('backup_settings', 35659)}[control_id]
        if xbmcgui.Dialog().yesno('TELEGRAM', self.localized(prompt)):
            xbmc.executebuiltin(f'RunPlugin(plugin://plugin.video.play_er/?action={action})')

    def onClick(self, control_id):
        if control_id == 1000:
            index = self.getControl(1000).getSelectedPosition()
            if not 0 <= index < len(self.visible_rows):
                return
            row = self.visible_rows[index]
            values, labels = zip(*row.options)
            if values == ('false', 'true'):
                value = 'false' if row.value(self.addon) == 'true' else 'true'
            else:
                choice = xbmcgui.Dialog().select(self.localized(row.label),
                                                [self.localized(label) for label in labels],
                                                preselect=values.index(row.value(self.addon)))
                if choice < 0:
                    return
                value = values[choice]
            row.save(self.addon, value)
            self.refresh(row.key)
        elif control_id == 2010:
            self.preview_phase = 'release' if self.preview_phase == 'available' else 'available'
            config = Settings.from_addon(self.addon)
            self.getControl(2001).setText(self.status_text(config))
            self.getControl(2002).setText(self.preview_text(config))
        elif control_id == 2011:
            self.detailed = True
            self.close()
        elif control_id == 2012:
            self.close()
        elif control_id == 2013:
            self.show_delivery_result()
        elif control_id in (2014, 2015):
            self.send_account_or_backup(control_id)
        elif control_id == 2016:
            self.configure_backup()

    def onAction(self, action):
        if action.getId() in BACK_ACTIONS:
            self.close()
