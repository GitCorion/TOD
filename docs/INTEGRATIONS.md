# Integraciones

TOD configura cada servicio desde **Sistema → Configuración**. Cada bloque
tiene un botón **Probar** que no guarda nada.

Prowlarr y Jackett son dos fuentes válidas de indexers. TOD puede consultar
ambas; Jackett no es un fallback público. La comprobación de salud, el RSS y la
búsqueda histórica usan la API de Prowlarr.

## qBittorrent

| Campo | Ejemplo |
|---|---|
| URL | `http://127.0.0.1:8080` (Docker: `http://qbittorrent:8080`) |
| Usuario | el de la Web UI (Docker: `admin`) |
| Contraseña | la de la Web UI del servicio |

TOD usa qBittorrent para descargar, sembrar y servir. El cliente de lectura no
expone operaciones de escritura; estas viven en `qbit_write.py` y solo se usan
desde admisión, workers y acciones explícitas.

## Prowlarr

| Campo | Ejemplo |
|---|---|
| URL | `http://127.0.0.1:9696/api/v1` |
| API key | Settings → General → API Key |

TOD toma todos los indexers habilitados, su idioma y su privacidad. Para
excluir un tracker, desactívalo en Prowlarr.

## Jackett

| Campo | Ejemplo |
|---|---|
| URL | `http://127.0.0.1:9117/api/v2.0` |
| API key | la de Jackett |

TOD consulta el indexer `all`. Cada resultado trae su indexer real y su tipo
(`public`/`private`). Puedes usar Jackett en lugar de Prowlarr o junto a él.

## Jellyfin

| Campo | Ejemplo |
|---|---|
| URL | `http://127.0.0.1:8096` (Docker: `http://jellyfin:8096`) |
| API key | Dashboard → API Keys |

TOD escribe los `.strm` en la biblioteca del catálogo y avisa a Jellyfin de
las rutas nuevas. La API key es opcional: sin ella no hay avisos de escaneo
ni detección de sesión, pero el play sigue funcionando porque un `GET` con
`Range` autoriza el prepare. Durante la reproducción, cada petición a `/play`
renueva el lease.

### Reproducción directa con fichero local

En **Configuración → Reproducción → Reproducción directa con fichero local**
(`strm_direct_local`, env `CATALOGO_STRM_DIRECT_LOCAL`) los `.strm` nuevos
contienen la **ruta absoluta del fichero** cuando ya existe en disco (o en el
mount de 1Fichier) y es legible, en vez de `http://127.0.0.1:8773/play?...`.
Así Jellyfin abre el vídeo directamente y TOD quita el proxy del medio.

- Las fuentes frías siguen escribiendo `/play?key=...&download=0`: la ruta
  directa solo se usa si el fichero está presente, también en las versiones
  (`&release=<id>`) que tengan su propio fichero.
- Si el fichero desaparece o el mount no está accesible al regenerar, el
  `.strm` vuelve a apuntar al proxy.
- `qbit-sync` reescribe los `.strm` de los títulos cuya ruta cambió, y
  `restore-strm` (04:30) reconcilia el resto. Hay que regenerar los `.strm`
  tras activar el ajuste.
- El inventario, los leases, `/catalog/lookup` y la limpieza reconstruyen la
  clave desde la ruta del fichero, así que siguen funcionando con `.strm`
  directos. Los leases se renuevan igual: evitan mover un pack mientras se
  está viendo.
- Tras cambiar la fuente preferida de un título con fichero local, hay que
  regenerar su `.strm` para que apunte al nuevo fichero.

### Arranque rápido de `.strm` (plugin Medusa)

Jellyfin sondea el `.strm` en cada reproducción. Con un torrent frío, el
ffprobe se atasca y el cliente espera al fichero completo. El plugin
`Jellyfin.Plugin.Catalogo` (Medusa) envuelve `IMediaSourceManager` y:

- pide `/media-info` a TOD (cabecera del fichero parcial: codecs, audio,
  duración y tamaño; si aún no hay fichero, metadata del release) y guarda
  los `MediaStream` del ítem;
- llama al manager interno con `allowMediaProbe=false`, así Jellyfin no
  lanza ffprobe y sirve el `.strm` en cuanto TOD tiene buffer;
- lanza `/prepare` para que TOD empiece la descarga.

`/media-info?key=...&release=...` responde:

```json
{
  "source": "ffprobe",
  "container": "matroska,webm",
  "duration_seconds": 3224.5,
  "size_bytes": 4664225386,
  "video": {"index": 0, "codec": "h264", "width": 1918, "height": 872},
  "audio": [{"index": 1, "codec": "eac3", "channels": 6, "language": "spa"}],
  "subtitles": [{"index": 3, "codec": "subrip", "language": "spa"}]
}
```

### Cooldown visible y selección manual

`/status?key=...&release=<id>` **conserva el estado real del release pedido**:
si está en cooldown devuelve `state=UNAVAILABLE`,
`playback_state=unavailable`, `reason=stream_bad_swarm` y `release_id=<id>`.
El rescate local no se aplica cuando hay `release` explícito (sólo se aplica
en la consulta sin release). Junto al estado se devuelven `versions` y
`recommended_release_id`, así el plugin Medusa puede anunciar el problema y
ofrecer alternativas en la interfaz sin reproducirlas automáticamente.

El `.strm` principal es multiversión (sin `release`) y cada variante lleva
`&release=<id>`. Abrir una variante es una selección manual: TOD respeta ese
release mientras sea reproducible, aunque haya otra fuente recomendada.

### Capacidades del dispositivo

Medusa envía `device=<JSON urlencoded>` en `/status` y `/prepare` (además de
`max_width`/`supports_4k`/`supports_dv` por compatibilidad):

```json
{"max_width":1920,"video_codecs":["h264"],"supports_4k":false,
 "supports_dv":false,"supports_hdr10":false,"audio_codecs":["aac","eac3"],
 "audio_passthrough":"off","preferred_audio":["castellano"],
 "max_bitrate_bps":120000000}
```

TOD puntúa cada versión (`versions[].match_score`) y devuelve `selection` con
`matched_release_id`, `reason` (`device_match`/`manual`) y el desglose por
release. La recomendación por dispositivo se aplica al `.strm` principal; un
`release` explícito o un `.strm` de versión siempre gana (`reason=manual`).
Si la versión elegida no es reproducible, `/prepare` responde 503 con las
alternativas en vez de sustituirla por otra en silencio.

El plugin es de servidor: el cliente sigue hablando solo con Jellyfin. TOD
no se expone; el `.strm` apunta a `127.0.0.1` y Jellyfin lo proxya. Para
amigos fuera de la red se comparten cuentas de Jellyfin (con TLS o reverse
proxy si hace falta), no el puerto `8773`.

Al actualizar el plugin a mano, para Jellyfin antes de sustituir el DLL:
copiar sobre un proceso en marcha puede provocar `BadImageFormatException`.

## Radarr y Sonarr

| Campo | Ejemplo |
|---|---|
| URL Radarr | `http://127.0.0.1:7878/api/v3` |
| URL Sonarr | `http://127.0.0.1:8989/api/v3` |
| API key | Settings → General → API Key |

TOD se integra mediante la API: biblioteca, cola, historial y reescaneo. Solo
necesita la URL y la API key. Si no se usan, se pueden dejar vacíos.

## Trailarr

TOD expone un puente compatible con la API v3 de Radarr y Sonarr para que
Trailarr descargue los tráilers directamente en las carpetas `.strm` de TOD
(solo títulos con `library_added = 1` y carpeta existente en disco):

| Conexión en Trailarr | URL |
|---|---|
| Radarr | `http://<host-tod>:8773/trailarr/radarr` |
| Sonarr | `http://<host-tod>:8773/trailarr/sonarr` |

- **API Key**: usa el `Token de acceso web` de TOD si está configurado; si no hay
  token activo, sirve cualquier clave de 32 caracteres (p. ej.
  `0123456789abcdef0123456789abcdef`).
- **Ajuste en TOD (opcional)**: en **Sistema → Configuración → Integraciones →
  Trailarr** puedes configurar `URL` (`http://127.0.0.1:7889`) y `API key` para
  probar la conexión, supervisar su estado en Inicio o lanzar `trailarr-sync`.

## Real-Debrid

Opcional. Sirve los ficheros remotos a través de Real-Debrid para evitar las
limitaciones del montaje FUSE. No está atado a un host: vale cualquier remoto
de rclone que soporte `rclone link` y que Real-Debrid sepa canjear (el caso
habitual es 1fichier). TOD solo entra en esta rama cuando se cumplen **todas**
estas condiciones:

- El interruptor **Reproducción vía Real-Debrid** está activo.
- Hay una **API key** de Real-Debrid configurada.
- El fichero está bajo un montaje `fuse.rclone` (no en un disco nativo).

| Ajuste | Env | Uso |
|---|---|---|
| Real-Debrid · API key | `RD_API_KEY` | token privado; se guarda en la base o en `.env` |
| Reproducción vía Real-Debrid | `RD_ENABLED` | interruptor (apagado por defecto) |
| rclone · configuración | `RCLONE_CONFIG` | `rclone.conf` alternativo |

`rclone.conf` se detecta automáticamente: si no indicas una ruta, TOD pregunta
a rclone (`rclone config file`) y, si no responde, usa la ruta estándar
(`$XDG_CONFIG_HOME/rclone/rclone.conf` o `~/.config/rclone/rclone.conf`). El
remoto y su contraseña `crypt` se leen de ese fichero; no hay que copiarlos a
TOD.

Flujo: `rclone link` obtiene la URL pública del fichero, TOD la canjea con
`/unrestrict/link` y sirve el fichero por rangos. Si el objeto está cifrado con
`rclone crypt`, TOD lo detecta por la cabecera `RCLONE\0\0` y descifra solo los
bloques del `Range` pedido, usando la contraseña del remoto leída de
`rclone.conf` (nunca se copia al repositorio). Para ello hace falta PyNaCl
(`pip install pynacl`).

Si Real-Debrid falla, el enlace caduca o el fichero no se puede descifrar, TOD
sirve el fichero desde el montaje como siempre: la reproducción no se queda sin
alternativa. Con el interruptor apagado no se llama a `rclone` ni a
Real-Debrid.

## TMDB

Necesario para buscar títulos, pósters, sinopsis y colecciones. Se configura
con la API key de TMDB (v3).

## Rutas y directorios

| Ajuste | Uso |
|---|---|
| Accesos `.strm` (salida) | donde TOD escribe los `.strm` que lee Jellyfin |
| Películas en Radarr | raíz de Radarr (solo lectura) |
| Series en Sonarr | raíz de Sonarr (solo lectura) |
| Raíz de la biblioteca | opcional, si ambas comparten carpeta padre |
| Descargas | raíz de descargas en qBittorrent |
| Descargas on-demand | destino de descargas del catálogo bajo demanda |
| Archivo de torrents | destino al mover torrents completados (siguiendo sembrando) |

Usa **Comprobar** para ver existencia, escritura y espacio libre.
