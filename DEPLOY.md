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

Create a `.env` file next to `compose.yaml` (do not commit it):

```env
APMYX_WEB_USER=admin
APMYX_WEB_PASSWORD=replace-with-a-long-random-secret
APMYX_STOREFRONT=us

# Optional: allow access from your LAN (default is 127.0.0.1)
# APMYX_BIND_HOST=0.0.0.0
# APMYX_PORT=8080

# Optional: point downloads or app data to a host mountpoint
# APMYX_HOST_DATA_DIR=/srv/apmyx/data
# APMYX_HOST_MUSIC_DIR=/mnt/music
```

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

## Reverse Proxy Example (Caddy)

```caddyfile
music.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

Caddy automatically provisions TLS certificates. Restrict access further with a VPN or IP allowlist as needed.

---

## Upgrading & Backups

### Upgrade (Docker / Kiri Compose)

```bash
git pull
docker compose up -d --build
```

### Backups

Back up `/var/lib/apmyx` (contains `state.sqlite3`, `settings.json`, and the `wrapper-lite-qemu/` runtime/session directory). Your downloaded tracks live separately in `/music`.

---

## Troubleshooting

- **`/music` not writable**: Verify the host directory ownership and permissions allow writes from the container (runs as `root` in Docker by default).
- **Wrapper offline or expired session**: Go to **Settings → Wrapper** in the Web UI and click **Start Wrapper Lite** or re-run Apple Sign-In.
- **Check container logs**:
  ```bash
  docker compose logs -f apmyx-web
  ```
