"""Keep the computer from going to sleep while downloads are running."""

import logging
import os
import subprocess
import sys
import threading

log = logging.getLogger("keepawake")


class KeepAwake:
    def __init__(self):
        self._lock = threading.Lock()
        self._active = False
        self._proc = None
        self._win_thread = None
        self._win_stop = threading.Event()

    def set(self, active: bool):
        with self._lock:
            if active == self._active:
                return
            self._active = active
            try:
                if active:
                    self._start()
                else:
                    self._stop()
            except Exception as e:  # noqa: BLE001 - never let this break a backup
                log.info("keep-awake unavailable: %s", e)

    def _start(self):
        if sys.platform == "darwin":
            # -i: no idle sleep; -w: end automatically if this app exits.
            self._proc = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
        elif os.name == "nt":
            self._win_stop.clear()
            self._win_thread = threading.Thread(target=self._windows_loop, daemon=True)
            self._win_thread.start()

    def _stop(self):
        if self._proc is not None:
            self._proc.terminate()
            self._proc = None
        if self._win_thread is not None:
            self._win_stop.set()
            self._win_thread = None

    def _windows_loop(self):
        import ctypes

        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        kernel32 = ctypes.windll.kernel32
        kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        self._win_stop.wait()
        kernel32.SetThreadExecutionState(ES_CONTINUOUS)
