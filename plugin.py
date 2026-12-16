#!/usr/bin/env python3
"""
Katphi Sync — sincronización cifrada de extremo a extremo.

Marcadores, contraseñas, pestañas abiertas y contenedores (plugin Containers)
en todos los equipos del usuario. Los datos se cifran en el equipo con una
clave que solo conocen sus equipos (derivada de la frase de sincronización) y
se guardan en un almacenamiento que el usuario ya tiene: una carpeta
sincronizada o un servidor WebDAV. Katphi no ve ni guarda nada.
"""
from __future__ import annotations

try:
    from katphi_sync_i18n import tr
except ImportError:  # carpeta del plugin aún fuera de sys.path
    import os as _os, sys as _sys
    _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
    from katphi_sync_i18n import tr
import logging
import os
import sys

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if _PLUGIN_DIR not in sys.path:     # katphi_sync_core va dentro del plugin
    sys.path.insert(0, _PLUGIN_DIR)

from PySide6.QtCore import QSize  # noqa: E402
from PySide6.QtGui import QAction, QIcon  # noqa: E402

from plugins.plugin_base import PluginBase, PluginMetadata  # noqa: E402

logger = logging.getLogger(__name__)

PLUGIN_ID = "katphi_sync"
PLUGIN_NAME = "Katphi Sync"
PLUGIN_VERSION = "1.0.2"
ICON_PATH = os.path.join(_PLUGIN_DIR, "assets", "sync.svg")


def _is_private_mode() -> bool:
    try:
        from constants import is_private_mode
        return is_private_mode()
    except Exception:
        return "--private" in sys.argv


def data_dir(browser) -> str:
    """Carpeta de datos del perfil de usuario activo del navegador."""
    pm = getattr(browser, "profile_manager", None)
    if pm is not None and hasattr(pm, "get_profile_path"):
        try:
            return pm.get_profile_path(subdirectory="katphi_sync")
        except Exception as e:
            logger.warning(tr("[Sync] profile_manager sin ruta: %s"), e)
    try:
        from plugin_paths import _user_data_dir
        return str(_user_data_dir() / "katphi_sync")
    except Exception:
        return os.path.join(os.path.expanduser("~"), ".katphi", "katphi_sync")


class KatphiSyncPlugin(PluginBase):

    def __init__(self):
        super().__init__()
        self.browser = None
        self.service = None
        self.panel = None
        self.sidebar_action = None
        self._change_signals = []

    def get_metadata(self) -> PluginMetadata:
        return PluginMetadata(
            id=PLUGIN_ID,
            name=PLUGIN_NAME,
            version=PLUGIN_VERSION,
            author="Katphi Team",
            description=tr("Marcadores, contraseñas, pestañas y contenedores en todos tus equipos, "
                        "cifrados de extremo a extremo."),
            min_browser_version="3.6.0",
            dependencies=["cryptography", "requests"],
            permissions=["web_access", "file_system", "network_access", "ui_modification"],
            icon="assets/sync.svg",
            tags=["sync", "e2e", "encryption", "bookmarks", "passwords"],
        )

    # ── Adaptadores ──────────────────────────────────────────────────────

    def _bookmarks_db(self) -> str:
        fm = getattr(self.browser, "folders_manager", None)
        path = getattr(fm, "db_path", None) or "bookmarks.db"
        return os.path.abspath(path)

    def _refresh_bookmarks_ui(self) -> None:
        b = self.browser
        for name in ("bookmark_panel_widget",):
            widget = getattr(b, name, None)
            if widget is not None and hasattr(widget, "reload"):
                widget.reload()
        manager = getattr(b, "bookmark_manager", None)
        if manager is not None and hasattr(manager, "load_bookmarks"):
            try:
                manager.load_bookmarks()
            except Exception:
                pass
        if hasattr(b, "update_favorites_bar"):
            b.update_favorites_bar()

    def _containers_plugin(self):
        panels = getattr(self.browser, "dynamic_plugin_panels", None) or {}
        return panels.get("containers")

    def build_adapters(self, base: str):
        from katphi_sync_core.adapters import (BookmarksAdapter, ContainersAdapter,
                                          PasswordsAdapter, TabsAdapter)
        adapters = [BookmarksAdapter(self._bookmarks_db(), os.path.join(base, "bookmark_map.json"),
                                     on_changed=self._refresh_bookmarks_ui)]
        pm = getattr(self.browser, "password_manager", None)
        if pm is not None:
            adapters.append(PasswordsAdapter(pm))
        adapters.append(TabsAdapter(self.browser))
        adapters.append(ContainersAdapter(self._containers_plugin))
        return adapters

    # ── PluginBase ───────────────────────────────────────────────────────

    def initialize(self, browser_instance) -> bool:
        try:
            from katphi_sync_core.service import SyncService
            from katphi_sync_core.ui import SyncPanel

            self.browser = browser_instance
            if _is_private_mode():
                logger.info(tr("[Sync] Ventana privada: sincronización desactivada"))
                return False
            base = data_dir(browser_instance)
            self.service = SyncService(base, self.build_adapters(base))
            self.panel = SyncPanel(self.service, self.open_url)
            self.sidebar_action = self._make_action()
            self.service.status_changed.connect(self._update_action_tooltip)
            self._connect_change_signals()
            self.service.start()
            logger.info(tr("[Sync] Inicializado (%s)"), tr("configurado") if self.service.configured
                        else tr("sin configurar"))
            return True
        except Exception as e:
            logger.exception(tr("[Sync] Error al inicializar: %s"), e)
            return False

    def _connect_change_signals(self) -> None:
        """Sincronizar poco después de que el usuario cambie marcadores."""
        widget = getattr(self.browser, "bookmark_panel_widget", None)
        signal = getattr(widget, "data_changed", None)
        if signal is not None:
            signal.connect(self.service.notify_local_change)
            self._change_signals.append(signal)

    def _make_action(self) -> QAction:
        size, color = QSize(16, 16), "#A0A0A0"
        strip = getattr(self.browser, "side_strip", None)
        if strip is not None:
            size = strip.iconSize()
        getter = getattr(self.browser, "_get_nav_icon_color", None)
        if callable(getter):
            color = getter()
        try:
            from ui.core.strip_icons import build_strip_icon
            icon = build_strip_icon(ICON_PATH, color, size)
        except Exception:
            icon = QIcon(ICON_PATH)
        action = QAction(icon, PLUGIN_NAME, self.browser)
        action.setToolTip(tr("Katphi Sync"))
        action.setProperty("strip_icon_path", ICON_PATH)
        action.triggered.connect(lambda _c=False: self.toggle_panel())
        return action

    def _update_action_tooltip(self) -> None:
        if self.sidebar_action is None or self.service is None:
            return
        if self.service.running:
            tip = tr("Katphi Sync: sincronizando…")
        elif self.service.last_error:
            tip = tr("Katphi Sync: hay un problema (abre el panel)")
        elif self.service.configured:
            tip = tr("Katphi Sync: activo")
        else:
            tip = tr("Katphi Sync: sin configurar")
        self.sidebar_action.setToolTip(tip)

    def open_url(self, url: str, container: str = None) -> None:
        tm = getattr(self.browser, "tab_manager", None)
        if tm is None:
            return
        plugin = self._containers_plugin() if container else None
        controller = getattr(plugin, "controller", None)
        if controller is not None and controller.store.get(container) is not None:
            controller.open_tab(container, url)
        else:
            tm.add_new_tab(url)

    def get_panel(self):
        return self.panel

    def get_assistant_tools(self):
        """Sincronizar por voz o desde el chat del asistente (katphi_sync_core/assistant.py)."""
        if self.service is None:
            return []
        from katphi_sync_core.assistant import SyncTools
        if getattr(self, "_assistant", None) is None:
            self._assistant = SyncTools(self)
        return [self._assistant.spec()]

    def get_sidebar_action(self):
        return self.sidebar_action

    def toggle_panel(self):
        stack = getattr(self.browser, "advanced_panel_stack", None)
        if stack is None:
            return
        if stack.currentWidget() is self.panel and stack.isVisible():
            self.browser.hide_advanced_panel()
        else:
            self.browser.show_advanced_panel(self.panel)

    def shutdown(self) -> bool:
        try:
            for signal in self._change_signals:
                try:
                    signal.disconnect(self.service.notify_local_change)
                except (RuntimeError, TypeError):
                    pass
            self._change_signals = []
            if self.service is not None:
                self.service.shutdown()
            if self.panel is not None:
                self.panel.cleanup()
                stack = getattr(self.browser, "advanced_panel_stack", None)
                if stack is not None and stack.currentWidget() is self.panel:
                    self.browser.hide_advanced_panel()
                if stack is not None:
                    stack.removeWidget(self.panel)
                self.panel.deleteLater()
            if self.sidebar_action is not None and hasattr(self.browser, "side_strip"):
                self.browser.side_strip.removeAction(self.sidebar_action)
            self.panel = self.sidebar_action = None
            return True
        except Exception as e:
            logger.error(tr("[Sync] Error al cerrar: %s"), e)
            return False


# ─── Interfaz del módulo (UnifiedPluginManager) ──────────────────────────────

_plugin_instance = None


def initialize_plugin() -> bool:
    global _plugin_instance
    try:
        if _plugin_instance is None:
            _plugin_instance = KatphiSyncPlugin()
        return True
    except Exception as e:
        logger.error("[katphi_sync] initialize_plugin: %s", e)
        return False


def get_plugin_instance():
    return _plugin_instance


def get_plugin_info() -> dict:
    return {
        "id": PLUGIN_ID,
        "name": PLUGIN_NAME,
        "version": PLUGIN_VERSION,
        "premium": True,
        "available": _plugin_instance is not None,
    }


def shutdown_plugin() -> bool:
    global _plugin_instance
    if _plugin_instance is not None:
        result = _plugin_instance.shutdown()
        _plugin_instance = None
        return result
    return True


shutdown = shutdown_plugin
