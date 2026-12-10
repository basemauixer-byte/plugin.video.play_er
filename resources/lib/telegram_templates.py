# -*- coding: utf-8 -*-

##############################################################################
#
# Addon: plugin.video.play_er
# Module: telegram_templates.py
# Author: Mau!X ER
# Created on: 24.11.2026
# Last edit on: 24.11.2026
# License: AGPL v.3 https://www.gnu.org/licenses/agpl-3.0.html
#
# DESCRIPTION: Edit Telegram message text, card layout and action labels
#
##############################################################################

import html
import re





SEPARATOR_WIDTH = 35

EPISODE_BUTTONS = {
    'play_server': (35678, '[ PLAY > SERVER ]'),
    'kodi_play': (35679, '[ PLAY  >  KODI ]'),
    'share': (35680, '[ SDÍLET DÁL ]'),
    'share_url': (35681, '[ SDÍLET URL ]'),
    'tmdb': (35682, '[ INFORMACE ]'),
    'moviebase': (35683, '[ MOVIEBASE ]'),
    'kodi_search': (35684, '[ VYHLEDAT OBSAH V KODI ]'),
}





def episode_buttons(addon):
    return {key: addon.getLocalizedString(ident) or default
            for key, (ident, default) in EPISODE_BUTTONS.items()}


def reporter(icon, heading, body, *, separator_width=SEPARATOR_WIDTH):
    separator = f'<code>{"-" * separator_width}</code>'
    return f'{separator}\n<b>{icon}  JUDENRAMPE  ::  {html.escape(heading)}</b>\n{separator}\n\n{body}\n\n{separator}'


def rich_card(caption, *, photo_url='', attachments=()):
    divider = r'<code>-+</code>'
    paragraphs = []
    extra_breaks = 0
    for section in re.split(rf'(?m)(^{divider}$|\n{{2,}})', caption):
        paragraph = section.strip()
        if not paragraph:
            extra_breaks = max(0, section.count('\n') - 2)
            continue
        if re.fullmatch(divider, paragraph):
            paragraphs.append('<hr/>')
        elif re.fullmatch(r'<b>[^<]*\bJUDENRAMPE\b[^<]*</b>', paragraph):
            paragraphs.append(f'<table><tr><td align="center">{paragraph}</td></tr></table>')
        else:
            text = '<br/>' * extra_breaks + '<br/>'.join(paragraph.splitlines())
            paragraphs.append(f'<p>{text}</p>')
        extra_breaks = 0

    card = {}
    if 'photo' in attachments:
        card['media'] = [{'id': 'photo', 'media': {'type': 'photo', 'media': 'attach://photo'}}]
        photo_url = 'tg://photo?id=photo'
    if 'document' in attachments:
        media = {'type': 'document', 'media': 'attach://document'}
        if 'thumb' in attachments:
            media['thumbnail'] = 'attach://thumb'
        card.setdefault('media', []).append({'id': 'document', 'media': media})
        paragraphs.append('<tg-document src="tg://document?id=document"/>')
    if photo_url:
        paragraphs.insert(0, f'<img src="{html.escape(photo_url)}"/>')
    card['html'] = ''.join(paragraphs)
    return card


TEXT = {
    'cs': {
        'release': 'TMDB - VYDÁNÍ EPIZODY !',
        'available': 'NALEZENO NA  [ {provider} ]',
        'episode_report': 'PŘEHLED EPIZOD',
        'new': 'Poslední nalezené epizody',
        'pending': 'Epizody čekající na zdroj',
        'status': 'Stav sledování',
        'empty': 'Žádné položky v přehledu.',
        'last': 'Poslední dokončená kontrola',
        'next': 'Další plánovaná kontrola',
        'play_disabled': 'Přehrávání z Telegramu je vypnuté.',
        'rpc_failed': 'Kodi příkaz nepřijalo.',
        'opened': 'Požadavek předán do Kodi.',
        'busy': 'Kodi právě přehrává video.',
        'unavailable': 'Nález není v aktuálním přehledu.',
    },
    'en': {
        'release': 'TMDB - EPISODE RELEASED !',
        'available': 'FOUND ON  [ {provider} ]',
        'episode_report': 'EPISODE REPORT',
        'new': 'Recently found episodes',
        'pending': 'Episodes awaiting a source',
        'status': 'Watch status',
        'empty': 'No episodes in the current view.',
        'last': 'Last completed check',
        'next': 'Next scheduled check',
        'play_disabled': 'Playback from Telegram is disabled.',
        'rpc_failed': 'Kodi did not accept the request.',
        'opened': 'Request passed to Kodi.',
        'busy': 'Kodi is already playing a video.',
        'unavailable': 'This result is no longer in the current view.',
    },
}



def language(addon):
    try:
        import xbmc
        code = str(xbmc.getLanguage(xbmc.ISO_639_1) or '').strip().lower()
    except (ImportError, AttributeError, RuntimeError):
        code = ''
    if code:
        return 'cs' if code.replace('_', '-').split('-', 1)[0] in ('cs', 'ces', 'cze') else 'en'
    return 'cs' if 'VYDÁNÍ' in (addon.getLocalizedString(35620) or '').upper() else 'en'



def render(words, ep, marker, phase, provider):
    status = html.escape(words[phase].format(provider=provider.upper()))
    name = str(ep['name'])[:100]
    title = str(ep.get('title') or '')[:100]
    marker = html.escape(marker)
    test = ep.get('test')
    if test:
        episode = f'{marker} · {html.escape(title.upper())}' if title else marker
        lines = [f'<b>TEST {status}</b>', '', f'<b>{html.escape(name.upper())}</b>', f'<b>{episode}</b>']
    else:
        icon = '🟢' if phase == 'available' else '📅'
        lines = [f'<b>{icon} {status}</b>', f'<b>{html.escape(name)} · {marker}</b>']
        if title:
            lines.append(html.escape(title))
    if phase == 'available' and ep.get('source_labels'):
        lines.append('')
        if test:
            lines.append('')
        labels = (label[:95] for label in ep['source_labels'][:3])
        lines.extend('• ' + html.escape(label.upper() if test else label) for label in labels)
    separator_width = SEPARATOR_WIDTH - 1 if phase == 'release' else SEPARATOR_WIDTH
    return reporter('📺', words['episode_report'], '\n'.join(lines), separator_width=separator_width)



def account_report(val):
    return (
        "<code>-----------------------------------</code>\n"
        "<b>💎  JUDENRAMPE  ::  ACCOUNT REPORTER  </b>\n"
        "<code>-----------------------------------</code>\n\n"
        f"<b>DATABASE   : </b> <code>{val('db_name')}</code>\n"
        f"<b>USERNAME  : </b> <code>{val('db_user')}</code>\n"
        f"<b>PASSWORD  : </b> <code>{val('db_pass')}</code>\n"
        f"<b>IP ADDR  : </b> <code>{val('db_host')}</code>\n"
        f"<b>IP PORT  : </b> <code>{val('db_port')}</code>\n\n"

        "<code>-----------------------------------</code>\n\n"
        "<b>🎬 ACCOUNT  ::  WEBSHARE.CZ           </b>\n\n"
        f"<b>USER : </b> <code>{val('webshare_username')}</code>\n"
        f"<b>PASS : </b> <code>{val('webshare_password')}</code>\n\n"

        "<code>-----------------------------------</code>\n\n"
        "<b>🎬 ACCOUNT  ::  PREHRAJ.TO            </b>\n\n"
        f"<b>USER : </b> <code>{val('email')}</code>\n"
        f"<b>PASS : </b> <code>{val('password')}</code>\n\n"

        "<code>-----------------------------------</code>\n\n"
        "<b>🎬 ACCOUNT  ::  TELEGRAM.ORG            </b>\n\n"
        f"<b>[  CHAT ID  ] </b>\n<code>{val('telegram_chat_id')}</code>\n\n"
        f"<b>[  BOT TOKEN  ] </b>\n<code>{val('telegram_bot_token')}</code>\n\n"

        "<code>-----------------------------------</code>\n\n"
        "<b>🎬 ACCOUNT  ::  TRAKT.TV                </b>\n\n"
        f"<b>[  CLIENT ID  ] </b>\n<code>{val('trakt_client_id')}</code>\n\n"
        f"<b>[  CLIENT SECRET  ] </b>\n<code>{val('trakt_client_secret')}</code>\n\n"

        "<code>-----------------------------------</code>\n\n"
        "<b>🔑 API-KEYS  ::  PLAY.ER               </b>\n\n"
        f"<b>[  TMDB API  ] </b>\n<code>{val('api_key')}</code>\n\n"
        f"<b>[  GEMINI API  ] </b>\n<code>{val('gemini_api_key')}</code>\n\n"
        f"<b>[  OPENROUTER API  ] </b>\n<code>{val('openrouter_api_key')}</code>\n"
        f"<b>[  SKIPDB API  ] </b>\n<code>{val('smart_skipdb_key')}</code>\n"
        f"<b>[  INTRODB API  ] </b>\n<code>{val('smart_introdb_key')}</code>\n\n"
        f"<b>[  STREMIO MANIFEST  ] </b>\n<code>{val('stremio_manifest_url')}</code>\n\n"

        "<code>-----------------------------------</code>"
    )



def tmdb_auth(safe_url):
    return (
        "<code>-----------------------------------</code>\n"
        "<b>🎬  JUDENRAMPE  ::  AUTHENTICATION    </b>\n"
        "<code>-----------------------------------</code>\n\n"
        "<b>🔗 AUTHENTICATION URL  :              </b>\n\n"
        f"<code>{safe_url}</code>\n\n"

        "<b>📋 LOGIN INSTRUKCE  :                 </b>\n\n"
        "1. Otevři odkaz v prohlížeči.\n"
        "2. Přihlas se ke svému TMDB účtu.\n"
        "3. Potvrď přístup aplikaci.\n"
        "4. Vrať se do Kodi.\n\n"

        "<code>-----------------------------------</code>"
    )



def incoming_share(title, year, sender, plot):
    return (
        "<code>----------------------------------</code>\n"
        "<b>🎬  JUDENRAMPE  ::  INCOMMING SHARE  </b>\n"
        "<code>----------------------------------</code>\n\n"
        f"👤  <b>SDÍLEL UŽIVATEL  == </b> <code>{sender}</code>\n\n"
        f"<b>{title}   ({year})</b>\n\n"
        f"{plot}\n\n"
        "<code>----------------------------------</code>"
    )



def backup_caption(timestamp, folders, files):
    return (
        "<code>----------------------------------</code>\n"
        "<b>📦  JUDENRAMPE  ::  BACKUPS REPORTER</b>\n"
        "<code>----------------------------------</code>\n\n"
        f"<b>DATE : </b><code>{timestamp}</code>\n"
        f"<b>FOLDERS : </b><code>{folders}</code>\n"
        f"<b>FILES : </b><code>{files}</code>\n\n"
        "<code>----------------------------------</code>"
    )
