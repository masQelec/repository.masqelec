# -*- coding: utf-8 -*-
"""Kodi firmware UI primitives. No authority to download, stage or reboot."""

import time


class FirmwareUI:
    def __init__(self, gui, *, clock=time.monotonic):
        self.gui = gui
        self.clock = clock
        self.progress = None
        self.last_percent = -1
        self.last_update = None

    def offer_download(self, current, publication):
        size = publication.package.size_bytes / (1024 * 1024)
        return self.gui.Dialog().yesno(
            "Actualización de KodiELEC",
            f"Versión instalada: {current}\n"
            f"Nueva versión: {publication.version} ({size:.1f} MiB)\n"
            "¿Desea descargar la actualización?",
            nolabel="Más tarde",
            yeslabel="Descargar",
            defaultbutton=self.gui.DLG_YESNO_NO_BTN,
        ) is True

    def offer_reboot(self, publication):
        return self.gui.Dialog().yesno(
            "Actualización preparada",
            f"KodiELEC {publication.version} se ha verificado correctamente.\n"
            "Se instalará al reiniciar el dispositivo.\n"
            "¿Desea reiniciar ahora?",
            nolabel="Más tarde",
            yeslabel="Reiniciar ahora",
            defaultbutton=self.gui.DLG_YESNO_NO_BTN,
        ) is True

    def begin_download(self, publication):
        self.close_download()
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
