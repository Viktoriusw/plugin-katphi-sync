"""
Dónde se guardan los datos cifrados. Katphi Sync no necesita un servidor
propio: vale cualquier almacenamiento que el usuario ya tenga.

- FolderBackend   una carpeta que otro programa sincroniza (Nextcloud,
                  Syncthing, Dropbox, OneDrive, una unidad de red o un USB).
- WebDAVBackend   un servidor WebDAV (Nextcloud, ownCloud, Box, NAS...).
- MemoryBackend   para los tests.

Todos guardan los mismos nombres bajo la carpeta katphi-sync/:

    keys.json                      clave de cuenta envuelta con la frase
    devices/<device_id>.bin        nombre y última sincronización del equipo
    data/<device_id>/<colección>.bin

Cada equipo solo escribe sus propios ficheros, así que dos equipos nunca
escriben el mismo fichero a la vez (los programas de sincronización de
carpetas no crean «copias en conflicto»).
"""
from __future__ import annotations

from katphi_sync_i18n import tr
import os
import posixpath
import re
import tempfile
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional
from urllib.parse import quote, unquote, urlsplit

ROOT_NAME = "katphi-sync"
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$")


class BackendError(Exception):
    """El almacenamiento no responde o rechaza la operación."""


def _check_name(name: str) -> str:
    if not _SAFE_NAME.match(name or "") or ".." in name.split("/"):
        raise BackendError(tr("Nombre de fichero no válido: {name!r}", name=name))
    return name


class StorageBackend:
    kind = ""

    def read(self, name: str) -> Optional[bytes]:
        raise NotImplementedError

    def write(self, name: str, data: bytes) -> None:
        raise NotImplementedError

    def delete(self, name: str) -> None:
        raise NotImplementedError

    def list(self, prefix: str) -> List[str]:
        """Nombres (relativos a katphi-sync/) de los ficheros bajo prefix/."""
        raise NotImplementedError

    def describe(self) -> str:
        return self.kind

    def check(self) -> None:
        """Lanza BackendError si no se puede usar."""
        self.list("devices")


class MemoryBackend(StorageBackend):
    kind = "memory"

    def __init__(self):
        self.files: Dict[str, bytes] = {}

    def read(self, name):
        return self.files.get(_check_name(name))

    def write(self, name, data):
        self.files[_check_name(name)] = bytes(data)

    def delete(self, name):
        self.files.pop(_check_name(name), None)

    def list(self, prefix):
        prefix = prefix.rstrip("/") + "/"
        return sorted(n for n in self.files if n.startswith(prefix))


class FolderBackend(StorageBackend):
    kind = "folder"

    def __init__(self, folder: str):
        if not folder:
            raise BackendError(tr("Elige una carpeta."))
        self.folder = os.path.abspath(os.path.expanduser(folder))
        self.root = os.path.join(self.folder, ROOT_NAME)

    def _path(self, name: str) -> str:
        return os.path.join(self.root, *_check_name(name).split("/"))

    def read(self, name):
        try:
            with open(self._path(name), "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None
        except OSError as e:
            raise BackendError(tr("No se pudo leer {name}: {e}", name=name, e=e)) from e

    def write(self, name, data):
        path = self._path(name)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=os.path.dirname(path))
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except OSError as e:
            raise BackendError(tr("No se pudo escribir {name}: {e}", name=name, e=e)) from e

    def delete(self, name):
        try:
            os.remove(self._path(name))
        except FileNotFoundError:
            pass
        except OSError as e:
            raise BackendError(tr("No se pudo borrar {name}: {e}", name=name, e=e)) from e

    def list(self, prefix):
        base = self._path(prefix.rstrip("/"))
        if not os.path.isdir(self.folder):
            raise BackendError(tr("La carpeta {folder} no existe o no está disponible.", folder=self.folder))
        names = []
        for dirpath, _dirs, files in os.walk(base):
            for file in files:
                if file.startswith(".tmp-"):
                    continue
                rel = os.path.relpath(os.path.join(dirpath, file), self.root)
                names.append(rel.replace(os.sep, "/"))
        return sorted(names)

    def describe(self):
        return tr("Carpeta: {folder}", folder=self.folder)


class WebDAVBackend(StorageBackend):
    """WebDAV con requests. La URL es la de la carpeta donde se creará
    katphi-sync/ (en Nextcloud: https://nube/remote.php/dav/files/<usuario>/)."""
    kind = "webdav"
    TIMEOUT = 30

    def __init__(self, url: str, username: str = "", password: str = "", session=None):
        url = (url or "").strip()
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise BackendError(tr("La dirección WebDAV debe empezar por https://"))
        self.url = url.rstrip("/") + "/"
        self.root_url = self.url + ROOT_NAME + "/"
        if session is None:
            import requests
            session = requests.Session()
        self.session = session
        if username:
            self.session.auth = (username, password)
        self._known_dirs = set()

    def _url(self, name: str) -> str:
        return self.root_url + "/".join(quote(p) for p in _check_name(name).split("/"))

    def _request(self, method: str, url: str, **kwargs):
        try:
            response = self.session.request(method, url, timeout=self.TIMEOUT, **kwargs)
        except Exception as e:  # requests.RequestException y errores de red
            raise BackendError(tr("No se pudo conectar con el servidor WebDAV: {e}", e=e)) from e
        if response.status_code in (401, 403):
            raise BackendError(tr("El servidor WebDAV rechaza el usuario o la contraseña."))
        return response

    def read(self, name):
        r = self._request("GET", self._url(name))
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise BackendError(f"GET {name}: HTTP {r.status_code}")
        return r.content

    def _ensure_dirs(self, name: str) -> None:
        parts = name.split("/")[:-1]
        url = self.root_url
        for i in range(len(parts) + 1):
            if i:
                url += quote(parts[i - 1]) + "/"
            if url in self._known_dirs:
                continue
            r = self._request("MKCOL", url)
            # 201 creada, 405 ya existía
            if r.status_code not in (201, 405, 301, 302):
                raise BackendError(f"MKCOL {url}: HTTP {r.status_code}")
            self._known_dirs.add(url)

    def write(self, name, data):
        self._ensure_dirs(_check_name(name))
        r = self._request("PUT", self._url(name), data=data,
                          headers={"Content-Type": "application/octet-stream"})
        if r.status_code not in (200, 201, 204):
            raise BackendError(f"PUT {name}: HTTP {r.status_code}")

    def delete(self, name):
        r = self._request("DELETE", self._url(name))
        if r.status_code not in (200, 204, 404):
            raise BackendError(f"DELETE {name}: HTTP {r.status_code}")

    def list(self, prefix):
        prefix = prefix.strip("/")
        names: List[str] = []
        pending = [prefix]
        while pending:
            folder = pending.pop()
            url = self.root_url + "/".join(quote(p) for p in folder.split("/")) + "/"
            r = self._request("PROPFIND", url, headers={"Depth": "1"},
                              data=b'<?xml version="1.0"?><d:propfind xmlns:d="DAV:">'
                                   b'<d:prop><d:resourcetype/></d:prop></d:propfind>')
            if r.status_code == 404:
                continue
            if r.status_code != 207:
                raise BackendError(f"PROPFIND {folder}: HTTP {r.status_code}")
            for href, is_dir in self._parse_multistatus(r.content):
                rel = self._relative(href)
                if rel is None or rel.rstrip("/") == folder:
                    continue
                if is_dir:
                    pending.append(rel.rstrip("/"))
                elif not posixpath.basename(rel).startswith("."):
                    names.append(rel)
        return sorted(names)

    def check(self) -> None:
        """La carpeta base tiene que existir y aceptar WebDAV."""
        r = self._request("PROPFIND", self.url, headers={"Depth": "0"})
        if r.status_code == 404:
            raise BackendError(tr("La carpeta WebDAV no existe en el servidor."))
        if r.status_code != 207:
            raise BackendError(tr("El servidor no responde como WebDAV (HTTP {status_code}).", status_code=r.status_code))
        self.list("devices")

    @staticmethod
    def _parse_multistatus(body: bytes):
        try:
            tree = ET.fromstring(body)
        except ET.ParseError as e:
            raise BackendError(tr("Respuesta WebDAV no válida: {e}", e=e)) from e
        ns = "{DAV:}"
        for resp in tree.iter(ns + "response"):
            href = resp.findtext(ns + "href") or ""
            is_dir = resp.find(f".//{ns}resourcetype/{ns}collection") is not None
            yield href, is_dir

    def _relative(self, href: str) -> Optional[str]:
        root_path = urlsplit(self.root_url).path
        path = unquote(urlsplit(href).path)
        root_path = unquote(root_path)
        if not path.startswith(root_path):
            return None
        return path[len(root_path):]

    def describe(self):
        return f"WebDAV: {self.url}"


def make_backend(config: dict, secret: str = "") -> StorageBackend:
    kind = config.get("backend")
    if kind == "folder":
        return FolderBackend(config.get("folder", ""))
    if kind == "webdav":
        return WebDAVBackend(config.get("url", ""), config.get("username", ""), secret)
    raise BackendError(tr("Elige dónde guardar los datos sincronizados."))
