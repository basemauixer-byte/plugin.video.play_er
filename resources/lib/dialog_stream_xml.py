# -*- coding: utf-8 -*-

##############################################################################
#
# Addon: plugin.video.play_er
# Module: dialog_stream_xml.py
# Author: Mau!X ER
# Created on: 22.05.2026
# Last edit on: 24.05.2026
# License: AGPL v.3 https://www.gnu.org/licenses/agpl-3.0.html
#
##############################################################################

import xbmc
import xbmcgui
import xbmcaddon

from resources.lib.utils_logging import log

from resources.lib.utils_theme import apply_dialog_theme



ACTION_PREVIOUS_MENU = [9, 92, 110, 284, 513]



class StreamDashboardXML(xbmcgui.WindowXMLDialog):
    BANDWIDTH_SLIDER = 3005
    BANDWIDTH_SETTING = 'max_bandwidth_mbps'
    BANDWIDTH_MAX = 100
    BANDWIDTH_STEP = 5

    SIMILARITY_SETTING = 'auto_prediction_min_similarity'
    SIMILARITY_MIN = 30
    SIMILARITY_MAX = 95
    SIMILARITY_STEP = 5
    SIMILARITY_SLIDER = 4105
    SIZE_SLIDER = 4107
    SIZE_SETTING = 'auto_prediction_size_tolerance'

    BOOLEAN_REQUIREMENTS = {
        3008: ('enable_auto_downgrade',),
        4102: ('auto_prediction_enable',),
        4103: ('auto_prediction_enable', 'auto_prediction_stop_on_no_match'),
        SIMILARITY_SLIDER: ('auto_prediction_enable',),
        SIZE_SLIDER: ('auto_prediction_enable',),
    }

    PREDICTION_SETTINGS = {
        4101: ('auto_prediction_enable', 'POVOLIT PREDIKCI NÁZVŮ'),
        4102: ('auto_prediction_stop_on_no_match', 'NESHODA UKONČÍ PLAYLIST'),
        4103: ('auto_prediction_manual_on_stop', 'POVOLIT MANUÁLNÍ VÝBĚR'),
    }


    def __new__(cls, xmlFilename, scriptPath, defaultSkin='Default', defaultRes='1080i', **kwargs):
        return super(StreamDashboardXML, cls).__new__(cls, xmlFilename, scriptPath, defaultSkin, defaultRes)

    def __init__(self, xmlFilename, scriptPath, defaultSkin='Default', defaultRes='1080i', **kwargs):
        super().__init__()
        self.addon = xbmcaddon.Addon(id="plugin.video.play_er")
        self.streams = kwargs.get('streams', {})
        self.selected_url = None
        self.next_action = None
        self.slider_updating = False
        self._slider_positions = {}
        
        # --- Ochrana listu před GC uvolněním v paměti

        self.list_items = []
        
        # --- Ochrana proti vícenásobnému spuštění z Kodi jádra

        self._init_done = False
        log("DIALOG_XML - Inicializace třídy dokončena", xbmc.LOGDEBUG)



    def onInit(self):
        apply_dialog_theme(self)
        if not self._init_done:
            log("DIALOG_XML - onInit SPUŠTĚN  ( PRVNÍ BĚH )", xbmc.LOGINFO)
            self.populate_streams()
            self.update_setting_labels()
            
            try:
                current_bw = self._get_slider_int(self.BANDWIDTH_SETTING, 0)
                if 0 < current_bw < self.BANDWIDTH_STEP:
                    current_bw = self.BANDWIDTH_STEP
                self._set_bandwidth_slider(self._bandwidth_step(current_bw))

                current_tol = self._get_slider_int("downgrade_tolerance", 5)
                current_tol = min(15, current_tol) if current_tol >= 2 else 5
                percent_tol = ((current_tol - 2) / 13.0) * 100
                self._set_slider_percent(3008, percent_tol)
                self.getControl(3007).setLabel(f"[B]TOLERANCE LAGOVÁNÍ : [COLOR limegreen]{current_tol}[/COLOR] [COLOR orange]SEKUND[/COLOR][/B]")
            except Exception as e:
                log(f"DIALOG_XML - Chyba při nastavení slideru : {e}", xbmc.LOGWARNING)
            self._init_continue_slider()
            value = self._similarity_step(self._get_slider_int(self.SIMILARITY_SETTING, 60))
            self._set_similarity_slider(value)
            self._set_size_slider(100 - self._get_slider_int(self.SIZE_SETTING, 40))
            self._init_done = True
        else:
            log("DIALOG_XML - onInit SPUŠTĚN OPAKOVANĚ  ( IGNOROVÁNO )", xbmc.LOGDEBUG)



    def _get_slider_int(self, key, default):
        try:
            return int(self.addon.getSetting(key))
        except (ValueError, TypeError, RuntimeError):
            return default

    def _set_slider_percent(self, control_id, percent):
        self.getControl(control_id).setPercent(percent)
        self._slider_positions[control_id] = percent

    def _get_continue_count(self):
        try:
            value = int(self.addon.getSetting("continue_episodes_count"))
        except (ValueError, TypeError):
            value = 3
        return max(1, min(10, value))

    def _init_continue_slider(self):
        value = self._get_continue_count()
        self._set_slider_percent(3010, (value - 1) * 100.0 / 9)
        self.getControl(3009).setLabel(f"[B]POČET NÁSLEDUJÍCÍCH EPIZOD : [COLOR limegreen]{value}[/COLOR][/B]")

    def _bandwidth_step(self, value):
        rounded = self.BANDWIDTH_STEP * round(value / self.BANDWIDTH_STEP)
        return max(0, min(self.BANDWIDTH_MAX, rounded))

    def _set_bandwidth_slider(self, value):
        self.getControl(self.BANDWIDTH_SLIDER).setInt(
            value, 0, self.BANDWIDTH_STEP, self.BANDWIDTH_MAX
        )
        self._slider_positions[self.BANDWIDTH_SLIDER] = value
        label = '[COLOR limegreen]NEOMEZENO[/COLOR]' if value == 0 else (
            f'[COLOR limegreen]{value}[/COLOR] [COLOR orange]MBPS[/COLOR]'
        )
        self.getControl(3004).setLabel(f"[B]MAX BANDWIDTH : {label}[/B]")

    def _similarity_step(self, value):
        rounded = self.SIMILARITY_STEP * round(value / self.SIMILARITY_STEP)
        return max(self.SIMILARITY_MIN, min(self.SIMILARITY_MAX, rounded))

    def _set_similarity_slider(self, value):
        self.getControl(self.SIMILARITY_SLIDER).setInt(
            value, self.SIMILARITY_MIN, self.SIMILARITY_STEP, self.SIMILARITY_MAX
        )
        self.getControl(4104).setLabel(
            f"[B]MIN. PODOBNOST NÁZVU SOUBORU : [COLOR limegreen]{value} %[/COLOR][/B]"
        )

    def _set_size_slider(self, value):
        value = max(0, min(90, 5 * round(value / 5)))
        self.getControl(self.SIZE_SLIDER).setInt(value, 0, 5, 90)
        self.getControl(4106).setLabel(
            f"[B]MIN. SHODA VELIKOSTI SOUBORU : [COLOR limegreen]{value} %[/COLOR][/B]"
        )
        return value

    def populate_streams(self):
        log(f"DIALOG_XML - Začínám plnit seznam streamů. Počet: {len(self.streams)}", xbmc.LOGDEBUG)
        try:
            list_control = self.getControl(1000)

            list_control.reset()
            self.list_items = []
            
            # --- TADY ZAČÍNÁ NOVÝ KÓD PRO BARVY A TEXTY

            for name in self.streams.keys():
                if name.upper() == "ORIGINAL (MKV)":
                    display_name = "[B][COLOR orange]  ► [/COLOR]  ORIGINAL  (MKV)[/B]"
                else:
                    display_name = f"[B][COLOR orange]  ► [/COLOR]  STREAM  :  {name.upper()}[/B]"
                    
                li = xbmcgui.ListItem(f"{display_name}")
                
                # --- Uložíme originální klíč do paměti, aby přehrávač našel správný soubor!

                li.setProperty('stream_key', name)
                
                self.list_items.append(li)

            # --- KONEC NOVÉHO KÓDU ---
                
            if self.list_items:
                list_control.addItems(self.list_items)
                log("DIALOG_XML - Položky úspěšně přidány do listu", xbmc.LOGDEBUG)
                
                # FIX PRE-EMPTIVE AND FILTERS [FOCUS ON THE GUI CALLBACK THREAD]
                self.setFocusId(1000)
            else:
                self.setFocusId(3001)

        except Exception as e:
            log(f"DIALOG_XML - Kritická chyba v populate_streams: {e}", xbmc.LOGERROR)


    def update_setting_labels(self):
        try:
            mode = "AUTOMATIC" if self.addon.getSetting("prehrajto_stream_mode").lower() == "auto" else "MANUAL"
            self.getControl(3001).setLabel(f"[B]REŽIM VOLBY STREAMU : [COLOR limegreen]{mode}[/COLOR][/B]")
            qual = self.addon.getSetting("prehrajto_pref_quality").upper()
            self.getControl(3002).setLabel(f"[B]PREFEROVANÁ KVALITA : [COLOR limegreen]{qual}[/COLOR][/B]")
            
            likes = "ON" if self.addon.getSettingBool("sort_by_likes") else "OFF"
            color_likes = "limegreen" if likes == "ON" else "red"
            self.getControl(3003).setLabel(f"[B]SEŘADIT PODLE POČTU LIKED : [COLOR {color_likes}]{likes}[/COLOR][/B]")
            
            auto_down = "ON" if self.addon.getSettingBool("enable_auto_downgrade") else "OFF"
            color_auto_down = "limegreen" if auto_down == "ON" else "red"
            self.getControl(3006).setLabel(f"[B]AUTO DOWN-STREAM : [COLOR {color_auto_down}]{auto_down}[/COLOR][/B]")

            for control_id in (3002, *self.BOOLEAN_REQUIREMENTS):
                self.getControl(control_id).setEnabled(self._control_available(control_id))

            for control_id, (key, label) in self.PREDICTION_SETTINGS.items():
                control = self.getControl(control_id)
                if not self._control_available(control_id):
                    control.setLabel(f"[B]{label} : OFF[/B]")
                    continue
                enabled = self.addon.getSettingBool(key)
                color = 'limegreen' if enabled else 'red'
                state = 'ON' if enabled else 'OFF'
                control.setLabel(f"[B]{label} : [COLOR {color}]{state}[/COLOR][/B]")

        except Exception as e:
            log(f"DIALOG_XML - Chyba při aktualizaci labelů nastavení : {e}", xbmc.LOGWARNING)


    def _control_available(self, control_id):
        if control_id == 3002:
            return self.addon.getSetting('prehrajto_stream_mode').lower() == 'auto'
        if control_id == self.SIZE_SLIDER and self.addon.getSetting('auto_prediction_compare_size').lower() == 'false':
            return False
        return all(self.addon.getSettingBool(key)
                   for key in self.BOOLEAN_REQUIREMENTS.get(control_id, ()))

    def onClick(self, controlId):
        log(f"DIALOG_XML - Uživatel kliknul na controlId : {controlId}", xbmc.LOGDEBUG)
        if not self._control_available(controlId):
            return
        if controlId in self.PREDICTION_SETTINGS:
            key, _ = self.PREDICTION_SETTINGS[controlId]
            self.addon.setSettingBool(key, not self.addon.getSettingBool(key))
            self.update_setting_labels()
            return
        if controlId in (3008, 3010, self.BANDWIDTH_SLIDER, self.SIMILARITY_SLIDER, self.SIZE_SLIDER):
            self._save_slider(controlId)
            return
        
        if controlId == 1000:
            selected_item = self.getControl(1000).getSelectedItem()
            if selected_item:

                # --- Načteme skrytý klíč z vlastnosti položky!

                stream_key = selected_item.getProperty('stream_key')
                
                self.selected_url = self.streams.get(stream_key)
                log(f"DIALOG_XML - VYBRÁN STREAM : {stream_key}", xbmc.LOGINFO)
                self.close()

        elif controlId == 3001:
            current = self.addon.getSetting("prehrajto_stream_mode")
            new_val = "auto" if current == "ask" else "ask"
            self.addon.setSetting("prehrajto_stream_mode", new_val)
            self.update_setting_labels()

        elif controlId == 3002:
            opts = ["original", "highest", "1080p", "720p", "480p", "lowest"]
            current = self.addon.getSetting("prehrajto_pref_quality")
            try:
                idx = opts.index(current)
                new_val = opts[(idx + 1) % len(opts)]
            except:
                new_val = opts[0]
            self.addon.setSetting("prehrajto_pref_quality", new_val)
            self.update_setting_labels()

        elif controlId == 3003:
            current = self.addon.getSettingBool("sort_by_likes")
            self.addon.setSettingBool("sort_by_likes", not current)
            self.update_setting_labels()
        elif controlId == 3006:
            current = self.addon.getSettingBool("enable_auto_downgrade")
            self.addon.setSettingBool("enable_auto_downgrade", not current)
            self.update_setting_labels()
        elif controlId == 5001:
            self.next_action = "skip"
            self.close()
        elif controlId == 5002:
            self.next_action = "menu"
            self.close()

    # FIX PRE-EMPTIVE AND FILTERS [BOUNDED SLIDERS AND SAFE BACK ACTION]
    def _save_slider(self, control_id):
        if not self._init_done or not self._control_available(control_id):
            return
        if control_id == self.BANDWIDTH_SLIDER:
            current = self.getControl(control_id).getInt()
            if current != self._slider_positions.get(control_id):
                value = self._bandwidth_step(current)
                if self._get_slider_int(self.BANDWIDTH_SETTING, 0) != value:
                    self.addon.setSettingInt(self.BANDWIDTH_SETTING, value)
                self._set_bandwidth_slider(value)
            return
        if control_id == self.SIMILARITY_SLIDER:
            current = self.getControl(control_id).getInt()
            value = self._similarity_step(current)
            if self._get_slider_int(self.SIMILARITY_SETTING, 60) != value:
                self.addon.setSettingInt(self.SIMILARITY_SETTING, value)
            self._set_similarity_slider(value)
            return

        if control_id == self.SIZE_SLIDER:
            value = self._set_size_slider(self.getControl(control_id).getInt())
            if 100 - value != self._get_slider_int(self.SIZE_SETTING, 40):
                self.addon.setSettingInt(self.SIZE_SETTING, 100 - value)
            return

        specs = {
            3010: ('continue_episodes_count', 1, 10, 1, 3009, 'POČET NÁSLEDUJÍCÍCH EPIZOD', ''),
            3008: ('downgrade_tolerance', 2, 15, 1, 3007, 'TOLERANCE LAGOVÁNÍ', 'SEKUND'),
        }
        if control_id not in specs:
            return
        key, minimum, maximum, step, label_id, label, unit = specs[control_id]
        percent = max(0, min(100, self.getControl(control_id).getPercent()))
        previous = self._slider_positions.get(control_id)
        if previous is not None and abs(percent - previous) < 0.001:
            return
        value = minimum + round((maximum - minimum) * percent / 100 / step) * step
        value = int(max(minimum, min(maximum, value)))
        if key == 'continue_episodes_count':
            if self.addon.getSetting(key) != str(value):
                self.addon.setSetting(key, str(value))
        elif self._get_slider_int(key, None) != value:
            self.addon.setSettingInt(key, value)
        self._slider_positions[control_id] = percent
        text = f'[COLOR limegreen]{value}[/COLOR]'
        if unit:
            text += f' [COLOR orange]{unit}[/COLOR]'
        self.getControl(label_id).setLabel(f'[B]{label} : {text}[/B]')

    def onAction(self, action):
        if action.getId() in ACTION_PREVIOUS_MENU:
            self.close()
            return
        try:
            self._save_slider(self.getFocusId())
        except (RuntimeError, TypeError):
            pass
