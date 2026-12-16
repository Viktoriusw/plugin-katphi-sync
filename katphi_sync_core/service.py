"""
Servicio de Katphi Sync dentro del navegador: configuración, secretos,
estado local, temporizador y el hilo que habla con el almacenamiento.

Ciclo de una sincronización
    1. Hilo de la interfaz: instantánea de cada colección activa.
    2. Hilo aparte: SyncEngine.run() (leer, descifrar, fusionar, cifrar, subir).
    3. Hilo de la interfaz: aplicar los cambios, commit() y guardar el estado.

Secretos
    La clave de cuenta y la contraseña WebDAV van al llavero del sistema si
    hay uno (keyring); si no, a QSettings, igual que la clave del gestor de
    contraseñas del navegador. La frase de sincronización no se guarda nunca.
    El estado local (que incluye los registros sincronizados) se guarda
    cifrado con la clave de cuenta.
"""
from __future__ import annotations

from katphi_sync_i18n import tr
import copy
import json
import logging
import os
import platform
import time
from typing import Dict, List, Optional

from PySide6.QtCore import QObject, QSettings, QThread, QTimer, Signal, Slot

from . import account
from .adapters import Adapter, AdapterError, enabled_adapters, new_device_id
from .backends import BackendError, make_backend
from .crypto import CryptoError, decrypt_json, encrypt_json, key_id
from .engine import KeyChanged, Snapshot, SyncEngine, SyncPlan

logger = logging.getLogger(__name__)

KEYRING_SERVICE = "Katphi Sync"
DEFAULT_INTERVAL_MIN = 10
FIRST_SYNC_DELAY_MS = 15_000
CHANGE_DEBOUNCE_MS = 60_000
# Una instantánea vacía cuando antes había esto o más se considera un fallo de
# lectura, no un borrado de todo
EMPTY_GUARD = 3


class SecretStore:
    """Llavero del sistema con QSettings de respaldo."""

    def __init__(self, settings_app: str = "Sync"):
        self.settings = QSettings("Katphi", settings_app)

    @staticmethod
    def _keyring():
        try:
            import keyring
            from keyring.backends import fail
            if isinstance(keyring.get_keyring(), fail.Keyring):
                return None
            return keyring
        except Exception:
            return None

    def get(self, name: str) -> Optional[str]:
        kr = self._keyring()
        if kr is not None:
            try:
                value = kr.get_password(KEYRING_SERVICE, name)
                if value is not None:
                    return value
            except Exception as e:
                logger.warning(tr("[Sync] Llavero no disponible: %s"), e)
        value = self.settings.value(f"secrets/{name}")
        return str(value) if value else None

    def set(self, name: str, value: str) -> None:
        kr = self._keyring()
        if kr is not None:
            try:
                kr.set_password(KEYRING_SERVICE, name, value)
                self.settings.remove(f"secrets/{name}")
                return
            except Exception as e:
                logger.warning(tr("[Sync] Llavero no disponible, se usa QSettings: %s"), e)
        self.settings.setValue(f"secrets/{name}", value)

    def delete(self, name: str) -> None:
        kr = self._keyring()
        if kr is not None:
            try:
                kr.delete_password(KEYRING_SERVICE, name)
            except Exception:
                pass
        self.settings.remove(f"secrets/{name}")


class _Worker(QThread):
    """Ejecuta una función fuera del hilo de la interfaz."""
    done = Signal(object, object)   # resultado, excepción

    def __init__(self, fn, callback, parent=None):
        super().__init__(parent)
        self._fn = fn
        self.callback = callback

    def run(self):
        try:
            self.done.emit(self._fn(), None)
        except Exception as e:  # se entrega al hilo de la interfaz
            self.done.emit(None, e)


class SyncService(QObject):
    status_changed = Signal()
    config_changed = Signal()

    def __init__(self, data_dir: str, adapters: List[Adapter], secrets: Optional[SecretStore] = None,
                 kdf: Optional[dict] = None):
        super().__init__()
        self.data_dir = data_dir
        self.adapters = adapters
        self.secrets = secrets or SecretStore()
        self.kdf = kdf or {}            # parámetros de scrypt (los tests usan unos baratos)
        self.config: Dict = self._load_config()
        self.state: Dict = {}
        self.account_key: Optional[bytes] = None
        self.running = False
        self.last_error = ""
        self.last_result = ""
        self.devices: List[dict] = []
        self.remote_tabs: Dict[str, list] = {}
        self._worker: Optional[_Worker] = None
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.sync_now)
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.timeout.connect(self.sync_now)
        self._threads: List[_Worker] = []
        if self.configured:
            self._load_secrets_and_state()

    # ── Configuración ────────────────────────────────────────────────────

    @property
    def config_path(self) -> str:
        return os.path.join(self.data_dir, "config.json")

    @property
    def state_path(self) -> str:
        return os.path.join(self.data_dir, "state.bin")

    def _load_config(self) -> Dict:
        try:
            with open(self.config_path, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_config(self) -> None:
        os.makedirs(self.data_dir, exist_ok=True)
        tmp = self.config_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.config, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.config_path)

    @property
    def configured(self) -> bool:
        return bool(self.config.get("device_id") and self.config.get("backend"))

    @property
    def device_id(self) -> str:
        return self.config.get("device_id", "")

    @property
    def device_name(self) -> str:
        return self.config.get("device_name") or platform.node() or "Katphi"

    def collection_enabled(self, name: str) -> bool:
        adapter = next((a for a in self.adapters if a.name == name), None)
        default = adapter.default_enabled if adapter else True
        return bool(self.config.get("collections", {}).get(name, default))

    def set_collection_enabled(self, name: str, enabled: bool) -> None:
        self.config.setdefault("collections", {})[name] = bool(enabled)
        self._save_config()
        self.config_changed.emit()

    @property
    def interval_min(self) -> int:
        return int(self.config.get("interval_min", DEFAULT_INTERVAL_MIN))

    def set_interval(self, minutes: int) -> None:
        self.config["interval_min"] = int(minutes)
        self._save_config()
        if self._timer.isActive():
            self._timer.start(self.interval_min * 60_000)
        self.config_changed.emit()

    def _secret_name(self, kind: str) -> str:
        return f"{kind}:{self.device_id}"

    def _backend(self):
        secret = ""
        if self.config.get("backend") == "webdav":
            secret = self.secrets.get(self._secret_name("webdav")) or ""
        return make_backend(self.config, secret)

    def _load_secrets_and_state(self) -> None:
        raw = self.secrets.get(self._secret_name("account-key"))
        if not raw:
            self.last_error = tr("Falta la clave de la cuenta en este equipo: vuelve a unirlo.")
            return
        try:
            self.account_key = bytes.fromhex(raw)
        except ValueError:
            self.last_error = tr("La clave guardada de la cuenta está dañada: vuelve a unir el equipo.")
            return
        self.state = self._read_state()

    def _read_state(self) -> Dict:
        try:
            with open(self.state_path, "rb") as f:
                blob = f.read()
            state = decrypt_json(self.account_key, blob, f"katphi-sync|state|{self.device_id}")
            return state if isinstance(state, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, CryptoError) as e:
            logger.warning(tr("[Sync] Estado local ilegible, se empieza de cero: %s"), e)
            return {}

    def _write_state(self) -> None:
        os.makedirs(self.data_dir, exist_ok=True)
        blob = encrypt_json(self.account_key, self.state, f"katphi-sync|state|{self.device_id}")
        tmp = self.state_path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(blob)
        os.replace(tmp, self.state_path)

    # ── Alta y baja del equipo ───────────────────────────────────────────

    def probe(self, backend_config: dict, secret: str = "") -> bool:
        """¿Hay ya una cuenta en ese almacenamiento? Lanza BackendError si no se puede usar.
        (Hace E/S: llamarlo desde run_async.)"""
        backend = make_backend(backend_config, secret)
        backend.check()
        return account.account_exists(backend)

    def connect_device(self, backend_config: dict, secret: str, passphrase: str,
                       create: bool, device_name: str = "") -> bytes:
        """Crea la cuenta o une este equipo (E/S y scrypt: llamarlo desde run_async).
        Devuelve la clave de cuenta; finish_connect() la guarda en el hilo de la interfaz."""
        backend = make_backend(backend_config, secret)
        backend.check()
        if create:
            return account.create_account(backend, passphrase, **self.kdf)
        return account.join_account(backend, passphrase)

    def finish_connect(self, backend_config: dict, secret: str, account_key: bytes,
                       device_name: str = "") -> None:
        self.config = {
            **{k: v for k, v in backend_config.items() if k in ("backend", "folder", "url",
                                                                 "username")},
            "device_id": new_device_id(),
            "device_name": (device_name or "").strip() or platform.node() or "Katphi",
            "collections": self.config.get("collections", {}),
            "interval_min": self.config.get("interval_min", DEFAULT_INTERVAL_MIN),
            "connected": time.time(),
        }
        self.account_key = account_key
        self.secrets.set(self._secret_name("account-key"), account_key.hex())
        if self.config["backend"] == "webdav":
            self.secrets.set(self._secret_name("webdav"), secret)
        self.state = {"key_id": key_id(account_key)}
        self.last_error = ""
        self._save_config()
        self._write_state()
        self.config_changed.emit()
        self.start()
        self.sync_now()

    def disconnect_device(self, remove_remote: bool = True) -> None:
        """Deja de sincronizar este equipo. Los datos locales no se tocan."""
        self.stop()
        if remove_remote and self.account_key is not None:
            backend_config, secret = dict(self.config), \
                self.secrets.get(self._secret_name("webdav")) or ""
            key, device, collections = self.account_key, self.device_id, \
                [a.name for a in self.adapters]

            def remove():
                engine = SyncEngine(make_backend(backend_config, secret), key, device, "", {})
                engine.remove_device(device, collections)
            self.run_async(remove, lambda *_: None)
        for kind in ("account-key", "webdav"):
            self.secrets.delete(self._secret_name(kind))
        for path in (self.state_path, self.config_path):
            try:
                os.remove(path)
            except OSError:
                pass
        self.config, self.state, self.account_key = {}, {}, None
        self.devices, self.remote_tabs = [], {}
        self.last_error = self.last_result = ""
        self.config_changed.emit()
        self.status_changed.emit()

    def change_passphrase(self, old: str, new: str) -> None:
        """E/S y scrypt: llamarlo desde run_async."""
        account.change_passphrase(self._backend(), self.account_key, old, new, **self.kdf)

    def remove_device(self, device_id: str) -> None:
        """E/S: llamarlo desde run_async."""
        engine = SyncEngine(self._backend(), self.account_key, self.device_id, "", {})
        engine.remove_device(device_id, [a.name for a in self.adapters])

    # ── Sincronización ───────────────────────────────────────────────────

    def start(self) -> None:
        if not self.configured or self.account_key is None:
            return
        self._timer.start(max(1, self.interval_min) * 60_000)
        QTimer.singleShot(FIRST_SYNC_DELAY_MS, self.sync_now)

    def stop(self) -> None:
        self._timer.stop()
        self._debounce.stop()

    def notify_local_change(self) -> None:
        """Un dato local cambió: sincronizar en breve (agrupa cambios seguidos)."""
        if self.configured and self.account_key is not None:
            self._debounce.start(CHANGE_DEBOUNCE_MS)

    def run_async(self, fn, callback) -> None:
        """fn() en otro hilo; callback(resultado, excepción) en el de la interfaz."""
        worker = _Worker(fn, callback, self)
        self._threads.append(worker)
        # Slot de un QObject del hilo de la interfaz: la conexión va en cola
        worker.done.connect(self._on_worker_done)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    @Slot(object, object)
    def _on_worker_done(self, result, error) -> None:
        worker = self.sender()
        if worker in self._threads:
            self._threads.remove(worker)
        callback = getattr(worker, "callback", None)
        if callback is not None:
            callback(result, error)

    def sync_now(self) -> bool:
        if self.running or not self.configured or self.account_key is None:
            return False
        snapshots: Dict[str, Snapshot] = {}
        scoped: Dict[str, object] = {}
        self._adapter_map = {}
        errors = []
        previous = self.state.get("collections", {})
        for adapter in enabled_adapters(self.adapters,
                                        {a.name: self.collection_enabled(a.name)
                                         for a in self.adapters}):
            try:
                if adapter.scoped:
                    scoped[adapter.name] = adapter.payload()
                    continue
                snap = adapter.snapshot()
            except (AdapterError, Exception) as e:
                errors.append(f"{adapter.title}: {e}")
                continue
            known = len(previous.get(adapter.name, {}).get("local", {}))
            if not snap.items and known >= EMPTY_GUARD:
                errors.append(tr("{title}: no se leyó ningún dato local (había {known}); no se sincroniza para no borrarlos en tus otros equipos.", title=adapter.title, known=known))
                continue
            snapshots[adapter.name] = snap
            self._adapter_map[adapter.name] = adapter
        try:
            backend = self._backend()
        except BackendError as e:
            self._finish_error(str(e))
            return False
        engine = SyncEngine(backend, self.account_key, self.device_id, self.device_name,
                            copy.deepcopy(self.state))
        self.running = True
        self.last_error = ""
        self.status_changed.emit()
        self._pre_errors = errors
        self.run_async(lambda: (engine, engine.run(snapshots, scoped)), self._on_run_done)
        return True

    def _on_run_done(self, result, error) -> None:
        self.running = False
        if error is not None:
            if isinstance(error, KeyChanged):
                self.stop()
            self._finish_error(str(error))
            return
        engine, plan = result
        failures = {}
        for name, cp in plan.collections.items():
            adapter = self._adapter_map.get(name)
            if adapter is None:
                continue
            try:
                failed = adapter.apply(cp.upserts, cp.deletes)
            except Exception as e:
                logger.exception("[Sync] Error aplicando %s", name)
                plan.errors.append(f"{adapter.title}: {e}")
                failed = set(cp.upserts) | set(cp.deletes)
            if failed:
                failures[name] = failed
                plan.errors.append(tr("{title}: {count} cambios no se pudieron aplicar (se reintentará)", title=adapter.title, count=len(failed)))
        self.state = engine.commit(plan, failures)
        try:
            self._write_state()
        except OSError as e:
            plan.errors.append(tr("No se pudo guardar el estado local: {e}", e=e))
        self.devices = sorted(plan.devices, key=lambda d: -float(d.get("last_sync", 0)))
        self.remote_tabs = {dev: tabs for dev, tabs in plan.scoped.get("tabs", {}).items()
                            if isinstance(tabs, list)}
        errors = self._pre_errors + plan.errors
        changes = plan.change_count()
        self.last_result = (tr("Sin cambios") if not changes else
                            tr("1 cambio recibido") if changes == 1 else tr("{changes} cambios recibidos", changes=changes))
        self.last_error = "\n".join(errors[:5])
        self.status_changed.emit()

    def _finish_error(self, message: str) -> None:
        self.running = False
        self.last_error = message
        logger.warning(tr("[Sync] %s"), message)
        self.status_changed.emit()

    @property
    def last_sync(self) -> Optional[float]:
        return self.state.get("last_sync")

    def device_label(self, device_id: str) -> str:
        for d in self.devices:
            if d.get("id") == device_id:
                return d.get("name") or device_id
        return device_id

    def wait(self, msecs: int = 5000) -> None:
        for worker in list(self._threads):
            worker.wait(msecs)

    def shutdown(self) -> None:
        self.stop()
        self.wait()
