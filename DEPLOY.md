# Deploying apmyx Web

This guide covers self-hosting the **apmyx Web** service using Docker / Kiri Compose or a Proxmox Debian LXC container.

## Architecture

apmyx Web runs a FastAPI/Uvicorn server (`web/app.py`) backed by SQLite and the native apmyx download bridge, alongside **Wrapper Lite** (QEMU) for Apple Music decryption.

- **Web UI & API**: listens on `8080` (bound to `127.0.0.1` by default) behind HTTP Basic Auth.
- **Wrapper Lite**: listens on `127.0.0.1:12340` inside the container/host.
- **Persistent state** (`/var/lib/apmyx`): SQLite database (`apmyx-web.db`), `config.yaml`, and Wrapper Lite session data.
- **Music output** (`/music`): downloaded audio files, artwork, and lyrics.

> Never expose port `8080` or the wrapper port (`12340`) directly to the public Internet. Place apmyx Web behind a TLS reverse proxy (Caddy, Nginx, Traefik) or a private VPN (Tailscale, WireGuard).

---

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `APMYX_WEB_USER` | `admin` | HTTP Basic Auth username |
| `APMYX_WEB_PASSWORD` | *(required)* | HTTP Basic Auth password (use a strong random secret) |
| `APMYX_DATA_DIR` | `/var/lib/apmyx` | Persistent data directory (DB, settings, wrapper session) |
| `APMYX_MUSIC_DIR` | `/music` | Root directory for downloaded music |
| `APMYX_STOREFRONT` | `us` | Default Apple Music storefront country code |
| `APMYX_AUTOSTART_WRAPPER` | `1` | Automatically start bundled Wrapper Lite on container boot (`1` or `0`) |
| `APMYX_WRAPPER_RUNTIME` | `/var/lib/apmyx/wrapper-lite-qemu` | Directory for Wrapper Lite QEMU runtime and session |
| `APMYX_VERIFIED_FAVORITE_PLAYLIST_ID` | *(unset)* | Optional verified Favorite Songs playlist ID for watchlist polling |

---

## Option 1: Docker / Kiri Compose (Recommended)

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
```

### 2. Build and start

```bash
docker compose up -d --build
# or with Kiri:
kiri compose up -d --build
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

## Option 2: Proxmox Debian LXC

For a native systemd deployment in an unprivileged Proxmox Debian LXC container with a host `/music` bind mount, see the full step-by-step guide in [`deploy/proxmox/README.md`](deploy/proxmox/README.md).

Included systemd units:
- [`deploy/proxmox/apmyx-wrapper-lite.service`](deploy/proxmox/apmyx-wrapper-lite.service)
- [`deploy/proxmox/apmyx-web.service`](deploy/proxmox/apmyx-web.service)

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

Back up `/var/lib/apmyx` (contains `apmyx-web.db`, `config.yaml`, and the Wrapper Lite session). Your downloaded tracks live separately in `/music`.

---

## Troubleshooting

- **`/music` not writable**: Verify the host directory ownership/permissions match the container user (`root` in Docker, `apmyx` in Proxmox LXC).
- **Wrapper offline or expired session**: Go to **Settings → Wrapper** in the Web UI and click **Start Wrapper Lite** or re-run Apple Sign-In.
- **Check container logs**:
  ```bash
  docker compose logs -f apmyx-web
  ```
- **Check systemd logs (Proxmox LXC)**:
  ```bash
  journalctl -u apmyx-web -u apmyx-wrapper-lite -f
  ```
