"""
Motor de Katphi Sync. Sin Qt: se ejecuta en un hilo aparte con instantáneas
que el hilo de la interfaz saca de los datos locales.

Modelo
------
Cada colección (marcadores, contraseñas...) es un conjunto de registros
{id: {"d": datos | None, "m": fecha_cambio, "o": equipo_origen}}. d = None es
una lápida (borrado). Dos versiones de un registro se resuelven por la más
reciente (m, y en empate el id del equipo): «gana el último cambio».

Cada equipo escribe solo su fichero data/<equipo>/<colección>.bin con su
vista fusionada y lee los de los demás. Como cada vista ya incluye lo que el
equipo vio de los otros, todas convergen aunque nunca coincidan conectados.

Cambios locales
---------------
El estado guarda la huella de cada registro tal como quedó en local tras la
última sincronización («local»). Comparándola con la instantánea actual:

- registro nuevo en local       -> versión con fecha = la que da el adaptador
                                   (o 0 si ya existía en la cuenta: en el
                                   primer enlace de un equipo gana la cuenta)
- registro con otra huella      -> edición local, fecha = ahora
- registro que ya no está       -> lápida, fecha = ahora

Si aplicar un cambio en local falla, su huella anterior se conserva: el
siguiente ciclo lo reintenta y nunca lo confunde con un borrado local.

Colecciones por equipo (las pestañas abiertas) no se fusionan: cada equipo
publica la suya y lee las de los demás.
"""
from __future__ import annotations

from katphi_sync_i18n import tr
import json
import logging
import platform
import time
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Set

from .backends import BackendError, StorageBackend
from .crypto import CryptoError, decrypt_json, encrypt_json, key_id, record_hash

logger = logging.getLogger(__name__)

TOMBSTONE_TTL = 90 * 86400
DEVICE_STALE = 365 * 86400
FORMAT = 1
KEYS_FILE = "keys.json"


def device_file(device_id: str) -> str:
    return f"devices/{device_id}.bin"


def data_file(device_id: str, collection: str) -> str:
    return f"data/{device_id}/{collection}.bin"


def _aad(kind: str, device_id: str, collection: str = "") -> str:
    return f"katphi-sync|{kind}|{device_id}|{collection}"


def _newer(a: dict, b: Optional[dict]) -> bool:
    """¿a gana a b?"""
    if b is None:
        return True
    return (float(a.get("m", 0)), str(a.get("o", ""))) > (float(b.get("m", 0)), str(b.get("o", "")))


@dataclass
class Snapshot:
    """Estado local de una colección: {id: datos} y fechas de los registros
    (las que el adaptador conozca)."""
    items: Dict[str, dict]
    hints: Dict[str, float] = field(default_factory=dict)


@dataclass
class CollectionPlan:
    records: Dict[str, dict]
    upserts: Dict[str, dict]
    deletes: List[str]
    previous_local: Dict[str, str]


@dataclass
class SyncPlan:
    collections: Dict[str, CollectionPlan] = field(default_factory=dict)
    scoped: Dict[str, Dict[str, dict]] = field(default_factory=dict)  # colección -> equipo -> datos
    devices: List[dict] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    uploaded: int = 0

    def change_count(self) -> int:
        return sum(len(p.upserts) + len(p.deletes) for p in self.collections.values())


class KeyChanged(CryptoError):
    """Otro equipo cambió la clave de la cuenta: hay que volver a entrar."""


class SyncEngine:

    def __init__(self, backend: StorageBackend, account_key: bytes, device_id: str,
                 device_name: str, state: dict):
        self.backend = backend
        self.key = account_key
        self.device_id = device_id
        self.device_name = device_name
        self.state = state
        state.setdefault("collections", {})

    # ── Ciclo completo ───────────────────────────────────────────────────

    def run(self, snapshots: Dict[str, Snapshot], scoped: Dict[str, dict],
            now: Optional[float] = None) -> SyncPlan:
        """Lee, fusiona y sube. Devuelve lo que hay que aplicar en local; el
        estado nuevo se fija con commit() cuando se haya aplicado."""
        now = time.time() if now is None else now
        self._check_key()
        plan = SyncPlan()
        devices = self._read_devices()
        others = [d["id"] for d in devices if d.get("id") != self.device_id]

        for name, snap in snapshots.items():
            plan.collections[name] = self._sync_collection(name, snap, others, now, plan)

        for name, payload in scoped.items():
            self._write_blob(data_file(self.device_id, name),
                             {"format": FORMAT, "collection": name, "device": self.device_id,
                              "written": now, "payload": payload},
                             _aad("data", self.device_id, name), plan,
                             cache_key=f"scoped:{name}")
            plan.scoped[name] = {}
            for other in others:
                blob = self._read_other(data_file(other, name), _aad("data", other, name), plan)
                if blob is not None:
                    plan.scoped[name][other] = blob.get("payload")

        me = {"id": self.device_id, "name": self.device_name,
              "platform": platform.system() or "", "last_sync": now, "format": FORMAT}
        # Se resube como mucho una vez por hora solo para refrescar last_sync
        self._write_blob(device_file(self.device_id), me, _aad("device", self.device_id), plan,
                         content={**me, "last_sync": int(now // 3600)})
        plan.devices = [d for d in devices if d.get("id") != self.device_id] + [me]
        return plan

    def commit(self, plan: SyncPlan, failures: Optional[Dict[str, Set[str]]] = None,
               now: Optional[float] = None) -> dict:
        """Estado tras aplicar el plan; failures son los ids que no se pudieron aplicar."""
        failures = failures or {}
        for name, cp in plan.collections.items():
            failed = failures.get(name, set())
            local = {rid: record_hash(rec["d"]) for rid, rec in cp.records.items()
                     if rec.get("d") is not None}
            for rid in failed:
                if rid in cp.previous_local:
                    local[rid] = cp.previous_local[rid]
                else:
                    local.pop(rid, None)
            entry = self.state["collections"].setdefault(name, {})
            entry["records"] = cp.records
            entry["local"] = local
        self.state["last_sync"] = time.time() if now is None else now
        self.state["key_id"] = key_id(self.key)
        return self.state

    # ── Colecciones ──────────────────────────────────────────────────────

    def _sync_collection(self, name: str, snap: Snapshot, others: Iterable[str],
                         now: float, plan: SyncPlan) -> CollectionPlan:
        entry = self.state["collections"].get(name, {})
        records: Dict[str, dict] = {k: dict(v) for k, v in entry.get("records", {}).items()}
        previous_local: Dict[str, str] = dict(entry.get("local", {}))

        # 1. Lo que han escrito los demás equipos
        for other in others:
            blob = self._read_other(data_file(other, name), _aad("data", other, name), plan)
            if not blob:
                continue
            for rid, rec in (blob.get("records") or {}).items():
                if isinstance(rec, dict) and _newer(rec, records.get(rid)):
                    records[rid] = {"d": rec.get("d"), "m": float(rec.get("m", 0)),
                                    "o": str(rec.get("o", other))}

        # 2. Cambios locales desde la última sincronización
        for rid, data in snap.items.items():
            h = record_hash(data)
            prev = previous_local.get(rid)
            current = records.get(rid)
            if prev == h:
                continue
            if current is not None and current.get("d") is not None and \
                    record_hash(current["d"]) == h:
                continue    # ya coincide con la cuenta
            if prev is None:
                hint = snap.hints.get(rid)
                stamp = float(hint) if hint else (0.0 if current is not None else now)
            else:
                stamp = now
            candidate = {"d": data, "m": stamp, "o": self.device_id}
            if _newer(candidate, current):
                records[rid] = candidate
        for rid in previous_local:
            if rid not in snap.items:
                current = records.get(rid)
                if current is None or current.get("d") is not None:
                    tomb = {"d": None, "m": now, "o": self.device_id}
                    if _newer(tomb, current):
                        records[rid] = tomb

        # 3. Lápidas caducadas
        for rid in [r for r, rec in records.items()
                    if rec.get("d") is None and rec.get("m", 0) < now - TOMBSTONE_TTL]:
            del records[rid]

        # 4. Subir la vista fusionada
        self._write_blob(data_file(self.device_id, name),
                         {"format": FORMAT, "collection": name, "device": self.device_id,
                          "written": now, "records": records},
                         _aad("data", self.device_id, name), plan,
                         cache_key=f"collection:{name}", content=records)

        # 5. Qué cambia en local
        upserts, deletes = {}, []
        for rid, rec in records.items():
            local_data = snap.items.get(rid)
            if rec.get("d") is None:
                if local_data is not None:
                    deletes.append(rid)
            elif local_data is None or record_hash(local_data) != record_hash(rec["d"]):
                upserts[rid] = rec["d"]
        return CollectionPlan(records, upserts, deletes, previous_local)

    # ── E/S cifrada ──────────────────────────────────────────────────────

    def _check_key(self) -> None:
        raw = self.backend.read(KEYS_FILE)
        if raw is None:
            raise BackendError(tr("No se encuentran las claves de la cuenta en el almacenamiento "
                               "(¿se borró la carpeta katphi-sync?)."))
        try:
            remote_id = json.loads(raw.decode("utf-8")).get("key_id")
        except ValueError as e:
            raise BackendError(tr("keys.json dañado: {e}", e=e)) from e
        if remote_id and remote_id != key_id(self.key):
            raise KeyChanged(tr("La clave de la cuenta ha cambiado en otro equipo. "
                             "Vuelve a introducir la frase de sincronización."))

    def _read_devices(self) -> List[dict]:
        devices = []
        for name in self.backend.list("devices"):
            if not name.endswith(".bin"):
                continue
            dev_id = name[len("devices/"):-len(".bin")]
            raw = self.backend.read(name)
            if raw is None:
                continue
            try:
                info = decrypt_json(self.key, raw, _aad("device", dev_id))
            except CryptoError as e:
                logger.warning(tr("[Sync] Dispositivo %s ilegible: %s"), dev_id, e)
                continue
            if info.get("id") == dev_id:
                devices.append(info)
        return devices

    def _read_other(self, name: str, aad: str, plan: SyncPlan) -> Optional[dict]:
        try:
            raw = self.backend.read(name)
        except BackendError as e:
            plan.errors.append(str(e))
            return None
        if raw is None:
            return None
        try:
            return decrypt_json(self.key, raw, aad)
        except CryptoError as e:
            plan.errors.append(f"{name}: {e}")
            return None

    def _write_blob(self, name: str, obj, aad: str, plan: SyncPlan,
                    cache_key: str = "", content=None) -> None:
        """Sube un bloque si su contenido cambió desde la última vez."""
        digest = record_hash(content if content is not None else
                             {k: v for k, v in obj.items() if k != "written"})
        written = self.state.setdefault("written", {})
        key = cache_key or name
        if written.get(key) == digest:
            return
        self.backend.write(name, encrypt_json(self.key, obj, aad))
        written[key] = digest
        plan.uploaded += 1

    # ── Dispositivos ─────────────────────────────────────────────────────

    def remove_device(self, device_id: str, collections: Iterable[str]) -> None:
        """Quita un equipo de la cuenta (sus datos ya están en las vistas de los demás)."""
        for name in collections:
            self.backend.delete(data_file(device_id, name))
        self.backend.delete(device_file(device_id))
