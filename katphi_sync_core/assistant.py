"""
Katphi Sync desde el asistente y el control por voz: «sincroniza ahora»,
«¿cuándo se sincronizó?», «¿qué pestañas tengo en el otro equipo?», «abre la 2».
"""
from __future__ import annotations

import time

from PySide6.QtCore import QTimer

try:
    from katphi_sync_i18n import tr
except ImportError:  # pragma: no cover
    def tr(text, **kw):
        return text.format(**kw) if kw else text

WAIT_MS = 60000

PROMPT = """Katphi Sync plugin (bookmarks, passwords, tabs and containers end-to-end encrypted across the user's devices):
- <sync>now</sync> synchronizes now and reports the result; <sync>status</sync> says when it last synchronized.
- <sync>tabs</sync> lists the tabs open on the user's other devices, numbered; <sync>open N</sync> opens number N here."""

DIRECT = [
    (r"sincroniza(?:r)?(?: ahora| ya| todo)?|haz(?: una)? sincronizacion", "now"),
    (r"(?:cuando|como) (?:se sincronizo|fue la ultima sincronizacion)|estado de la sincronizacion", "status"),
    (r"(?:que|cuales) pestanas tengo (?:abiertas )?en (?:el |mi )?(?:otro|otros) (?:equipo|equipos|ordenador|movil)|"
     r"pestanas de (?:mis |los )?otros equipos", "tabs"),
    (r"abre la pestana (?:remota|del otro equipo)(?: numero)? (\w+)", "open {}"),
]

_NUMBERS = {"uno": 1, "una": 1, "primera": 1, "dos": 2, "segunda": 2, "tres": 3, "tercera": 3,
            "cuatro": 4, "cuarta": 4, "cinco": 5, "quinta": 5}


def _ago(ts) -> str:
    minutes = int(max(0, time.time() - float(ts)) // 60)
    if minutes < 1:
        return tr("hace menos de un minuto")
    if minutes < 60:
        return tr("hace {n} minutos", n=minutes)
    hours = minutes // 60
    if hours < 48:
        return tr("hace {n} horas", n=hours)
    return tr("hace {n} días", n=hours // 24)


class SyncTools:
    def __init__(self, plugin):
        self.plugin = plugin
        self._tabs = []

    def spec(self) -> dict:
        return {"tag": "sync", "name": "Katphi Sync", "prompt": PROMPT, "run": self.run,
                "direct": DIRECT, "direct_llm": False}

    def run(self, arg: str, done) -> None:
        verb, _, rest = (arg or "status").strip().partition(" ")
        verb = verb.lower()
        s = self.plugin.service
        if s is None:
            done(False, tr("Katphi Sync no está disponible."), "")
        elif not s.configured:
            done(False, tr("Katphi Sync no está configurado en este equipo; hay que hacerlo una vez en su panel."), "")
        elif verb == "now":
            self._now(s, done)
        elif verb == "status":
            if s.running:
                done(True, tr("Sincronizando ahora mismo."), "")
            elif s.last_error:
                done(False, tr("La última sincronización tuvo un problema: {e}", e=s.last_error.splitlines()[0]), "")
            elif s.last_sync:
                done(True, tr("Última sincronización {ago}.", ago=_ago(s.last_sync)), "")
            else:
                done(True, tr("Todavía no se ha sincronizado."), "")
        elif verb == "tabs":
            self._tabs = [(s.device_label(dev), t) for dev, tabs in s.remote_tabs.items() for t in tabs][:20]
            if not self._tabs:
                done(True, tr("No hay pestañas de otros equipos."), "")
                return
            spoken = "; ".join(f"{i}, {t.get('title') or t.get('url', '')} ({dev})"
                               for i, (dev, t) in enumerate(self._tabs[:8], 1))
            done(True, tr("{n} pestañas en tus otros equipos: {list}.", n=len(self._tabs), list=spoken),
                 "[Sync] Remote tabs:\n" + "\n".join(f"{i}. {t.get('title')} — {t.get('url')} ({dev})"
                                                     for i, (dev, t) in enumerate(self._tabs, 1)))
        elif verb == "open":
            key = rest.strip().lower()
            n = int(key) if key.isdigit() else _NUMBERS.get(key, 0)
            if not self._tabs:
                self._tabs = [(s.device_label(dev), t) for dev, tabs in s.remote_tabs.items() for t in tabs][:20]
            if not 1 <= n <= len(self._tabs):
                done(False, tr("No existe la pestaña {n}.", n=rest or "?"), "")
                return
            _dev, tab = self._tabs[n - 1]
            self.plugin.open_url(tab.get("url", ""), tab.get("container"))
            done(True, tr("Abriendo «{title}».", title=tab.get("title") or tab.get("url", "")), "")
        else:
            done(False, tr("Orden no válida para Katphi Sync: {arg}", arg=arg), "[Browser] Unknown <sync> command.")

    def _now(self, s, done) -> None:
        state = {"finished": False}

        def finish(*_a):
            if state["finished"] or s.running:
                return
            state["finished"] = True
            try:
                s.status_changed.disconnect(finish)
            except (RuntimeError, TypeError):
                pass
            if s.last_error:
                done(False, tr("Sincronización con problemas: {e}", e=s.last_error.splitlines()[0]), "")
            else:
                done(True, tr("Sincronizado: {result}.", result=s.last_result or tr("sin cambios")), "")

        if s.running:
            done(True, tr("Ya se está sincronizando."), "")
            return
        s.status_changed.connect(finish)
        if not s.sync_now():
            state["finished"] = True
            try:
                s.status_changed.disconnect(finish)
            except (RuntimeError, TypeError):
                pass
            done(False, tr("No se pudo empezar a sincronizar: {e}", e=s.last_error or tr("falta la clave de la cuenta")), "")
            return

        def timeout():
            if not state["finished"]:
                state["finished"] = True
                try:
                    s.status_changed.disconnect(finish)
                except (RuntimeError, TypeError):
                    pass
                done(True, tr("La sincronización sigue en marcha."), "")
        QTimer.singleShot(WAIT_MS, timeout)
