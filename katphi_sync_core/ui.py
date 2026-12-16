"""Panel lateral de Katphi Sync: alta del equipo y estado de la sincronización."""
from __future__ import annotations

from katphi_sync_i18n import tr
import time
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDialog,
                               QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout,
                               QLabel, QLineEdit, QMenu, QMessageBox, QPushButton,
                               QRadioButton, QStackedWidget, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from base_panel import BasePanel

from .crypto import WrongPassphrase, check_passphrase_strength

INTERVALS = [(5, tr("Cada 5 minutos")), (10, tr("Cada 10 minutos")), (30, tr("Cada 30 minutos")),
             (60, tr("Cada hora"))]


def _muted(text: str) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet("color: #888; background: transparent;")
    return label


def _section(text: str) -> QLabel:
    label = QLabel(text.upper())
    label.setStyleSheet("font-size: 10px; font-weight: 600; letter-spacing: 0.8px; "
                        "padding-top: 6px; background: transparent;")
    return label


def ago(ts: Optional[float]) -> str:
    if not ts:
        return tr("nunca")
    delta = max(0, time.time() - float(ts))
    if delta < 60:
        return tr("hace un momento")
    if delta < 3600:
        return f"hace {int(delta // 60)} min"
    if delta < 86400:
        return f"hace {int(delta // 3600)} h"
    return time.strftime("%d/%m/%Y %H:%M", time.localtime(float(ts)))


class SetupPage(QWidget):
    """Elegir almacenamiento, comprobarlo y crear la cuenta o unirse a ella."""

    def __init__(self, service, parent=None):
        super().__init__(parent)
        self.service = service
        self._account_exists: Optional[bool] = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        layout.addWidget(_muted(
            tr("Marcadores, contraseñas, pestañas y contenedores en todos tus equipos, cifrados "
            "de extremo a extremo: solo tus equipos tienen la clave. Los datos se guardan "
            "en una carpeta sincronizada o en tu servidor WebDAV.")))

        layout.addWidget(_section(tr("1. Dónde guardar los datos cifrados")))
        self.folder_radio = QRadioButton(tr("Carpeta sincronizada (Nextcloud, Syncthing, Dropbox…)"))
        self.webdav_radio = QRadioButton(tr("Servidor WebDAV (Nextcloud, ownCloud, NAS…)"))
        group = QButtonGroup(self)
        group.addButton(self.folder_radio)
        group.addButton(self.webdav_radio)
        self.folder_radio.setChecked(True)
        layout.addWidget(self.folder_radio)
        layout.addWidget(self.webdav_radio)

        self.folder_box = QWidget()
        row = QHBoxLayout(self.folder_box)
        row.setContentsMargins(0, 0, 0, 0)
        self.folder_edit = QLineEdit()
        self.folder_edit.setPlaceholderText("/home/ana/Nextcloud")
        row.addWidget(self.folder_edit, 1)
        browse = QPushButton(tr("Elegir…"))
        browse.clicked.connect(self._browse)
        row.addWidget(browse)
        layout.addWidget(self.folder_box)

        self.webdav_box = QWidget()
        form = QFormLayout(self.webdav_box)
        form.setContentsMargins(0, 0, 0, 0)
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText(tr("https://nube.ejemplo.com/remote.php/dav/files/ana/"))
        self.user_edit = QLineEdit()
        self.secret_edit = QLineEdit()
        self.secret_edit.setEchoMode(QLineEdit.Password)
        self.secret_edit.setPlaceholderText(tr("Mejor una contraseña de aplicación"))
        form.addRow(tr("Dirección"), self.url_edit)
        form.addRow(tr("Usuario"), self.user_edit)
        form.addRow(tr("Contraseña"), self.secret_edit)
        layout.addWidget(self.webdav_box)

        self.check_btn = QPushButton(tr("Comprobar"))
        self.check_btn.clicked.connect(self._probe)
        layout.addWidget(self.check_btn)

        self.step2 = QWidget()
        s2 = QVBoxLayout(self.step2)
        s2.setContentsMargins(0, 0, 0, 0)
        self.step2_title = _section(tr("2. Frase de sincronización"))
        s2.addWidget(self.step2_title)
        self.step2_help = _muted("")
        s2.addWidget(self.step2_help)
        f2 = QFormLayout()
        self.pass_edit = QLineEdit()
        self.pass_edit.setEchoMode(QLineEdit.Password)
        self.confirm_edit = QLineEdit()
        self.confirm_edit.setEchoMode(QLineEdit.Password)
        self.confirm_label = QLabel(tr("Repetir"))
        self.name_edit = QLineEdit(service.device_name)
        f2.addRow(tr("Frase"), self.pass_edit)
        f2.addRow(self.confirm_label, self.confirm_edit)
        f2.addRow(tr("Este equipo"), self.name_edit)
        s2.addLayout(f2)
        self.connect_btn = QPushButton(tr("Empezar a sincronizar"))
        self.connect_btn.clicked.connect(self._connect)
        s2.addWidget(self.connect_btn)
        layout.addWidget(self.step2)

        self.message = QLabel()
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        layout.addStretch()

        self.folder_radio.toggled.connect(self._update_mode)
        for edit in (self.folder_edit, self.url_edit, self.user_edit, self.secret_edit):
            edit.textChanged.connect(self._reset_probe)
        self._update_mode()
        self._reset_probe()

    def _update_mode(self, *_):
        self.folder_box.setVisible(self.folder_radio.isChecked())
        self.webdav_box.setVisible(self.webdav_radio.isChecked())
        self._reset_probe()

    def _reset_probe(self, *_):
        self._account_exists = None
        self.step2.setVisible(False)

    def _browse(self):
        folder = QFileDialog.getExistingDirectory(self, tr("Carpeta sincronizada"),
                                                  self.folder_edit.text())
        if folder:
            self.folder_edit.setText(folder)

    def backend_config(self) -> dict:
        if self.folder_radio.isChecked():
            return {"backend": "folder", "folder": self.folder_edit.text().strip()}
        return {"backend": "webdav", "url": self.url_edit.text().strip(),
                "username": self.user_edit.text().strip()}

    def _say(self, text: str, error: bool = False):
        self.message.setStyleSheet(f"color: {'#F85149' if error else '#3FB950'}; "
                                   "background: transparent;")
        self.message.setText(text)

    def _busy(self, busy: bool, text: str = ""):
        self.check_btn.setEnabled(not busy)
        self.connect_btn.setEnabled(not busy)
        if text:
            self.message.setStyleSheet("color: #888; background: transparent;")
            self.message.setText(text)

    def _probe(self):
        config, secret = self.backend_config(), self.secret_edit.text()
        self._busy(True, tr("Comprobando…"))
        self.service.run_async(lambda: self.service.probe(config, secret), self._probe_done)

    def _probe_done(self, exists, error):
        self._busy(False)
        if error is not None:
            self._say(str(error), error=True)
            return
        self._account_exists = bool(exists)
        self.step2.setVisible(True)
        self.confirm_edit.setVisible(not exists)
        self.confirm_label.setVisible(not exists)
        if exists:
            self.step2_help.setText(tr("Ya hay una cuenta de Katphi Sync ahí. Escribe la frase de "
                                    "sincronización que elegiste en tu otro equipo."))
            self.connect_btn.setText(tr("Unir este equipo"))
        else:
            self.step2_help.setText(
                tr("Elige una frase larga que recuerdes. Cifra todos tus datos y la necesitarás "
                "en cada equipo nuevo. Katphi no la conoce: si la pierdes no se puede "
                "recuperar."))
            self.connect_btn.setText(tr("Crear la cuenta y sincronizar"))
        self._say(tr("Almacenamiento disponible."))
        self.pass_edit.setFocus()

    def _connect(self):
        if self._account_exists is None:
            return
        passphrase = self.pass_edit.text()
        create = not self._account_exists
        if create:
            problem = check_passphrase_strength(passphrase)
            if problem:
                self._say(problem, error=True)
                return
            if passphrase != self.confirm_edit.text():
                self._say(tr("Las dos frases no coinciden."), error=True)
                return
        elif not passphrase:
            return
        config, secret, name = self.backend_config(), self.secret_edit.text(), \
            self.name_edit.text()
        self._busy(True, tr("Creando la cuenta…") if create else tr("Comprobando la frase…"))

        def done(key, error):
            self._busy(False)
            if error is not None:
                self._say(str(error) if not isinstance(error, WrongPassphrase)
                          else tr("La frase no es correcta."), error=True)
                return
            self.pass_edit.clear()
            self.confirm_edit.clear()
            self.service.finish_connect(config, secret, key, name)
        self.service.run_async(
            lambda: self.service.connect_device(config, secret, passphrase, create, name), done)


class StatusPage(QWidget):

    def __init__(self, service, open_url, parent=None):
        super().__init__(parent)
        self.service = service
        self.open_url = open_url
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.setStyleSheet("color: #F85149; background: transparent;")
        layout.addWidget(self.error)
        self.sync_btn = QPushButton(tr("Sincronizar ahora"))
        self.sync_btn.clicked.connect(self.service.sync_now)
        layout.addWidget(self.sync_btn)

        layout.addWidget(_section(tr("Qué se sincroniza")))
        self.checks = {}
        for adapter in service.adapters:
            check = QCheckBox(adapter.title)
            check.setToolTip(adapter.description)
            check.toggled.connect(lambda on, n=adapter.name: service.set_collection_enabled(n, on))
            self.checks[adapter.name] = (check, adapter)
            layout.addWidget(check)
        self.interval = QComboBox()
        for minutes, label in INTERVALS:
            self.interval.addItem(label, minutes)
        self.interval.currentIndexChanged.connect(
            lambda _i: service.set_interval(self.interval.currentData()))
        layout.addWidget(self.interval)

        layout.addWidget(_section(tr("Pestañas de tus otros equipos")))
        self.tabs_tree = QTreeWidget()
        self.tabs_tree.setHeaderHidden(True)
        self.tabs_tree.itemActivated.connect(self._open_item)
        layout.addWidget(self.tabs_tree, 2)

        layout.addWidget(_section(tr("Equipos")))
        self.devices_tree = QTreeWidget()
        self.devices_tree.setHeaderHidden(True)
        self.devices_tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.devices_tree.customContextMenuRequested.connect(self._device_menu)
        layout.addWidget(self.devices_tree, 1)

        self.storage = _muted("")
        layout.addWidget(self.storage)
        buttons = QHBoxLayout()
        change = QPushButton(tr("Cambiar frase…"))
        change.clicked.connect(self._change_passphrase)
        buttons.addWidget(change)
        leave = QPushButton(tr("Desconectar equipo…"))
        leave.clicked.connect(self._disconnect)
        buttons.addWidget(leave)
        layout.addLayout(buttons)

    def refresh(self):
        s = self.service
        if s.running:
            self.status.setText(tr("Sincronizando…"))
        else:
            result = f" · {s.last_result}" if s.last_result else ""
            self.status.setText(tr("Última sincronización: {value}{result}", value=ago(s.last_sync), result=result))
        self.error.setText(s.last_error)
        self.error.setVisible(bool(s.last_error))
        self.sync_btn.setEnabled(not s.running)
        for name, (check, adapter) in self.checks.items():
            check.blockSignals(True)
            check.setChecked(s.collection_enabled(name))
            available = adapter.available()
            check.setEnabled(available)
            check.setToolTip(adapter.description if available else
                             tr("{description} (no disponible: falta el plugin o los datos)", description=adapter.description))
            check.blockSignals(False)
        self.interval.blockSignals(True)
        index = self.interval.findData(s.interval_min)
        self.interval.setCurrentIndex(index if index >= 0 else 1)
        self.interval.blockSignals(False)

        self.tabs_tree.clear()
        for device_id, tabs in s.remote_tabs.items():
            parent = QTreeWidgetItem([f"{s.device_label(device_id)} ({len(tabs)})"])
            for tab in tabs:
                item = QTreeWidgetItem([tab.get("title") or tab.get("url", "")])
                item.setToolTip(0, tab.get("url", ""))
                item.setData(0, Qt.UserRole, tab.get("url", ""))
                item.setData(0, Qt.UserRole + 1, tab.get("container"))
                parent.addChild(item)
            self.tabs_tree.addTopLevelItem(parent)
            parent.setExpanded(True)
        if not s.remote_tabs:
            self.tabs_tree.addTopLevelItem(QTreeWidgetItem([tr("Ninguna todavía")]))

        self.devices_tree.clear()
        for d in s.devices:
            mine = d.get("id") == s.device_id
            label = f"{d.get('name') or d.get('id')}{tr(' (este equipo)') if mine else ''}"
            item = QTreeWidgetItem([f"{label} · {ago(d.get('last_sync'))}"])
            item.setData(0, Qt.UserRole, d.get("id"))
            self.devices_tree.addTopLevelItem(item)
        try:
            from .backends import make_backend
            self.storage.setText(make_backend(s.config).describe())
        except Exception:
            self.storage.setText("")

    def _open_item(self, item, _column=0):
        url = item.data(0, Qt.UserRole)
        if url:
            # En su contenedor si este equipo también lo tiene (plugin Containers)
            self.open_url(url, item.data(0, Qt.UserRole + 1))

    def _device_menu(self, pos):
        item = self.devices_tree.itemAt(pos)
        device_id = item.data(0, Qt.UserRole) if item else None
        if not device_id or device_id == self.service.device_id:
            return
        menu = QMenu(self)
        remove = menu.addAction(tr("Quitar de la cuenta"))
        if menu.exec(self.devices_tree.mapToGlobal(pos)) is not remove:
            return
        answer = QMessageBox.question(
            self, tr("Katphi Sync"),
            tr("¿Quitar «{value}» de la cuenta? Sus datos ya están en este equipo. Si sigue conectado volverá a aparecer; para impedirlo cambia la frase y desconéctalo en ese equipo.", value=self.service.device_label(device_id)))
        if answer == QMessageBox.Yes:
            self.service.run_async(lambda: self.service.remove_device(device_id),
                                   lambda _r, e: self._after_remove(e))

    def _after_remove(self, error):
        if error is not None:
            QMessageBox.warning(self, tr("Katphi Sync"), str(error))
        self.service.sync_now()

    def _change_passphrase(self):
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("Cambiar la frase de sincronización"))
        form = QFormLayout(dialog)
        old, new, again = QLineEdit(), QLineEdit(), QLineEdit()
        for edit in (old, new, again):
            edit.setEchoMode(QLineEdit.Password)
        form.addRow(tr("Frase actual"), old)
        form.addRow(tr("Frase nueva"), new)
        form.addRow(tr("Repetir"), again)
        form.addRow(_muted(tr("Tus otros equipos siguen sincronizando; la frase nueva solo hace "
                           "falta para unir equipos.")))
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QDialog.Accepted:
            return
        if new.text() != again.text():
            QMessageBox.warning(self, tr("Katphi Sync"), tr("Las dos frases nuevas no coinciden."))
            return
        problem = check_passphrase_strength(new.text())
        if problem:
            QMessageBox.warning(self, tr("Katphi Sync"), problem)
            return
        old_text, new_text = old.text(), new.text()

        def done(_result, error):
            if error is None:
                QMessageBox.information(self, tr("Katphi Sync"), tr("Frase cambiada."))
            elif isinstance(error, WrongPassphrase):
                QMessageBox.warning(self, tr("Katphi Sync"), tr("La frase actual no es correcta."))
            else:
                QMessageBox.warning(self, tr("Katphi Sync"), str(error))
        self.service.run_async(lambda: self.service.change_passphrase(old_text, new_text), done)

    def _disconnect(self):
        answer = QMessageBox.question(
            self, tr("Desconectar este equipo"),
            tr("Este equipo dejará de sincronizar. Sus datos locales no se borran, y los de tus "
            "otros equipos tampoco."))
        if answer == QMessageBox.Yes:
            self.service.disconnect_device()


class SyncPanel(BasePanel):

    def __init__(self, service, open_url, parent=None):
        self.service = service
        self._open_url = open_url
        super().__init__(parent)
        service.status_changed.connect(self.refresh)
        service.config_changed.connect(self.refresh)
        self.refresh()

    def setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(8)
        title = QLabel(tr("KATPHI SYNC"))
        title.setStyleSheet("font-size: 11px; font-weight: 600; letter-spacing: 0.8px; "
                            "background: transparent;")
        # Alto fijo: el botón de cerrar del panel (arriba a la derecha) no tapa el texto
        title.setFixedHeight(32)
        title.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        layout.addWidget(title)
        self.pages = QStackedWidget()
        self.setup_page = SetupPage(self.service)
        self.status_page = StatusPage(self.service, self._open_url)
        self.pages.addWidget(self.setup_page)
        self.pages.addWidget(self.status_page)
        layout.addWidget(self.pages, 1)

    def refresh(self):
        if self.service.configured:
            self.pages.setCurrentWidget(self.status_page)
            self.status_page.refresh()
        else:
            self.pages.setCurrentWidget(self.setup_page)

    def cleanup(self):
        for signal in (self.service.status_changed, self.service.config_changed):
            try:
                signal.disconnect(self.refresh)
            except (RuntimeError, TypeError):
                pass
