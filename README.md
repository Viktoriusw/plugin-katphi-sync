# Katphi Sync

Plugin gratuito y de código abierto para el navegador [Katphi](https://katphi.com).

| | |
|---|---|
| Identificador | `katphi_sync` |
| Versión | 1.0.2 |
| Tipo | Gratuito (código abierto, MIT) |
| Navegador mínimo | 3.6.0 |
| Dependencias | `cryptography`, `requests` (ya las trae el navegador) |

Marcadores, contraseñas, pestañas abiertas y contenedores en todos tus equipos, **cifrados
de extremo a extremo**. Katphi no tiene servidor de sincronización ni ve tus datos: se
guardan cifrados en un almacenamiento que ya tienes.

## Qué se sincroniza

| Colección | Detalle |
|---|---|
| Marcadores | Carpetas y marcadores de `bookmarks.db`, con etiquetas y la barra de favoritos |
| Contraseñas | Usuarios y contraseñas del gestor del navegador |
| Pestañas abiertas | Cada equipo publica las suyas; el panel muestra las de los demás para abrirlas (en su contenedor si lo tienes) |
| Contenedores | Con el plugin Containers: contenedores y sitios asignados. Nunca sus cookies ni sesiones |

Cada colección se puede desactivar. El historial no se sincroniza: el navegador no lo guarda
entre sesiones.

## Dónde se guardan los datos

- **Carpeta sincronizada**: cualquier carpeta que otro programa ya sincronice (Nextcloud,
  Syncthing, Dropbox, OneDrive, una unidad de red o un USB).
- **WebDAV**: Nextcloud, ownCloud, Box, un NAS… En Nextcloud la dirección es
  `https://tu-nube/remote.php/dav/files/<usuario>/` y conviene usar una contraseña de
  aplicación.

Dentro se crea `katphi-sync/`:

```
katphi-sync/
  keys.json                       clave de cuenta envuelta con la frase (scrypt + AES-GCM)
  devices/<equipo>.bin            nombre del equipo y última sincronización (cifrado)
  data/<equipo>/<colección>.bin   registros de la colección (cifrado)
```

Cada equipo solo escribe sus propios ficheros, así que dos equipos nunca escriben el mismo
fichero a la vez y los programas de sincronización no crean «copias en conflicto».

## Cifrado

- **Clave de cuenta**: 32 bytes aleatorios generados en el primer equipo.
- **Frase de sincronización**: la eliges al crear la cuenta y la escribes en cada equipo
  nuevo. Con scrypt (N=2¹⁶, r=8, p=1, sal aleatoria) se deriva la clave que envuelve a la de
  cuenta. La frase no se guarda en ningún sitio; si la pierdes, los datos no se pueden
  recuperar (los equipos ya conectados siguen funcionando y pueden cambiarla).
- **Datos**: JSON comprimido y cifrado con AES-256-GCM, con una subclave HKDF y un AAD que
  liga cada bloque a su equipo y colección (no se puede mover ni cambiar un bloque sin que
  falle el descifrado).
- **En el equipo**: la clave de cuenta y la contraseña WebDAV van al llavero del sistema
  (`keyring`) si existe y, si no, a QSettings, igual que la clave del gestor de contraseñas
  del navegador. El estado local se guarda cifrado con la clave de cuenta.

Cambiar la frase reenvuelve la clave de cuenta sin tocar los datos. Quitar un equipo de la
cuenta borra sus ficheros, pero si ese equipo sigue teniendo la clave puede volver a
conectarse: revocar de verdad un equipo (rotar la clave de cuenta) queda para una versión
futura.

## Cómo se fusionan los cambios

Cada elemento es un registro con su fecha de cambio. Entre dos versiones gana la más
reciente («gana el último cambio»), y los borrados viajan como lápidas durante 90 días.
Cada equipo sube su vista fusionada y lee las de los demás, así que todos convergen
aunque no coincidan conectados.

- Al unir un equipo que ya tenía datos, lo que coincide con la cuenta no se duplica (los
  marcadores reciben un id derivado de su carpeta y URL) y, en conflicto, gana la cuenta
  salvo que el dato local sea más reciente (las contraseñas guardan su fecha).
- Si aplicar un cambio en local falla, se reintenta en la siguiente pasada y nunca se toma
  por un borrado.
- Si una colección que tenía datos se lee vacía, no se sincroniza (protege de borrar todo
  en tus otros equipos por un fallo de lectura).

Se sincroniza al arrancar, cada 10 minutos (configurable), un minuto después de cambiar
marcadores y con «Sincronizar ahora».

## Estructura

```
plugin.py                 entrada del plugin (PluginBase), adaptadores y panel
plugin_info.json
assets/sync.svg
katphi_sync_core/
  crypto.py               clave de cuenta, scrypt, AES-GCM, HKDF
  backends.py             carpeta, WebDAV y memoria
  account.py              crear la cuenta, unirse, cambiar la frase
  engine.py               fusión por registro (sin Qt)
  adapters.py             marcadores, contraseñas, pestañas y contenedores
  service.py              configuración, secretos, temporizador e hilo de trabajo
  ui.py                   panel: alta del equipo y estado
tests/                    pytest (núcleo, WebDAV simulado, datos reales del navegador)
tools/package.py          genera dist/katphi_sync-<versión>.zip
```

## Desarrollo

Los tests usan el código del navegador de `../katphi-browser` (o `KATPHI_BROWSER_DIR`) y,
para la colección de contenedores, el plugin de `../plugin-katphi-containers` (o
`KATPHI_CONTAINERS_DIR`):

```bash
pip install "PySide6>=6.8.0" cryptography requests pytest
python3 -m pytest -q
```

Para probarlo en el navegador desde el código fuente: copiar la carpeta en
`plugins/katphi_sync/` y arrancar con `KATPHI_DEV=1 python3 main.py`.

## Licencia

Código abierto con licencia [MIT](LICENSE). Forma parte de
[Katphi Browser](https://github.com/Viktoriusw/katphi-browser): el navegador y todos sus plugins
son de código abierto.
