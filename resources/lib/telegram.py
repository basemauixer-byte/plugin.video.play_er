# -*- coding: utf-8 -*-

##############################################################################
#
# Addon: plugin.video.play_er
# Module: telegram.py
# Author: Mau!X ER
# Revised: ChatGPT
# License: AGPL v.3 https://www.gnu.org/licenses/agpl-3.0.html
#
##############################################################################

import os
import re
import html
import uuid
import json
import socket
import requests

import xbmc
import xbmcvfs

# --- AUTO-INJECTED KODI 22 VFS PATCH ---
class SafeVFSFile:
    def __init__(self, *args, **kwargs):
        import xbmcvfs
        self.file_obj = xbmcvfs.File(*args, **kwargs)
    def __enter__(self):
        return self.file_obj
    def __exit__(self, exc_type, exc_val, exc_tb):
        self.file_obj.close()
        return False
# ---------------------------------------



from resources.lib.data_paths import data_path
from resources.lib.utils_logging import log


from resources.lib.utils_theme import (
    Colors,
    Icons
)
from resources.lib.utils import safe_post



REQUEST_TIMEOUT = (5, 15)




def get_device_id():
    device_name = xbmc.getInfoLabel("System.FriendlyName")

    if device_name and device_name not in (
        "System.FriendlyName",
        "Kodi",
        "localhost"
    ):
        return device_name

    path = data_path('DEVICE.ID')

    try:
        if xbmcvfs.exists(path):
            with SafeVFSFile(path, "r") as f:
                val = f.read().strip()
                if val:
                    return val

        new_id = f"{socket.gethostname()}-{str(uuid.uuid4())[:8]}"

        with SafeVFSFile(path, "w") as f:
            f.write(new_id)

        return new_id

    except Exception:
        return "Kodi-Device"




from resources.lib.telegram_bot import RICH_REJECTION, card_banner, credentials, endpoint
from resources.lib.telegram_templates import account_report, incoming_share, rich_card, tmdb_auth


class TelegramManager:

    """
    CLASS :: TELEGRAM MANAGER
    -- Třída pro správu Telegram notifikací a odesílání zpráv, fotek a dokumentů.
    """


    def __init__(self, addon, log_func=None):
        self.addon = addon
        self.log = log_func or log


    def _token(self):
        return credentials(self.addon)[0]

    def _chat_id(self):
        return credentials(self.addon)[1]

    def _telegram_url(self, method):
        return endpoint(self._token(), method)


    def _escape(self, value):
        if value is None:
            return ""
        return html.escape(str(value), quote=False)


    def _post(self, method, data=None, files=None, timeout=REQUEST_TIMEOUT, retry=2, *, allow_rich_rejection=False):
        url = self._telegram_url(method)

        r = safe_post(url, data=data, files=files, timeout=timeout, retry=retry)
        if r is None:
            raise Exception("Telegram POST failed")
        if not r.ok and not (allow_rich_rejection and r.status_code in RICH_REJECTION):
            try:
                result = r.json()
            except Exception:
                result = {}
            description = result.get("description") or getattr(r, "reason", "HTTP error")
            error_code = result.get("error_code")
            code_text = f" ({error_code})" if error_code else ""
            raise RuntimeError(
                f"Telegram {method} odmítl požadavek: HTTP {r.status_code}{code_text}: {description}"
            )
        return r

    def _send_card(self, method, payload, *, files=None, header_photo=None, timeout=REQUEST_TIMEOUT, retry=2):
        caption = payload.get('caption', payload.get('text', ''))
        if '<code>---' in caption:
            rich_files = {**(files or {}), 'photo': header_photo} if header_photo else files
            card = rich_card(caption, photo_url=payload.get('photo', ''), attachments=rich_files or ())
            response = self._post('sendRichMessage',
                                  data={'chat_id': payload['chat_id'], 'rich_message': json.dumps(card)},
                                  files=rich_files, timeout=timeout, retry=0, allow_rich_rejection=True)
            if response.status_code not in RICH_REJECTION:
                return response
        return self._post(method, data=payload, files=files, timeout=timeout, retry=retry)


    def _check_ready(self):
        token, chat = credentials(self.addon)
        return bool(token and chat)


    def _read_binary(self, path):
        local_path = xbmcvfs.translatePath(path)
        if local_path and os.path.isfile(local_path):
            with open(local_path, "rb") as f:
                data = f.read()
        else:
            with SafeVFSFile(path, "rb") as f:
                data = f.readBytes()

        if not data:
            raise ValueError(f"Soubor je prázdný nebo jej nelze přečíst: {os.path.basename(path)}")
        return data

    # ------------------------------------------------------------------
    #  BASIC SEND
    # ------------------------------------------------------------------

    def send_message(self, message, photo_url=None):
        if not self._check_ready():
            return False

        try:
            if photo_url:
                payload = {
                    "chat_id": self._chat_id(),
                    "photo": photo_url,
                    "caption": message,
                    "parse_mode": "HTML"
                }
                self._send_card("sendPhoto", payload)

            else:
                payload = {
                    "chat_id": self._chat_id(),
                    "text": message,
                    "parse_mode": "HTML"
                }
                self._send_card("sendMessage", payload)

            self.log(
                "UTILS : TELEGRAM - Zpráva úspěšně odeslána",
                xbmc.LOGINFO
            )
            return True

        except Exception as e:
            self.log(
                f"UTILS : TELEGRAM - Chyba při odesílání : {e}",
                xbmc.LOGERROR
            )
            return False

    # ------------------------------------------------------------------
    # BACKUP FILE
    # ------------------------------------------------------------------

    def send_backup(
        self,
        file_path,
        caption="Záloha souboru",
        thumb_path=None
    ):
        if not self._check_ready():
            return False

        if not file_path or not xbmcvfs.exists(file_path):
            return False

        files = {}

        try:
            files["document"] = (
                os.path.basename(file_path),
                self._read_binary(file_path)
            )

            if thumb_path and xbmcvfs.exists(thumb_path):
                files["thumb"] = (
                    os.path.basename(thumb_path),
                    self._read_binary(thumb_path)
                )

            payload = {
                "chat_id": self._chat_id(),
                "caption": caption,
                "parse_mode": "HTML"
            }

            response = self._send_card(
                "sendDocument",
                payload,
                files=files,
                header_photo=card_banner(self.addon),
                timeout=(10, 180),
                retry=0
            )
            result = response.json()
            if not result.get("ok"):
                raise RuntimeError(result.get("description") or "Telegram upload failed")

            return True

        except Exception as e:
            self.log(
                f"UTILS : TELEGRAM - Výjimka při odesílání zálohy : {e}",
                xbmc.LOGERROR
            )
            return False

    # ------------------------------------------------------------------
    # XML SETTINGS READ
    # ------------------------------------------------------------------

    def _read_report_settings(self, path):
        import xml.etree.ElementTree as ET

        try:
            if not xbmcvfs.exists(path):
                return {}, "Nenalezeno"

            with SafeVFSFile(path, "r") as f:
                xml_text = f.read()

            root = ET.fromstring(xml_text)

            return {node.get("id"): node.text or "---" for node in reversed(root.findall("setting"))}, "N/A"
        except Exception:
            return {}, "N/A"

    # ------------------------------------------------------------------
    # ACCOUNT REPORT
    # ------------------------------------------------------------------

    def send_account_report(self, photo_path=None):
        if not self._check_ready():
            return False

        p_xml = xbmcvfs.translatePath(
            "special://userdata/addon_data/plugin.video.play_er/settings.xml"
        )

        try:
            values, missing = self._read_report_settings(p_xml)
            for key in ('smart_skipdb_key', 'smart_introdb_key'):
                values[key] = self.addon.getSetting(key).strip() or "---"
            msg = account_report(lambda key: self._escape(values.get(key, missing)))

            if photo_path and xbmcvfs.exists(photo_path):
                payload = {
                    "chat_id": self._chat_id(),
                    "caption": msg,
                    "parse_mode": "HTML"
                }

                files = {"photo": ("ACCOUNT.png", self._read_binary(photo_path))}

                self._send_card(
                    "sendPhoto",
                    payload,
                    files=files,
                )

            else:
                self._send_card('sendMessage', {'chat_id': self._chat_id(), 'text': msg, 'parse_mode': 'HTML'},
                                header_photo=card_banner(self.addon))

            return True

        except Exception as e:
            self.log(
                f"TELEGRAM REPORT ERROR : {type(e).__name__}",
                xbmc.LOGERROR
            )
            return False

    # ------------------------------------------------------------------
    # TMDB AUTH
    # ------------------------------------------------------------------

    def send_tmdb_auth_url(self, auth_url, photo_path=None):
        if not self._check_ready():
            return False

        msg = tmdb_auth(self._escape(auth_url))

        try:
            if photo_path and xbmcvfs.exists(photo_path):
                payload = {
                    "chat_id": self._chat_id(),
                    "caption": msg,
                    "parse_mode": "HTML"
                }

                files = {
                    "photo": (
                        "TMDB-AUTH.png",
                        self._read_binary(photo_path)
                    )
                }

                self._send_card(
                    "sendPhoto",
                    payload,
                    files=files,
                )
            else:
                self.send_message(msg)

            return True

        except Exception as e:
            self.log(
                f"TELEGRAM TMDB AUTH ERROR : {e}",
                xbmc.LOGERROR
            )
            return False

    # ------------------------------------------------------------------
    # SHARE NOTIFICATION
    # ------------------------------------------------------------------

    def send_incoming_share_notification(self, item):
        title = item.get("title", "Neznámé")
        year = item.get("year", "")
        sender = item.get("sender_id", "Neznámý uživatel")
        plot = item.get("plot", "")
        poster = item.get("poster")

        plot = re.sub(
            r'\[/?(?:color|b|i|uppercase|lowercase|light).*?\]',
            '',
            plot,
            flags=re.IGNORECASE
        )

        title = self._escape(title)
        sender = self._escape(sender)
        plot = self._escape(plot)

        if len(plot) > 750:
            plot = plot[:747] + "..."

        msg = incoming_share(title, year, sender, plot)

        return self.send_message(
            msg,
            photo_url=poster
        )
