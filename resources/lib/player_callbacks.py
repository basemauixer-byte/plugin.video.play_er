"""Native Kodi callbacks must not retain the playback runtime's module globals."""
import weakref

import xbmc


class PlayerCallbacks(xbmc.Player):
    def __init__(self, controller):
        self._controller_ref = weakref.ref(controller)
        super().__init__()

    def _call(self, method, *args):
        if (controller := self._controller_ref()) is not None:
            return getattr(controller, method)(*args)

    def onAVStarted(self):
        self._call('onAVStarted')

    def onAVChange(self):
        self._call('onAVChange')

    def onPlayBackSeek(self, time, seekOffset):
        self._call('onPlayBackSeek', time, seekOffset)

    def onPlayBackPaused(self):
        self._call('onPlayBackPaused')

    def onPlayBackResumed(self):
        self._call('onPlayBackResumed')

    def onPlayBackStopped(self):
        self._call('onPlayBackStopped')

    def onPlayBackEnded(self):
        self._call('onPlayBackEnded')

    def onPlayBackError(self):
        self._call('onPlayBackError')
