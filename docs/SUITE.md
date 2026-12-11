# Suite completa con Docker Compose

`docker-compose.suite.yml` levanta TOD con Jellyfin, qBittorrent, Prowlarr,
Radarr, Sonarr y Seerr en un solo proyecto. Cada servicio opcional tiene su
perfil de Compose: quita lo que ya tengas y apunta TOD a su URL.

La suite está pensada para un disco local: TOD descarga solo lo que vas a ver.
Real-Debrid es opcional.

## Servicios y perfiles de Compose

| Servicio | Perfiles | Puerto | Función |
|---|---|---|---|
| `tod` | siempre | `8773` | catálogo, `.strm`, reproducción y tareas |
| `jellyfin` | `jellyfin`, `full` | `8096` | biblioteca y reproducción |
| `qbittorrent` | `qbittorrent`, `full` | `8080`, `6881` | descargas y siembra |
| `prowlarr` | `prowlarr`, `full` | `9696` | indexers |
| `jackett` | `jackett` | `9117` | alternativa a Prowlarr |
| `radarr` | `radarr`, `full` | `7878` | películas |
| `sonarr` | `sonarr`, `full` | `8989` | series |
| `seerr` | `seerr`, `full` | `5055` | peticiones de los usuarios |

`seerr` usa la imagen unificada de Jellyseerr y Overseerr
(`ghcr.io/seerr-team/seerr`). `jackett` queda fuera de `full` para no duplicar
indexers con Prowlarr.

## Requisitos

- Docker Engine con Compose v2.
- Linux para el overlay de rclone (necesita FUSE y propagación `rshared`).
- Espacio en disco para `./data/`.

## Arranque rápido

```bash
cp .env.suite.example .env
# Edita PUID, PGID, TZ, TOD_WEB_ALLOWED_HOSTS y COMPOSE_PROFILES.
docker compose -f docker-compose.suite.yml up -d --build
```

La primera vez descarga las imágenes y compila TOD.

| Servicio | URL |
|---|---|
| TOD | `http://IP:8773` |
| Jellyfin | `http://IP:8096` |
| qBittorrent | `http://IP:8080` |
| Prowlarr | `http://IP:9696` |
| Radarr | `http://IP:7878` |
| Sonarr | `http://IP:8989` |
| Seerr | `http://IP:5055` |

## Elegir qué levantar

`COMPOSE_PROFILES` decide los servicios opcionales. `tod` arranca siempre.

```dotenv
# Suite habitual
COMPOSE_PROFILES=jellyfin,qbittorrent,prowlarr,radarr,sonarr,seerr

# Jellyfin y Radarr externos
COMPOSE_PROFILES=qbittorrent,prowlarr,sonarr,seerr

# Todos los servicios con perfil `full`
COMPOSE_PROFILES=full
```

Para los servicios que dejes fuera, apunta TOD a su URL real en `.env`:

```dotenv
JELLYFIN_URL=http://host.docker.internal:8096
QBIT_URL=http://host.docker.internal:8080
PROWLARR_URL=http://192.168.1.20:9696/api/v1
```

`host.docker.internal` está disponible dentro de TOD. Si el servicio externo
está en otra red de Docker, conecta esa red al contenedor `tod` o usa la IP
del host.

Si **Jellyfin es externo**, cambia también la URL que se escribe en los
`.strm`; `tod` no resuelve fuera de la red del compose:

```dotenv
TOD_PLAYBACK_BASE_URL=http://192.168.1.10:8773
TOD_WEB_ALLOWED_HOSTS=192.168.1.10
```

Usa la IP del host que ejecuta TOD, en la misma red que Jellyfin.

## Directorios

| Host | Contenedor | Uso |
|---|---|---|
| `./data/config/tod` | `/config` | base de datos y ajustes de TOD |
| `./data/config/jellyfin` | `/config` | configuración de Jellyfin |
| `./data/config/qbittorrent` | `/config` | configuración de qBittorrent |
| `./data/config/prowlarr` | `/config` | configuración de Prowlarr |
| `./data/config/radarr` | `/config` | configuración de Radarr |
| `./data/config/sonarr` | `/config` | configuración de Sonarr |
| `./data/media` | `/media` | `.strm`, películas y series |
| `./data/downloads` | `/downloads` | descargas y siembra |

Dentro de `/media`:

```text
media/
  catalogo/
    movies/     # .strm que escribe TOD
    series/
  movies/       # biblioteca de Radarr
  series/       # biblioteca de Sonarr
```

qBittorrent, Radarr, Sonarr, TOD y Jellyfin usan las mismas rutas (`/media` y
`/downloads`): no hay que traducir rutas entre ellos.

Seerr guarda su configuración en el volumen `tod_seerr-config`: su imagen
corre como UID 1000, así que el volumen debe conservar ese propietario. Copia
de seguridad:

```bash
docker run --rm -v tod_seerr-config:/config -v "$PWD":/backup alpine \
  tar czf /backup/seerr.tgz -C /config .
```

## Primeros pasos

### 1. qBittorrent

1. Abre `:8080`. Usuario `admin`; la contraseña temporal aparece en
   `docker compose -f docker-compose.suite.yml logs qbittorrent`.
2. Cámbiala y pégala en `.env` (`QBIT_PASS`) o en TOD → Configuración.
3. En **Opciones → Descargas**, usa `/downloads/complete` e
   `/downloads/incomplete`.

### 2. Prowlarr

1. Abre `:9696` y añade tus indexers.
2. Copia la API key de **Settings → General** en `.env`
   (`PROWLARR_API_KEY`) o en TOD → Configuración.

Si prefieres Jackett, activa el perfil `jackett` y usa `:9117`.

### 3. Jellyfin

1. Completa el asistente.
2. Crea una API key en **Panel → API Keys** y pégala en `.env`.
3. Añade dos bibliotecas de películas y dos de series:
   - Películas: `/media/catalogo/movies` (TOD) y `/media/movies` (Radarr).
   - Series: `/media/catalogo/series` (TOD) y `/media/series` (Sonarr).

TOD escribe `.strm`; los *arr escriben ficheros reales. Si mezclas ambas rutas
en una biblioteca, pueden duplicarse títulos.

### 4. Radarr y Sonarr

1. Copia la API key de cada servicio (**Settings → General**) si vas a usar
   el puente de TOD.
2. Añade qBittorrent como cliente de descarga:
   - Host: `qbittorrent`
   - Puerto: `8080`
   - Usuario/contraseña: los de qBittorrent
   - Categoría: `radarr` o `sonarr`
3. Añade la carpeta raíz:
   - Radarr: `/media/movies`
   - Sonarr: `/media/series`

No actives el borrado automático de descargas si quieres que TOD gestione la
siembra.

### 5. Seerr

1. Abre `:5055` y conecta Jellyfin con `http://jellyfin:8096`.
2. Conecta Radarr (`http://radarr:7878`) y Sonarr (`http://sonarr:8989`) con
   sus API keys.

### 6. TOD

El asistente de **Primeros pasos** valida las conexiones. Usa:

| Integración | URL interna |
|---|---|
| qBittorrent | `http://qbittorrent:8080` |
| Prowlarr | `http://prowlarr:9696/api/v1` |
| Jackett | `http://jackett:9117/api/v2.0` |
| Jellyfin | `http://jellyfin:8096` |

Rutas:

| Ajuste | Ruta |
|---|---|
| Carpeta de `.strm` | `/media/catalogo` |
| Biblioteca de Radarr/Sonarr | `/media` |
| Películas de Radarr | `/media/movies` |
| Series de Sonarr | `/media/series` |
| Descargas | `/downloads` |
| Descargas bajo demanda | `/downloads/ondemand` |

Añade también la API key de TMDB.

## Real-Debrid y rclone (opcional)

rclone es opcional y no se instala en la imagen normal. Si ya tienes un
`rclone.conf` y un remoto que soporte `rclone link` (el caso documentado es
1fichier), usa el overlay:

```bash
mkdir -p data/config/rclone data/rd data/rclone-cache
cp /ruta/a/tu/rclone.conf data/config/rclone/rclone.conf
# En .env: RCLONE_REMOTE=fichier: (o el nombre de tu remoto)
#          RD_API_KEY=...
#          RD_ENABLED=1
docker compose -f docker-compose.suite.yml \
               -f docker-compose.rclone.yml up -d --build
```

El overlay:

- Construye TOD con `deploy/Dockerfile.rclone` (rclone + PyNaCl), solo para
  este despliegue.
- Monta `./data/rd` con propagación `rshared` en el sidecar y en TOD.
- Usa `/dev/fuse`, `SYS_ADMIN` y `--allow-other`.
- Guarda la caché VFS en `./data/rclone-cache`.

El montaje debe ser visible en `/proc/mounts` dentro de TOD. Si tu host no
propaga montajes compartidos, la alternativa es montar rclone en el host y
añadir ese directorio como volumen a TOD.

El **interruptor de Real-Debrid** solo se usa con ficheros bajo un montaje
`fuse.rclone`.

## Actualizar

```bash
git pull
docker compose -f docker-compose.suite.yml up -d --build
```

Los datos están en `./data/` y no se modifican. Para una actualización de
versión mayor, revisa las notas de la release.

## Copias de seguridad

Copia la base de datos y los datos:

```bash
cp data/config/tod/tod.db /ruta/segura/tod-$(date +%F).db
tar czf media-$(date +%F).tgz data/config data/media
```

Seerr se guarda en su volumen; usa el comando de la sección de directorios.

## Seguridad

- No expongas `8773`, `8096` ni `8080` directamente a Internet. Usa WireGuard
  o un reverse proxy con TLS.
- Define `TOD_WEB_TOKEN` si el panel es accesible desde la LAN.
- Los secretos se guardan en `data/config/tod/tod.db` (`0600`) o en `.env`;
  ambos están fuera de git.
- No publiques `rclone.conf`, `tod.db` ni capturas con rutas o claves.

## Si algo no conecta

```bash
docker compose -f docker-compose.suite.yml ps
docker compose -f docker-compose.suite.yml logs -f tod
docker compose -f docker-compose.suite.yml logs -f qbittorrent
```

- **TOD no conecta con Jellyfin**: usa `http://jellyfin:8096` si está en el
  compose, o `http://host.docker.internal:8096` si es externo.
- **Radarr/Sonarr no conectan con qBittorrent**: host `qbittorrent`, puerto
  `8080`.
- **Jellyfin no muestra los `.strm`**: revisa que Jellyfin monta `/media` y que
  añadiste `/media/catalogo/movies`.
- **Seerr no arranca**: comprueba permisos del volumen `tod_seerr-config`.
- **rclone no monta**: revisa `/dev/fuse`, `SYS_ADMIN` y que el host permite
  `user_allow_other`.
