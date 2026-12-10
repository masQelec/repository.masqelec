# -*- coding: utf-8 -*-
"""Kodi firmware UI primitives. No authority to download, stage or reboot."""

import os
import re
import sys
import tempfile
import time
from pathlib import Path


REBOOT_PROMPT_SECONDS = 60
HEADING = "Actualización preparada"
LATER = "Más tarde"
REBOOT = "Reiniciar ahora"

REBOOT_NOW = "REBOOT_NOW"
TIMED_OUT = "TIMED_OUT"
REBOOT_LATER = "REBOOT_LATER"
REBOOT_BACK = "REBOOT_BACK"
REBOOT_CANCELLED = "REBOOT_CANCELLED"
CLOUD_STOPPED = "CLOUD_STOPPED"
PROMPT_RESULTS = frozenset({REBOOT_NOW, TIMED_OUT, REBOOT_LATER, REBOOT_BACK, REBOOT_CANCELLED})


def run_prompt(request):
    """Run the active Kodi skin's confirmation window in a separate invoker."""
    import xbmc
    import xbmcgui

    try:
        version = request.read_text(encoding="ascii")
    except (OSError, UnicodeError):
        return
    if not re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,4}){1,2}", version):
        return

    class Confirm(xbmcgui.WindowXMLDialog):
        result = None
        deadline = None
        window_id = None

        def onInit(self):
            try:
                self.getControl(1).setLabel(HEADING)
                self.getControl(9).setText(
                    f"KodiELEC {version} se ha descargado y verificado correctamente.\n\n"
                    "El dispositivo se reiniciará automáticamente en 60 segundos "
                    "para instalar la actualización."
                )
                self.getControl(10).setLabel(LATER)
                self.getControl(11).setLabel(REBOOT)
                for optional in (12, 20):
                    try:
                        self.getControl(optional).setVisible(False)
                    except RuntimeError:
                        pass
                self.setFocusId(10)
                self.window_id = xbmcgui.getCurrentWindowDialogId()
                self.deadline = time.monotonic() + REBOOT_PROMPT_SECONDS
            except (RuntimeError, AttributeError):
                self.result = REBOOT_CANCELLED

        def onClick(self, control_id):
            if self.result is None and self.deadline is not None:
                if control_id == 10:
                    self.result = REBOOT_LATER
                elif control_id == 11:
                    self.result = REBOOT_NOW

        def onAction(self, action):
            if self.result is None and action.getId() in (9, 10, 92):
                self.result = REBOOT_BACK

    result = REBOOT_CANCELLED
    if not xbmc.getCondVisibility("System.HasModalDialog") and request.is_file():
        try:
            dialog = Confirm("DialogConfirm.xml", str(Path(__file__).resolve().parents[1]),
                             "Default", "1080i")
            monitor = xbmc.Monitor()
            initialization_deadline = time.monotonic() + 3
            dialog.show()
            try:
                while request.is_file() and not monitor.waitForAbort(0.05):
                    if dialog.result is not None:
                        result = dialog.result
                        break
                    now = time.monotonic()
                    if dialog.deadline is None:
                        if now >= initialization_deadline:
                            break
                        continue
                    if xbmcgui.getCurrentWindowDialogId() != dialog.window_id:
                        break
                    if now >= dialog.deadline:
                        result = TIMED_OUT
                        break
            finally:
                # The service only removes the request. Let Kodi finish
                # stopping that invoker before closing this independent window.
                if not request.is_file():
                    time.sleep(0.5)
                dialog.close()
        except (RuntimeError, AttributeError):
            result = REBOOT_CANCELLED

    if request.is_file():
        try:
            response = request.with_name("response.tmp")
            response.write_text(result, encoding="ascii")
            os.replace(response, request.with_name("response"))
        except OSError:
            pass


class FirmwareUI:
    def __init__(self, gui, *, clock=time.monotonic, localize=None, monitor=None, kodi=None,
                 prompt_directory=None, wait=time.sleep):
        self.gui = gui
        self.clock = clock
        self.localize = localize
        self.monitor = monitor
        self.kodi = kodi
        self.prompt_directory = prompt_directory
        self.wait = wait
        self.progress = None
        self.last_percent = -1
        self.last_update = None

    def offer_reboot(self, publication):
        if self.monitor is None:
            return REBOOT_CANCELLED
        if self.monitor.abortRequested():
            return CLOUD_STOPPED
        # The GUI counts 60 seconds from display. Allow bounded startup and
        # close animations without treating a missing response as a timeout.
        deadline = self.clock() + REBOOT_PROMPT_SECONDS + 5
        with tempfile.TemporaryDirectory(prefix="cloud-reboot-", dir=self.prompt_directory) as directory:
            request = Path(directory) / "request"
            request.write_text(publication.version, encoding="ascii")
            response = request.with_name("response")
            script = Path(__file__).resolve()
            self.kodi.executebuiltin(f'RunScript("{script}","{request}")')
            while self.clock() < deadline and not self.monitor.abortRequested():
                try:
                    result = response.read_text(encoding="ascii")
                    if self.monitor.abortRequested():
                        return CLOUD_STOPPED
                    return result if result in PROMPT_RESULTS else REBOOT_CANCELLED
                except FileNotFoundError:
                    self.wait(0.1)
        return CLOUD_STOPPED if self.monitor.abortRequested() else REBOOT_CANCELLED

    def begin_download(self, publication):
        self.close_download()
        message = self.localize(30065) if self.localize else ""
        self.notify(message or "Nueva actualización disponible. Iniciando descarga automática")
        self.progress = self.gui.DialogProgressBG()
        try:
            self.progress.create(
                "KodiELEC: actualización",
                f"Descargando {publication.version}…",
            )
        except Exception:
            self.close_download()
            raise

    def update_download(self, received, expected):
        if self.progress is None or expected <= 0 or not 0 <= received <= expected:
            return
        # 100% is reserved for completed verification, not just network bytes.
        percent = min(99, received * 100 // expected)
        now = self.clock()
        if self.last_update is not None and now - self.last_update < 1:
            return
        if percent == self.last_percent:
            return
        self.progress.update(
            percent,
            "KodiELEC: actualización",
            f"{received / 1048576:.1f} / {expected / 1048576:.1f} MiB",
        )
        self.last_percent = percent
        self.last_update = now

    def close_download(self):
        progress, self.progress = self.progress, None
        self.last_percent = -1
        self.last_update = None
        if progress is not None:
            try:
                progress.close()
            except Exception:
                pass

    def notify(self, message):
        try:
            self.gui.Dialog().notification(
                "KodiELEC", message, time=5000,
            )
        except Exception:
            pass


if __name__ == "__main__" and len(sys.argv) == 2:
    run_prompt(Path(sys.argv[1]))
