# -*- coding: utf-8 -*-
# FIX PRE-EMPTIVE AND FILTERS [BROADCAST REGISTERED KODI SERVICE]
from resources.lib.sharing_service import SharingListener

def run_services():
    # Kodi selects one service extension per add-on. Keep sharing on the
    # registered service thread and own the episode worker's complete lifetime.
    from threading import Event, Thread
    from episode_availability import run_service
    from resources.lib import cache_manager
    from resources.lib.smart_skip import refresh_loop
    from resources.lib.data_paths import migrate_addon_data
    migrate_addon_data()
    stop = Event()
    worker = Thread(target=run_service, args=(stop,), name='play-er-episode-watch')
    snapshots = Thread(target=refresh_loop, args=(stop,), name='play-er-skip-snapshots')
    worker.start()
    snapshots.start()
    try:
        SharingListener().run()
    finally:
        stop.set()
        worker.join()
        snapshots.join()
        cache_manager.close_mysql_pool()


if __name__ == '__main__':
    run_services()
