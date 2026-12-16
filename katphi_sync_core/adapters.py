"""
Adaptadores entre los datos del navegador y los registros de Katphi Sync.

Cada adaptador da una instantánea (Snapshot: {id: datos}) y aplica los
cambios que llegan de otros equipos. Se ejecutan en el hilo de la interfaz.
Una instantánea que falla lanza una excepción (nunca devuelve vacío: el motor
lo tomaría como «el usuario lo borró todo»).

Los datos de cada registro tienen que salir igual al volver a leerlos tras
aplicarlos; si no, se verían como una edición local y rebotarían.
"""
from __future__ import annotations

from katphi_sync_i18n import tr
import hashlib
import json
import logging
import os
import sqlite3
import time
import uuid
from calendar import timegm
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

from .engine import Snapshot

logger = logging.getLogger(__name__)

ROOT_GUID = "root"
ROOT_FOLDER_ID = 1
MAX_TABS = 200


class AdapterError(Exception):
    pass


class Adapter:
    name = ""
    title = ""
    description = ""
    scoped = False          # colección por equipo (no se fusiona)
    default_enabled = True

    def available(self) -> bool:
        return True

    def snapshot(self) -> Snapshot:
        raise NotImplementedError

    def apply(self, upserts: Dict[str, dict], deletes: List[str]) -> Set[str]:
        """Aplica los cambios; devuelve los ids que no se pudieron aplicar."""
        raise NotImplementedError

    def payload(self):
        """Colecciones por equipo: lo que este equipo publica."""
        raise NotImplementedError


def _sqlite_time(value) -> Optional[float]:
    """CURRENT_TIMESTAMP de SQLite ("2026-10-29 09:30:00", UTC) a epoch."""
    if not value:
        return None
    try:
        return float(timegm(time.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S")))
    except (ValueError, OverflowError):
        return None


def _stable_id(*parts) -> str:
    raw = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


# ── Marcadores ───────────────────────────────────────────────────────────

class BookmarksAdapter(Adapter):
    """bookmarks.db del navegador (carpetas jerárquicas y marcadores).

    Los ids de SQLite son locales; cada carpeta o marcador recibe un guid que
    se guarda en map_path. Un elemento visto por primera vez recibe un guid
    derivado de su contenido (carpeta padre + nombre o URL): así dos equipos
    que ya tenían el mismo marcador no lo duplican al unirse.
    """
    name = "bookmarks"
    title = tr("Marcadores")
    description = tr("Carpetas y marcadores, incluida la barra de favoritos")

    def __init__(self, db_path: str, map_path: str, on_changed: Optional[Callable] = None):
        self.db_path = db_path
        self.map_path = map_path
        self.on_changed = on_changed
        self._map = self._load_map()

    def available(self) -> bool:
        return os.path.exists(self.db_path)

    # Mapa guid <-> id local
    def _load_map(self) -> Dict[str, Dict[str, str]]:
        try:
            with open(self.map_path, encoding="utf-8") as f:
                data = json.load(f)
            return {"folder": dict(data.get("folder", {})),
                    "bookmark": dict(data.get("bookmark", {}))}
        except (OSError, ValueError):
            return {"folder": {}, "bookmark": {}}

    def _save_map(self) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.map_path)), exist_ok=True)
        tmp = self.map_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._map, f)
        os.replace(tmp, self.map_path)

    def _local_id(self, kind: str, guid: str) -> Optional[int]:
        if kind == "folder" and guid == ROOT_GUID:
            return ROOT_FOLDER_ID
        for local, g in self._map[kind].items():
            if g == guid:
                return int(local)
        return None

    def _connect(self) -> sqlite3.Connection:
        if not os.path.exists(self.db_path):
            raise AdapterError(tr("No se encuentra {db_path}", db_path=self.db_path))
        conn = sqlite3.connect(self.db_path, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _folder_data(row, parent_guid: str) -> dict:
        return {"type": "folder", "name": row["name"] or "", "parent": parent_guid,
                "position": int(row["position"] or 0)}

    @staticmethod
    def _bookmark_data(row, parent_guid: str) -> dict:
        return {"type": "bookmark", "title": row["title"] or "", "url": row["url"] or "",
                "category": row["category"] or "", "notes": row["notes"] or "",
                "tags": row["tags"] or "", "parent": parent_guid,
                "position": int(row["position"] or 0)}

    def snapshot(self) -> Snapshot:
        try:
            with self._connect() as conn:
                folders = conn.execute(
                    "SELECT id, name, parent_id, position FROM bookmark_folders ORDER BY id"
                ).fetchall()
                bookmarks = conn.execute(
                    "SELECT id, title, url, category, notes, tags, folder_id, position "
                    "FROM bookmarks ORDER BY id").fetchall()
        except sqlite3.Error as e:
            raise AdapterError(tr("No se pudieron leer los marcadores: {e}", e=e)) from e

        folder_rows = {int(r["id"]): r for r in folders}
        live_folders = {str(i) for i in folder_rows}
        live_bookmarks = {str(int(r["id"])) for r in bookmarks}
        # Olvidar ids locales que ya no existen (el motor los verá como borrados)
        self._map["folder"] = {k: v for k, v in self._map["folder"].items() if k in live_folders}
        self._map["bookmark"] = {k: v for k, v in self._map["bookmark"].items()
                                 if k in live_bookmarks}
        used = set(self._map["folder"].values()) | set(self._map["bookmark"].values())

        def unique(guid: str) -> str:
            base, n = guid, 2
            while guid in used:
                guid = f"{base}-{n}"
                n += 1
            used.add(guid)
            return guid

        guid_cache: Dict[int, str] = {ROOT_FOLDER_ID: ROOT_GUID}

        def folder_guid(fid: Optional[int], depth: int = 0) -> str:
            if fid is None or fid not in folder_rows or depth > 64:
                return ROOT_GUID
            if fid in guid_cache:
                return guid_cache[fid]
            mapped = self._map["folder"].get(str(fid))
            if mapped is None:
                row = folder_rows[fid]
                parent = folder_guid(row["parent_id"], depth + 1)
                mapped = unique(_stable_id("folder", parent, row["name"] or ""))
                self._map["folder"][str(fid)] = mapped
            guid_cache[fid] = mapped
            return mapped

        items: Dict[str, dict] = {}
        for fid, row in folder_rows.items():
            if fid == ROOT_FOLDER_ID:
                continue
            guid = folder_guid(fid)
            parent = folder_guid(row["parent_id"]) if row["parent_id"] != fid else ROOT_GUID
            items[guid] = self._folder_data(row, parent)
        for row in bookmarks:
            parent = folder_guid(row["folder_id"] if row["folder_id"] is not None else ROOT_FOLDER_ID)
            key = str(int(row["id"]))
            guid = self._map["bookmark"].get(key)
            if guid is None:
                guid = unique(_stable_id("bookmark", parent, row["url"] or ""))
                self._map["bookmark"][key] = guid
            items[guid] = self._bookmark_data(row, parent)
        self._save_map()
        return Snapshot(items)

    def apply(self, upserts: Dict[str, dict], deletes: List[str]) -> Set[str]:
        failed: Set[str] = set()
        if not upserts and not deletes:
            return failed
        try:
            conn = self._connect()
        except AdapterError:
            return set(upserts) | set(deletes)
        try:
            folders = {g: d for g, d in upserts.items() if d.get("type") == "folder"}
            marks = {g: d for g, d in upserts.items() if d.get("type") == "bookmark"}
            failed |= {g for g, d in upserts.items() if d.get("type") not in ("folder", "bookmark")}

            # Carpetas: primero las que tienen al padre ya en local
            pending = dict(folders)
            while pending:
                progress = False
                for guid, data in list(pending.items()):
                    parent = data.get("parent", ROOT_GUID)
                    if parent in pending and parent != guid:
                        continue
                    self._apply_one(conn, "folder", guid, data, failed)
                    del pending[guid]
                    progress = True
                if not progress:     # ciclo o padre perdido: a la raíz
                    for guid, data in pending.items():
                        self._apply_one(conn, "folder", guid, dict(data, parent=ROOT_GUID), failed)
                    pending.clear()
            for guid, data in marks.items():
                self._apply_one(conn, "bookmark", guid, data, failed)

            # Borrados: marcadores, luego carpetas (lo que quede dentro sube a su padre)
            for guid in deletes:
                local = self._local_id("bookmark", guid)
                if local is not None:
                    try:
                        conn.execute("DELETE FROM bookmarks WHERE id = ?", (local,))
                        self._map["bookmark"].pop(str(local), None)
                    except sqlite3.Error as e:
                        logger.error(tr("[Sync] Borrar marcador %s: %s"), guid, e)
                        failed.add(guid)
            for guid in deletes:
                local = self._local_id("folder", guid)
                if local is None or local == ROOT_FOLDER_ID:
                    continue
                try:
                    row = conn.execute("SELECT parent_id FROM bookmark_folders WHERE id = ?",
                                       (local,)).fetchone()
                    parent = row["parent_id"] if row and row["parent_id"] else ROOT_FOLDER_ID
                    conn.execute("UPDATE bookmarks SET folder_id = ? WHERE folder_id = ?",
                                 (parent, local))
                    conn.execute("UPDATE bookmark_folders SET parent_id = ? WHERE parent_id = ?",
                                 (parent, local))
                    conn.execute("DELETE FROM bookmark_folders WHERE id = ?", (local,))
                    self._map["folder"].pop(str(local), None)
                except sqlite3.Error as e:
                    logger.error(tr("[Sync] Borrar carpeta %s: %s"), guid, e)
                    failed.add(guid)
            conn.commit()
        finally:
            conn.close()
        self._save_map()
        if self.on_changed is not None:
            try:
                self.on_changed()
            except Exception as e:
                logger.error(tr("[Sync] Refrescar marcadores: %s"), e)
        return failed

    def _apply_one(self, conn, kind: str, guid: str, data: dict, failed: Set[str]) -> None:
        try:
            parent_id = self._local_id("folder", data.get("parent", ROOT_GUID)) or ROOT_FOLDER_ID
            local = self._local_id(kind, guid)
            if kind == "folder":
                values = (data.get("name", ""), parent_id, int(data.get("position", 0)))
                if local is not None and conn.execute(
                        "SELECT 1 FROM bookmark_folders WHERE id = ?", (local,)).fetchone():
                    conn.execute("UPDATE bookmark_folders SET name=?, parent_id=?, position=? "
                                 "WHERE id=?", values + (local,))
                else:
                    cur = conn.execute("INSERT INTO bookmark_folders (name, parent_id, position) "
                                       "VALUES (?, ?, ?)", values)
                    self._map["folder"][str(cur.lastrowid)] = guid
            else:
                values = (data.get("title", ""), data.get("url", ""), data.get("category", ""),
                          data.get("notes", ""), data.get("tags", ""), parent_id,
                          int(data.get("position", 0)))
                if local is not None and conn.execute(
                        "SELECT 1 FROM bookmarks WHERE id = ?", (local,)).fetchone():
                    conn.execute("UPDATE bookmarks SET title=?, url=?, category=?, notes=?, "
                                 "tags=?, folder_id=?, position=? WHERE id=?", values + (local,))
                else:
                    cur = conn.execute(
                        "INSERT INTO bookmarks (title, url, category, notes, tags, folder_id, "
                        "position) VALUES (?, ?, ?, ?, ?, ?, ?)", values)
                    self._map["bookmark"][str(cur.lastrowid)] = guid
        except (sqlite3.Error, TypeError, ValueError) as e:
            logger.error(tr("[Sync] Aplicar %s %s: %s"), kind, guid, e)
            failed.add(guid)


# ── Contraseñas ──────────────────────────────────────────────────────────

class PasswordsAdapter(Adapter):
    """Contraseñas del gestor del navegador. Viajan cifradas de extremo a
    extremo como el resto; en local siguen cifradas con la clave del gestor."""
    name = "passwords"
    title = tr("Contraseñas")
    description = tr("Usuarios y contraseñas guardados")

    def __init__(self, password_manager):
        self.pm = password_manager
        self._index: Dict[str, Tuple[str, str]] = {}

    def available(self) -> bool:
        return self.pm is not None and getattr(self.pm, "db_path", None) is not None

    @staticmethod
    def record_id(url: str, username: str) -> str:
        return _stable_id("password", url, username)

    def snapshot(self) -> Snapshot:
        try:
            entries = self.pm.get_all_passwords()
            conn = sqlite3.connect(self.pm.db_path, timeout=5)
            try:
                dates = {(u, n): _sqlite_time(t) for u, n, t in conn.execute(
                    "SELECT url, username, updated_at FROM passwords "
                    "ORDER BY updated_at, id").fetchall()}
            finally:
                conn.close()
        except Exception as e:
            raise AdapterError(tr("No se pudieron leer las contraseñas: {e}", e=e)) from e
        if entries == [] and dates:
            # get_all_passwords() devuelve [] también cuando falla
            raise AdapterError(tr("El gestor de contraseñas no devolvió ninguna entrada."))
        items, hints, index = {}, {}, {}
        for entry in entries:
            if entry.get("undecryptable") or entry.get("password") is None:
                continue
            url, user = entry["url"], entry["username"]
            rid = self.record_id(url, user)
            items[rid] = {"url": url, "username": user, "password": entry["password"]}
            index[rid] = (url, user)
            if dates.get((url, user)):
                hints[rid] = dates[(url, user)]
        self._index = index
        return Snapshot(items, hints)

    def apply(self, upserts: Dict[str, dict], deletes: List[str]) -> Set[str]:
        failed: Set[str] = set()
        for rid, data in upserts.items():
            try:
                url, user, password = data["url"], data["username"], data["password"]
                if self.pm.get_password(url, user) is not None:
                    ok = self.pm.update_password(url, user, password)
                else:
                    ok = self.pm.save_password(url, user, password)
                if not ok:
                    failed.add(rid)
            except Exception as e:
                logger.error(tr("[Sync] Aplicar contraseña: %s"), e)
                failed.add(rid)
        for rid in deletes:
            target = self._index.get(rid)
            if target is None or not self.pm.delete_password(*target):
                failed.add(rid)
        if deletes and hasattr(self.pm, "load_passwords"):
            try:
                self.pm.load_passwords()
            except Exception:
                pass
        return failed


# ── Pestañas abiertas (por equipo) ───────────────────────────────────────

class TabsAdapter(Adapter):
    name = "tabs"
    title = tr("Pestañas abiertas")
    description = tr("Ver las pestañas abiertas en tus otros equipos")
    scoped = True

    def __init__(self, browser):
        self.browser = browser

    def payload(self) -> List[dict]:
        tm = getattr(self.browser, "tab_manager", None)
        tabs = []
        if tm is None:
            return tabs
        for i in range(tm.tabs.count()):
            view = tm.tabs.widget(i)
            if view is None:
                continue
            url = tm.tab_url(view) if hasattr(tm, "tab_url") else view.url().toString()
            if not url.startswith(("http://", "https://")):
                continue
            try:
                title = view.page().title() or tm.tabs.tabText(i)
            except Exception:
                title = tm.tabs.tabText(i)
            entry = {"url": url, "title": title[:200]}
            key = (getattr(view, "tab_extra", None) or {}).get("profile_key", "")
            if key.startswith("container:"):
                entry["container"] = key[len("container:"):]
            tabs.append(entry)
            if len(tabs) >= MAX_TABS:
                break
        return tabs


# ── Contenedores (plugin Containers) ─────────────────────────────────────

class ContainersAdapter(Adapter):
    """Contenedores y sitios asignados del plugin Containers. Solo la
    configuración: las cookies y sesiones de cada contenedor no salen del equipo."""
    name = "containers"
    title = tr("Contenedores")
    description = tr("Contenedores y sitios asignados (sin sus cookies)")

    def __init__(self, get_plugin: Callable[[], object]):
        self._get_plugin = get_plugin

    def _plugin(self):
        try:
            return self._get_plugin()
        except Exception:
            return None

    def _store(self):
        plugin = self._plugin()
        if plugin is None:
            return None
        getter = getattr(plugin, "get_store", None)
        return getter() if callable(getter) else getattr(plugin, "store", None)

    def available(self) -> bool:
        return self._store() is not None

    def snapshot(self) -> Snapshot:
        store = self._store()
        if store is None:
            raise AdapterError(tr("El plugin Containers no está cargado."))
        items, hints = {}, {}
        for c in store.list():
            rid = "c:" + c.id
            items[rid] = {"type": "container", "name": c.name, "color": c.color,
                          "icon": c.icon, "user_agent": c.user_agent}
            hints[rid] = c.modified
        for host, rule in store.rule_records().items():
            rid = "r:" + host
            items[rid] = {"type": "rule", "host": host, "container": rule["container"]}
            hints[rid] = rule["modified"]
        return Snapshot(items, hints)

    def apply(self, upserts: Dict[str, dict], deletes: List[str]) -> Set[str]:
        store = self._store()
        if store is None:
            return set(upserts) | set(deletes)
        failed: Set[str] = set()
        now = time.time()
        for rid, data in upserts.items():
            if data.get("type") == "container" and rid.startswith("c:"):
                store.upsert(dict(data, id=rid[2:], modified=now))
        for rid, data in upserts.items():
            if data.get("type") == "rule":
                if store.get(data.get("container")) is None:
                    failed.add(rid)
                else:
                    store.set_rule_record(data["host"], data["container"], now)
        controller = getattr(self._plugin(), "controller", None)
        for rid in deletes:
            if rid.startswith("r:"):
                store.unassign(rid[2:])
            elif rid.startswith("c:"):
                if controller is not None and hasattr(controller, "delete_container"):
                    controller.delete_container(rid[2:])
                else:
                    store.delete(rid[2:])
        return failed


def new_device_id() -> str:
    return uuid.uuid4().hex[:16]


def enabled_adapters(adapters: Iterable[Adapter], enabled: Dict[str, bool]) -> List[Adapter]:
    return [a for a in adapters if enabled.get(a.name, a.default_enabled) and a.available()]
