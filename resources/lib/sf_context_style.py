# AF3 CUSTOM BEGIN: SF_THEME_MODULE | SF-THEME identity, data root and documented feature changes.
"""Menu labels only. Standalone, dependency-free except lazy Kodi translations.

Distributed into each addon's own import path; never changes action commands.
"""
import re

_TAGS = re.compile(r'\[/?(?:COLOR(?:\s+[^\]]+)?|B|I|LIGHT|UPPERCASE|LOWERCASE|CAPITALIZE)\]', re.I)
_REFERENCE = re.compile(r'\$(ADDON|LOCALIZE)\[([^\]]+)\]')
_ICONS = '•▷✓✗☆♡☰⤓↻↵↑↓↗↔⚙ℹ★♥▶'
_DECORATION = _ICONS + '►◄◁○⬓| '


def preferences():
    return {'dot_color': 'orange', 'uppercase': True, 'aliases': True, 'normalize_remotes': True, 'template': '[COLOR {dot_color}]• [/COLOR]{label}'}


def _localized(text):
    def resolve(match):
        try:
            if match[1] == 'ADDON':
                import xbmcaddon
                addon_id, number = match[2].rsplit(' ', 1)
                return xbmcaddon.Addon(addon_id).getLocalizedString(int(number)) or match[0]
            import xbmc
            return xbmc.getLocalizedString(int(match[2])) or match[0]
        except (ImportError, AttributeError, ValueError, RuntimeError):
            return match[0]
    return _REFERENCE.sub(resolve, text)


def label(text, command='', icon=None, options=None):
    """Return one yellow-dot label; placeholders and actions remain untouched."""
    if command == 'stay':
        return text  # PLAY.ER's non-selectable section separators.
    original = _localized(str(text or ''))
    plain = _TAGS.sub('', original).strip()
    if not plain:
        return ''
    options = preferences() if options is None else options
    # SF-THEME permits custom addon templates; remove its known arrow delimiter.
    legacy = '|►' in plain
    if legacy and options['normalize_remotes']:
        plain = re.sub(r'^\|►\s*', '', plain)
        plain = re.sub(r'\s*\|►\s*', ' : ', plain)
        plain = re.sub(r'^\|\s*(.*?)\s*\|\s*:\s*', r'\1 : ', plain).rstrip()
        if plain.endswith(' :'):
            plain = plain[:-2].rstrip()
    # Remove edge ornaments, not arbitrary square-bracket data such as [S01].
    decoration = _DECORATION if options['normalize_remotes'] or not legacy else _DECORATION.replace('|', '')
    plain = plain.strip(decoration)
    if re.fullmatch(r'\[\s+.*\s+\]', plain, re.S):
        plain = plain[1:-1].strip().strip(decoration)
    plain = _sf_accent_label(original, plain, options['uppercase'], play_er=True)
    return options.get('template', '[COLOR {dot_color}]• [/COLOR]{label}').format(
        dot_color=options['dot_color'], label=plain)


def items(menu):
    """Copy (label, command) entries in their original order."""
    return [(label(entry[0], entry[1]), *entry[1:]) for entry in menu]


def labels(choices):
    """Preserve choice indices in the explicitly selected action dialogs."""
    return [label(text) for text in choices]

# AF3 CUSTOM END: SF_THEME_MODULE


# Appended only to the PLAY.ER and TUBE.ER context menu formatters.
import re

_AUTOLIST = re.compile(r'(AUTOLIST(?: FILM| TV)?) (VYPNUTO|ZAPNUTO)')
_MENU_COLOR = re.compile(r'\[COLOR ([A-Za-z0-9]+)\]([^\[]*(?:\[/?[BI]\][^\[]*)*)\[/COLOR\]', re.I)
_MENU_NEUTRAL_COLORS = {'white', 'orange', 'ffffff', 'ffffffff', 'ffa500', 'ffffa500'}


def _sf_accent_label(original, plain, uppercase, *, play_er):
    if play_er:
        normalized = ' '.join(plain.split())
        if normalized == 'PLAY.ER MENU':
            return '[COLOR orange][ PLAY.ER MENU ][/COLOR]'
        if state := _AUTOLIST.fullmatch(normalized):
            title, value = state.groups()
            color = 'limegreen' if value == 'ZAPNUTO' else 'red'
            return f'[COLOR white]{title}[/COLOR] [COLOR {color}]{value}[/COLOR]'
        return f'[UPPERCASE]{plain}[/UPPERCASE]' if uppercase else plain

    # Keep action accents. The common template owns the bullet and replaces
    # the old white/orange decorations.
    spans = []
    start = 0
    for match in _MENU_COLOR.finditer(original):
        color, text = match.groups()
        text = _TAGS.sub('', text).strip(_DECORATION)
        if not text or color.casefold() in _MENU_NEUTRAL_COLORS:
            continue
        index = plain.find(text, start)
        if index >= 0:
            start = index + len(text)
            spans.append((index, start, color))
    for first, last, color in reversed(spans):
        plain = f'{plain[:first]}[COLOR {color}]{plain[first:last]}[/COLOR]{plain[last:]}'
    return f'[UPPERCASE]{plain}[/UPPERCASE]' if uppercase else plain
