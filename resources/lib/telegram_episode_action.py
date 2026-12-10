"""Open a Telegram episode on its original provider using the Kodi plugin."""
import re
from urllib.parse import urlencode

from episode_availability import Settings


def open_episode(params, plugin):
    import xbmc
    from resources.lib import actions

    addon = plugin.addon
    settings = Settings.from_addon(addon)
    mode = params.get('mode')
    provider = params.get('source_provider')
    rpc_resolve = mode == 'play' and params.get('rpc_resolve') == '1'

    def reject():
        if rpc_resolve and plugin.handle >= 0:
            import xbmcgui
            import xbmcplugin
            xbmcplugin.setResolvedUrl(plugin.handle, False, xbmcgui.ListItem())

    if (not settings.enabled or not settings.telegram_menu or 'telegram' not in settings.channels
            or mode not in ('play', 'search') or provider != settings.provider):
        return reject()
    if mode == 'play' and (not settings.telegram_play or xbmc.Player().isPlayingVideo()):
        return reject()

    coordinate = tuple(params.get(key, '') for key in ('tmdb_id', 'season', 'episode'))
    if any(not re.fullmatch(pattern, str(value)) for value, pattern in
           zip(coordinate, (r'[1-9][0-9]{0,11}', r'[0-9]{1,4}', r'[1-9][0-9]{0,2}'))):
        return reject()
    tmdb_id, season, episode = map(int, coordinate)
    query = params.get('name', '')
    marker = re.fullmatch(r'[^\x00-\x1f]{1,220} (?:S(\d{1,4})E(\d{1,3})|(\d{1,4})x(\d{1,3}))', query, re.I)
    if not marker or tuple(int(part) for part in marker.groups() if part is not None) != (season, episode):
        return reject()

    def open_results():
        url = 'plugin://plugin.video.play_er/?' + urlencode({
            'action': 'telegram_episode', 'mode': 'search', 'source_provider': provider,
            'name': query, 'tmdb_id': tmdb_id, 'season': season, 'episode': episode,
        })
        xbmc.executebuiltin(f'ActivateWindow(Videos,"{url}",return)')

    client = plugin.tmdb_client
    show = client.get_full_details('tv', tmdb_id) if client else None
    details = client._fetch(f'tv/{tmdb_id}/season/{season}/episode/{episode}',
                            params={'append_to_response': 'credits'}) if show else None
    if not details or 'status_code' in details or details.get('success') is False:
        if mode == 'play':
            if rpc_resolve:
                return reject()
            open_results()
        else:
            # Retain an exact provider search when TMDb is temporarily unavailable.
            name = query.rsplit(' ', 1)[0]
            identity = {'name': name, 'season': season, 'episode': episode}
            meta = {'tv_show_title': name, 'title': f'S{season:02d}E{episode:02d}', 'media_type': 'episode',
                    'season': season, 'episode': episode, 'tmdb_id': tmdb_id}
            actions.search(query, plugin, apply_filters=True, source_provider=provider,
                           episode_meta=meta, episode_match=identity)
        return
    series = client._build_metadata_props(show, 'tv')
    info = client._build_metadata_props(details, 'episode')
    meta = {**series, **{key: value for key, value in info.items() if value}}
    meta.update(media_type='episode', tmdb_id=tmdb_id, season=season, episode=episode,
                title=details.get('name') or f'S{season:02d}E{episode:02d}',
                tv_show_title=series.get('title') or show.get('name', ''),
                _play_er_tmdbh_source_search=True)
    identity = {'name': query.rsplit(' ', 1)[0], 'original_name': show.get('original_name', ''),
                'season': season, 'episode': episode}
    if mode == 'search':
        actions.search(query, plugin, apply_filters=True, source_provider=provider,
                       episode_meta=meta, episode_match=identity)
        return

    candidates = actions.search(query, plugin, return_results=True, apply_filters=True,
                               source_provider=provider, episode_meta=meta, episode_match=identity)
    def can_start():
        return Settings.from_addon(addon) == settings and not xbmc.Player().isPlayingVideo()

    if not can_start():
        return reject()
    if candidates:
        selected = candidates[0]
        meta['source_title'] = selected['title']
        resolve_options = {'report_resolved': True} if rpc_resolve else {}
        if actions.resolve_video(selected['link'], provider, meta, plugin_instance=plugin,
                                 direct_play=not rpc_resolve, start_guard=can_start, **resolve_options):
            return True
    if rpc_resolve:
        return reject()
    if can_start():
        open_results()
