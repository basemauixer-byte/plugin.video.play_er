"""Install bundled AF3 shortcut nodes with a per-profile backup."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from time import time_ns
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4


SKIN_ID = 'skin.arctic.fuse.3'
_FILES = tuple(f'skinvariables-shortcut-{menu}.json' for menu in (
    'homewidgets', 'homesubmenu', '1101widgets', '1101submenu', '1102widgets', '1102submenu',
    '1103widgets', '1103submenu', '1104widgets', '1104submenu', '1109widgets', '1109submenu',
    'hubs', 'powermenu', 'powertray', 'ratingsepisodes', 'ratingsmovies', 'ratingstvshows',
))
_SEARCH_FILE = 'skinvariables-shortcut-searchwidgets.json'
_VIEWTYPES_FILE = f'{SKIN_ID}-viewtypes.json'
_BUILD_RULES = 'special://skin/shortcuts/skinvariables-build-templates.json'
_METADATA_FILE = 'METADATA-SETTINGS.JSON'
_TMDB_HELPER = 'plugin.video.themoviedb.helper'
_PORTABLE_METADATA = {
    'skin': frozenset(('TMDbHelper.EnableData', 'TMDbHelper.Service',
                       'TMDbHelper.EnableCurrentWindowImages', 'TMDbHelper.DisableExtendedProperties')),
    'tmdb_helper': frozenset(('use_online_artwork', 'fanarttv_lookup', 'language_lookup', 'trakt_cacheownlists')),
}
_PREVIOUS_SEARCH_LABELS = {
    ('af3_tmdb_search', 'movie'): ('$ADDON[plugin.video.play_er 33089]', '[ PLAY.ER ] :: SEARCH MOVIE',
                                 '[ [COLOR orange] PLAY.ER [/COLOR] ] :: MOVIE'),
    ('af3_tmdb_search', 'tv'): ('$ADDON[plugin.video.play_er 33090]', '[ PLAY.ER ] :: SEARCH VIDEO',
                              '[ [COLOR orange] PLAY.ER [/COLOR] ] :: TV-SHOW'),
    ('prehrajto_suggest', None): ('$ADDON[plugin.video.play_er 33091]', '[ PLAY.ER ] :: SEARCH SERVER'),
    ('tube_er_search', None): ('$ADDON[plugin.video.play_er 33103]', '[ [COLOR orange] TUBE.ER [/COLOR] ] :: VIDEO'),
}


def _assigned_rows(rows, identifiers):
    if not isinstance(rows, list):
        raise ValueError('expected a list of AF3 shortcuts')
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get('path'), str)
                or not isinstance(row.get('label', ''), str)):
            raise ValueError('invalid AF3 shortcut')
        guid = f'guid-{uuid4().hex[:8]}'
        while guid in identifiers:
            guid = f'guid-{uuid4().hex[:8]}'
        identifiers.add(guid)
        row['guid'] = guid
        for key in ('submenu', 'widgets'):
            if key in row:
                _assigned_rows(row[key], identifiers)
    return rows


def _existing_bytes(path):
    if path.is_symlink():
        raise OSError(f'cannot replace symbolic link: {path.name}')
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _preset_bytes(source, name, overrides):
    if overrides is not None:
        if overrides.is_symlink():
            raise OSError('AF3 preset override directory is a symbolic link')
        data = _existing_bytes(overrides / name)
        if data is not None:
            return data
    return (source / name).read_bytes()


def _replace(path, data):
    if data is None:
        path.unlink(missing_ok=True)
        return

    fd, name = tempfile.mkstemp(dir=path.parent, prefix='AF3-PRESET-')
    tmp = Path(name)
    try:
        with os.fdopen(fd, 'wb') as file:
            file.write(data)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def install_preset(source, destination, backup_root, *, include_search=True,
                   viewtypes_path=None, previous_settings=None, overrides=None, apply_settings=None):
    """Replace the bundled shortcut nodes. Return the folder holding their backups."""
    identifiers = set()
    names = (*_FILES, _SEARCH_FILE) if include_search else _FILES
    new = {
        name: (json.dumps(_assigned_rows(json.loads(_preset_bytes(source, name, overrides)), identifiers),
                          ensure_ascii=False, indent=4) + '\n').encode('utf-8')
        for name in names
    }
    targets = {name: destination / name for name in names}
    old = {name: _existing_bytes(target) for name, target in targets.items()}
    if viewtypes_path is not None:
        data = _preset_bytes(source, 'VIEWTYPES.JSON', overrides)
        views = json.loads(data)
        if not isinstance(views, dict) or any(
                not isinstance(group, dict) or any(not isinstance(view, str) for view in group.values())
                for group in views.values()):
            raise ValueError('invalid AF3 viewtypes')
        targets[_VIEWTYPES_FILE] = viewtypes_path
        current = _existing_bytes(viewtypes_path)
        old[_VIEWTYPES_FILE] = current
        if current is not None:
            try:
                existing = json.loads(current)
            except (UnicodeError, ValueError):
                existing = {}
            if isinstance(existing, dict):
                preserved = {key: group for key, group in existing.items()
                             if isinstance(group, dict) and all(isinstance(v, str) for v in group.values())}
                for key, group in views.items():
                    preserved[key] = {**preserved.get(key, {}), **group}
                data = (json.dumps(preserved, ensure_ascii=False, indent=4) + '\n').encode('utf-8')
        new[_VIEWTYPES_FILE] = data
    return _install_nodes(destination, backup_root, old, new, targets=targets,
                          previous_settings=previous_settings, apply_settings=apply_settings)


def _search_source(path):
    url = urlsplit(path)
    params = parse_qs(url.query)
    action = params.get('action')
    if url.scheme == 'plugin' and url.netloc == 'plugin.video.play_er':
        if action == ['prehrajto_suggest']:
            return ('prehrajto_suggest', None)
        if action == ['af3_tmdb_search']:
            return ('af3_tmdb_search', params.get('type', [''])[0])
    if url.scheme == 'plugin' and url.netloc == 'plugin.video.tube_er' and action == ['af3_search']:
        return ('tube_er_search', None)
    return path


def install_search_widgets(source, destination, backup_root, skin_defaults, *, overrides=None):
    """Add missing bundled search rows and update obsolete generated labels."""
    original = _existing_bytes(destination / _SEARCH_FILE)
    current = original if original is not None else (skin_defaults / _SEARCH_FILE).read_bytes()
    rows = json.loads(current)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError('invalid AF3 search shortcuts')
    bundled = json.loads(_preset_bytes(source, _SEARCH_FILE, overrides))
    if not isinstance(bundled, list) or any(
            not isinstance(row, dict) or not isinstance(row.get('path'), str) or not isinstance(row.get('label'), str)
            for row in bundled):
        raise ValueError('invalid AF3 search preset')
    by_source = {_search_source(row['path']): row for row in bundled}
    sources = set()
    repaired = False
    for row in rows:
        path = row.get('path')
        if not isinstance(path, str):
            continue
        key = _search_source(path)
        sources.add(key)
        if key in by_source and row.get('label') in _PREVIOUS_SEARCH_LABELS.get(key, ()):
            row['label'] = by_source[key]['label']
            repaired = True
    additions = [row for key, row in by_source.items() if key not in sources]
    if not additions and not repaired:
        return None
    identifiers = {row.get('guid') for row in rows if isinstance(row.get('guid'), str)}
    merged = rows + _assigned_rows(additions, identifiers)
    new = (json.dumps(merged, ensure_ascii=False, indent=4) + '\n').encode('utf-8')
    return _install_nodes(destination, backup_root, {_SEARCH_FILE: original}, {_SEARCH_FILE: new})


def _install_nodes(destination, backup_root, old, new, *, targets=None, previous_settings=None,
                   apply_settings=None):
    if targets is None:
        targets = {name: destination / name for name in new}
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    archive = backup_root / f'AF3-PRESET-{stamp}-{uuid4().hex[:8].upper()}'
    archive.mkdir(mode=0o700, parents=True)
    manifest = []
    for name, data in old.items():
        manifest.append(f'{hashlib.sha256(data).hexdigest() if data is not None else "MISSING"}  {name}')
        if data is not None:
            (archive / name.upper()).write_bytes(data)
    (archive / 'BEFORE.SHA256').write_text('\n'.join(manifest) + '\n', encoding='utf-8')
    (archive / 'PROFILE.TXT').write_text(str(destination) + '\n', encoding='utf-8')
    if previous_settings is not None:
        (archive / 'SKIN-SETTINGS.JSON').write_text(
            json.dumps(previous_settings, ensure_ascii=False, indent=4) + '\n', encoding='utf-8')

    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    applied = []
    try:
        for name, data in new.items():
            target = targets[name]
            if _existing_bytes(target) != old[name]:
                raise OSError(f'AF3 shortcut changed during import: {name}')
            _replace(target, data)
            applied.append(name)
        if apply_settings is not None:
            apply_settings()
    except (OSError, ValueError, RuntimeError):
        for name in reversed(applied):
            target = targets[name]
            if _existing_bytes(target) == new[name]:
                _replace(target, old[name])
        raise
    return archive


def _layout_actions(settings):
    if not isinstance(settings, dict):
        raise ValueError('invalid AF3 layout settings')
    for key, value in settings.items():
        if not re.fullmatch(r'[a-zA-Z0-9_.-]+', key):
            raise ValueError('invalid AF3 setting name')
        if value is False or value == '':
            yield f'Skin.Reset({key})'
        elif value is True:
            yield f'Skin.SetBool({key})'
        elif isinstance(value, str) and not any(c in value for c in '\r\n\0'):
            escaped = value.replace('\\', '\\\\').replace('"', '\\"')
            yield f'Skin.SetString({key},"{escaped}")'
        else:
            raise ValueError(f'invalid AF3 setting: {key}')


def _layout_settings(source, overrides, theme):
    bundled = json.loads((source / 'SKIN-SETTINGS.JSON').read_bytes())
    layout = json.loads(_preset_bytes(source, 'SKIN-SETTINGS.JSON', overrides))
    if not all(isinstance(settings, dict) for settings in (bundled, layout, theme)):
        raise ValueError('invalid AF3 layout settings')

    layout_keys = {key.lower() for key in bundled}
    metadata_keys = {key.lower() for key in _PORTABLE_METADATA['skin']}
    extra = {key: value for key, value in theme.items()
             if key.lower() not in layout_keys | metadata_keys}
    reserved = metadata_keys | {key.lower() for key in extra}
    return {**extra, **{key: value for key, value in layout.items() if key.lower() not in reserved}}


def _theme_settings():
    import xbmc

    if not xbmc.getCondVisibility('System.AddonIsEnabled(context.south_fork.theme)'):
        return {}
    import xbmcaddon
    import xbmcvfs

    addon = xbmcaddon.Addon('context.south_fork.theme')
    root = Path(xbmcvfs.translatePath(addon.getAddonInfo('path')))
    try:
        return json.loads((root / 'resources/custom/af3-profile/settings.json').read_bytes())
    except FileNotFoundError:
        return {}


def _metadata_settings(source, overrides=None):
    settings = json.loads(_preset_bytes(source, _METADATA_FILE, overrides))
    if not isinstance(settings, dict) or settings.keys() - _PORTABLE_METADATA.keys():
        raise ValueError('invalid AF3 metadata template')
    for group, values in settings.items():
        if (not isinstance(values, dict) or values.keys() - _PORTABLE_METADATA[group]
                or any(type(value) is not bool for value in values.values())):
            raise ValueError(f'invalid portable metadata settings: {group}')
    return settings


def _apply_metadata_preferences(addon, *, desired=None):
    import xbmc
    import xbmcaddon
    import xbmcvfs

    if xbmc.getSkinDir() != SKIN_ID:
        raise ValueError('AF3 must be active')
    source = Path(xbmcvfs.translatePath(addon.getAddonInfo('path'))) / 'resources/custom/af3-play_er'
    profile = Path(xbmcvfs.translatePath('special://profile/DATA--PLAY/'))
    if desired is None:
        desired = _metadata_settings(source, profile / 'AF3-THEME')
    helper = xbmcaddon.Addon(_TMDB_HELPER) if xbmc.getCondVisibility(f'System.HasAddon({_TMDB_HELPER})') else None
    skin = desired.get('skin', {})
    helper_values = {key: value for key, value in desired.get('tmdb_helper', {}).items()
                     if helper and helper.getSetting(key).lower() in ('true', 'false')}

    def skin_value(key):
        return xbmc.getCondVisibility(f'Skin.HasSetting({key})')

    before_skin = {key: old for key, value in skin.items() if (old := skin_value(key)) != value}
    before_helper = {key: old for key, value in helper_values.items()
                     if (old := helper.getSettingBool(key)) != value}
    if not before_skin and not before_helper:
        return None

    previous = {'skin': before_skin, 'tmdb_helper': before_helper}
    backups = profile / 'BACKUPS'
    backups.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix='AF3-METADATA-', dir=backups)) / _METADATA_FILE
    backup.write_text(json.dumps(previous, indent=4) + '\n', encoding='utf-8')
    try:
        for action in _layout_actions({key: skin[key] for key in before_skin}):
            xbmc.executebuiltin(action, wait=True)
        for key in before_helper:
            helper.setSettingBool(key, helper_values[key])
        if (any(skin_value(key) != skin[key] for key in before_skin)
                or any(helper.getSettingBool(key) != helper_values[key] for key in before_helper)):
            raise RuntimeError('AF3 metadata settings did not apply')
    except Exception:
        for action in _layout_actions(before_skin):
            xbmc.executebuiltin(action, wait=True)
        for key, value in before_helper.items():
            helper.setSettingBool(key, value)
        raise
    xbmc.log(f'| PLAY.ER | :: AF3 METADATA - backup: {backup.parent}', xbmc.LOGINFO)
    return backup


def apply_metadata_from_settings(addon, handle):
    import xbmc
    import xbmcplugin

    succeeded = False
    try:
        _apply_metadata_preferences(addon)
        succeeded = True
    except (OSError, ValueError, RuntimeError) as error:
        xbmc.log(f'| PLAY.ER | :: AF3 METADATA - {error}', xbmc.LOGERROR)
    finally:
        if handle >= 0:
            xbmcplugin.endOfDirectory(handle, succeeded=succeeded, cacheToDisc=False)


def apply_from_settings(addon, *, search=False):
    import xbmc
    import xbmcgui
    import xbmcvfs

    title = addon.getLocalizedString(33085 if search else 33076)
    dialog = xbmcgui.Dialog()
    if xbmc.getSkinDir() != SKIN_ID or not xbmc.getCondVisibility('System.HasAddon(script.skinvariables)'):
        dialog.ok(title, addon.getLocalizedString(33079))
        return
    user = xbmc.getInfoLabel('Skin.String(SkinVariables.SkinUser)')
    if any(character in user for character in ('/', '\\', '\0')):
        dialog.ok(title, addon.getLocalizedString(33079))
        return
    folder = f'{SKIN_ID}-{user}' if user else SKIN_ID
    destination = Path(xbmcvfs.translatePath('special://profile/addon_data/script.skinvariables/nodes/')) / folder
    if not dialog.yesno(title, addon.getLocalizedString(33087 if search else 33078)):
        return
    source = Path(xbmcvfs.translatePath(addon.getAddonInfo('path'))) / 'resources/custom/af3-play_er'
    data = Path(xbmcvfs.translatePath('special://profile/DATA--PLAY/'))
    overrides = data / 'AF3-THEME'
    backups = data / 'BACKUPS'
    try:
        if search:
            defaults = Path(xbmcvfs.translatePath('special://skin/shortcuts/'))
            backup = install_search_widgets(source, destination, backups, defaults, overrides=overrides)
        else:
            settings = _layout_settings(source, overrides, _theme_settings())
            metadata = _metadata_settings(source, overrides)
            startup_key = next((key for key in settings if key.lower() == 'startup.videopath'), None)
            if settings.get(startup_key):
                startup = settings[startup_key]
                if isinstance(startup, str):
                    current = xbmc.getInfoLabel(f'Skin.String({startup_key})')
                    different_local_video = (current and xbmcvfs.exists(current)
                        and xbmcvfs.translatePath(current) != xbmcvfs.translatePath(startup))
                    if not xbmcvfs.exists(startup) or (
                            different_local_video and not (overrides / 'SKIN-SETTINGS.JSON').is_file()):
                        settings.pop(startup_key)
            actions = dict(zip(settings, _layout_actions(settings)))
            previous = {key: (xbmc.getCondVisibility(f'Skin.HasSetting({key})') if isinstance(value, bool)
                              else xbmc.getInfoLabel(f'Skin.String({key})'))
                        for key, value in settings.items()}
            previous = {key: value for key, value in previous.items() if value != settings[key]}
            rollback = dict(zip(previous, _layout_actions(previous)))

            def apply_settings():
                applied = []
                try:
                    for key in previous:
                        applied.append(key)
                        xbmc.executebuiltin(actions[key], wait=True)
                    _apply_metadata_preferences(addon, desired=metadata)
                except (OSError, ValueError, RuntimeError):
                    for key in reversed(applied):
                        xbmc.executebuiltin(rollback[key], wait=True)
                    raise

            backup = install_preset(source, destination, backups,
                                    viewtypes_path=destination.parent.parent / _VIEWTYPES_FILE,
                                    previous_settings=previous, overrides=overrides,
                                    apply_settings=apply_settings)
    except (OSError, ValueError, RuntimeError) as error:
        xbmc.log(f'| PLAY.ER | :: AF3 PRESET - {error}', xbmc.LOGERROR)
        dialog.ok(title, addon.getLocalizedString(33080))
        return
    if backup is None:
        dialog.notification(title, addon.getLocalizedString(33088))
        return
    xbmc.log(f'| PLAY.ER | :: AF3 PRESET - backup: {backup}', xbmc.LOGINFO)
    dialog.notification(title, addon.getLocalizedString(33081))
    home = xbmcgui.Window(10000)
    for name in (_SEARCH_FILE,) if search else (*_FILES, _SEARCH_FILE):
        home.clearProperty(f'SkinVariables.ShortcutsNode.{folder}-{name}')
    stamp = str(time_ns())
    home.setProperty('SkinVariables.ShortcutsNode.Reload', stamp)
    xbmc.executebuiltin(f'Skin.SetString(Shortcuts.RebuildDateTime,{stamp})', wait=True)
    has_rules = Path(xbmcvfs.translatePath(_BUILD_RULES)).is_file()
    if search:
        rebuild = (f'"run_executebuiltin={_BUILD_RULES}",use_rules' if has_rules
                   else 'action=buildtemplate,force=true,background=true')
    else:
        # Kodi dispatches RunScript asynchronously. Run both actions inside
        # one invocation so the template reload sees the new views.
        template = (f'run_executebuiltin={_BUILD_RULES}&use_rules=True' if has_rules
                    else 'action=buildtemplate&force=true&background=true')
        rebuild = (f'"run_executebuiltin=route=action=buildviews&force=true&no_reload=true'
                   f'||route={template}"')
    xbmc.executebuiltin(f'RunScript(script.skinvariables,{rebuild})')
