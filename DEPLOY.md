# Deploying apmyx Web

This guide covers self-hosting the **apmyx Web** service using Docker or Kiri Compose.

## Architecture

apmyx Web runs a FastAPI/Uvicorn server (`web/app.py`) backed by SQLite and the native apmyx download bridge, alongside **Wrapper Lite** (QEMU) for Apple Music decryption.

- **Web UI & API**: listens on `8080` (bound to `127.0.0.1` by default) behind HTTP Basic Auth.
- **Wrapper Lite**: listens on `127.0.0.1:12340` inside the container.
- **Persistent state** (`/var/lib/apmyx`): SQLite database (`state.sqlite3` — watchlists, run history, queue jobs, named profiles, and a rebuildable library index), `settings.json` (including quiet hours and templates), and Wrapper Lite runtime/session data (`wrapper-lite-qemu/`).
- **Music output** (`/music`): downloaded audio files, artwork, and lyrics.

> Never expose port `8080` or the wrapper port (`12340`) directly to the public Internet. Place apmyx Web behind a TLS reverse proxy (Caddy, Nginx, Traefik) or a private VPN (Tailscale, WireGuard).
>
> **Library Index & Quality Gaps:** The local library index in `state.sqlite3` is rebuildable from `/music`, and read-only quality-gap reporting is exposed at `GET /api/library/gaps`.

---

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `APMYX_WEB_USER` | `admin` | HTTP Basic Auth username |
| `APMYX_WEB_PASSWORD` | *(required)* | HTTP Basic Auth password (use a strong random secret) |
| `APMYX_BIND_HOST` | `127.0.0.1` | Host IP to bind port `8080` on (`0.0.0.0` for LAN access) |
| `APMYX_PORT` | `8080` | Host port mapped to container port `8080` |
| `APMYX_HOST_DATA_DIR` | `./build/local-data` | Host path mounted to `/var/lib/apmyx` |
| `APMYX_HOST_MUSIC_DIR` | `./build/local-music` | Host path (or mountpoint) mounted to `/music` |
| `APMYX_DATA_DIR` | `/var/lib/apmyx` | Persistent data directory inside the container (DB, settings, wrapper session) |
| `APMYX_MUSIC_DIR` | `/music` | Root directory for downloaded music inside the container |
| `APMYX_STOREFRONT` | `us` | Default Apple Music storefront country code |
| `APMYX_AUTOSTART_WRAPPER` | `1` | Automatically start bundled Wrapper Lite on container boot (`1` or `0`) |
| `APMYX_WRAPPER_RUNTIME` | `/var/lib/apmyx/wrapper-lite-qemu` | Directory for Wrapper Lite QEMU runtime and session |
| `APMYX_VERIFIED_FAVORITE_PLAYLIST_ID` | *(unset)* | Optional verified Favorite Songs playlist ID for watchlist polling |

---

## Docker / Kiri Compose

Works with Docker Compose (`docker compose`) or Kiri (`kiri compose`).

### 1. Prepare directories and credentials

```bash
git clone https://github.com/rwnk-12/apmyx-gui.git
cd apmyx-gui
mkdir -p build/local-data build/local-music
```

Copy `.env.example` to `.env` next to `compose.yaml` (do not commit `.env`):

```bash
cp .env.example .env
```

Edit `.env` to set `APMYX_WEB_PASSWORD` and optionally customize `APMYX_BIND_HOST`, `APMYX_PORT`, `APMYX_STOREFRONT`, `APMYX_HOST_DATA_DIR`, or `APMYX_HOST_MUSIC_DIR`.

### 2. Build and start

```bash
docker compose up -d --build
# or with Kiri:
kiri compose up -d --build
```

`compose.yaml` includes `restart: unless-stopped`, so the container starts automatically after reboots. Make sure Docker itself is enabled on boot:

```bash
systemctl enable --now docker
```

### 3. Open the Web UI and sign in to Wrapper Lite

1. Open `http://127.0.0.1:8080` and log in with `APMYX_WEB_USER` / `APMYX_WEB_PASSWORD`.
2. Go to **Settings → Wrapper**, enter your Apple ID email and password, and complete the 2FA verification code prompt.
3. Wait for the top-right status pill to show **Wrapper signed in**.

> Your Apple ID credentials are never saved; only the Wrapper Lite session is stored under `/var/lib/apmyx/wrapper-lite-qemu`.

### Customizing volumes

In `compose.yaml`, change the host paths to match your server:

```yaml
volumes:
  - /srv/apmyx/data:/var/lib/apmyx
  - /srv/music:/music
```

---

### Optional: Running Wrapper v2 alongside apmyx-web

`glomatico/wrapper-v2` cannot be pre-bundled in the `apmyx-web` image because it requires your own local Apple Music 3.6.0-beta (build 1109) `.apk`/`.apkm` at build time. However, `compose.yaml` includes an optional `wrapper-v2` profile on the same Docker network:

1. Build `wrapper-v2:local` from [glomatico/wrapper-v2](https://github.com/glomatico/wrapper-v2):
   ```bash
    git clone https://github.com/glomatico/wrapper-v2.git /opt/wrapper-v2
    cd /opt/wrapper-v2
    ./tools/build-docker.sh "/path/to/AppleMusic-build-1109.apk" --arch x86_64
   ```
2. Start `apmyx-web` with the `wrapper-v2` profile:
   ```bash
    cd /opt/Jayc-apmyx
    docker compose --profile wrapper-v2 up -d
   ```
3. In **Settings → Default output & wrapper**, select **Wrapper v2** and set **Wrapper v2 URL** to `http://wrapper-v2`.

---

## Reverse Proxy Example (Caddy)

```caddyfile
music.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

Caddy automatically provisions TLS certificates. Restrict access further with a VPN or IP allowlist as needed.

---

## Upgrading & Backups

### Safe Upgrade (Docker / Kiri Compose)

Always stop the container and back up your persistent data directory (`/var/lib/apmyx` on the host, e.g. `./build/local-data`) **before** pulling or rebuilding so SQLite (`state.sqlite3`) is quiesced and you have a clean rollback point:

```bash
cd /opt/Jayc-apmyx   # or your repo directory

# 1. Record current commit in case you need to roll back
git rev-parse --short HEAD

# 2. Stop the container cleanly so no SQLite writes or downloads are mid-flight
docker compose down

# 3. Back up state.sqlite3, settings.json, and wrapper-lite-qemu/
mkdir -p backups
tar -czf "backups/apmyx-data-$(date +%Y%m%d-%H%M%S).tar.gz" -C build/local-data .

# 4. Pull latest code (fast-forward only) and rebuild
git pull --ff-only
docker compose up -d --build

# 5. Verify health and logs
docker compose ps
docker compose logs --tail=50 apmyx-web
```

> **Note:** Your `.env`, `build/local-data` (`state.sqlite3`, `settings.json`, `wrapper-lite-qemu/`), and `build/local-music` (`/music`) are preserved across container rebuilds. SQLite schema migrations run automatically on startup.

### Rollback

If an upgrade has an issue, stop the container, restore your backup and previous commit, and start it again:

```bash
docker compose down
rm -rf build/local-data/*
tar -xzf backups/apmyx-data-<timestamp>.tar.gz -C build/local-data
git checkout <previous-commit>
docker compose up -d --build
```

### Backups

Back up `/var/lib/apmyx` (contains `state.sqlite3`, `settings.json`, and the `wrapper-lite-qemu/` runtime/session directory) while the container is stopped, or use SQLite's online backup command for `state.sqlite3`. Your downloaded tracks live separately in `/music`.

---

## Troubleshooting

- `/music` **not writable**: Verify the host directory ownership and permissions allow writes from the container (runs as `root` in Docker by default).
- **Wrapper offline or expired session**: Go to **Settings → Wrapper** in the Web UI and click **Start Wrapper Lite** or re-run Apple Sign-In.
- **Check container logs**:
  ```bash
  docker compose logs -f apmyx-web
  ```
