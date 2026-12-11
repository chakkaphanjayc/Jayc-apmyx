# apmyx in a Proxmox Debian LXC

This deployment runs the browser service and Wrapper Lite in an unprivileged
Debian container. The web service binds to loopback; put it behind a TLS-enabled
reverse proxy with an allowlist or VPN. Do not expose the wrapper API or port
8080 directly to the Internet.

## Host-side music bind mount

Create a Proxmox mount point from the host music directory into the container at
`/music` (for example, `mp0: /srv/music,mp=/music`). Keep the container
unprivileged. Map the host directory's owning UID/GID to the service UID/GID
inside the container using your configured LXC UID/GID map, and grant that
mapped identity read/write access. The exact host IDs depend on your
`/etc/subuid`, `/etc/subgid`, and container map; do not copy a numeric mapping
from another host without checking it.

The service checks `/music` before accepting a download or watch and reports a
clear missing/unwritable mount error. Database, settings, and wrapper session
data live under `/var/lib/apmyx`, never under `/music`.

## Install

Install Debian build/runtime packages (the project builds its native bridge):

```sh
apt update
apt install -y git python3 python3-venv python3-dev build-essential pkg-config \
  golang rustc cargo ffmpeg libssl-dev libffi-dev libegl1 libgl1 \
  libxkbcommon0 libfontconfig1 libdbus-1-3 qemu-system-x86
```

Create a dedicated account, persistent data directory, and checkout:

```sh
useradd --system --create-home --home-dir /var/lib/apmyx --shell /usr/sbin/nologin apmyx
install -d -o apmyx -g apmyx -m 0700 /var/lib/apmyx
git clone https://github.com/rwnk-12/apmyx-gui.git /opt/apmyx
python3 -m venv /opt/apmyx/venv
/opt/apmyx/venv/bin/pip install -r /opt/apmyx/requirements.txt
cd /opt/apmyx
/opt/apmyx/venv/bin/python scripts/build_backends.py
```

The backend build compiles the existing bridge and installs its provider
runtime. Wrapper Lite's QEMU guest package is installed separately on first
setup. Use `--accel tcg` in an unprivileged container without `/dev/kvm`; this
is slower but does not require host KVM passthrough. If you choose KVM instead,
enable `/dev/kvm` access in the LXC and grant the service account the matching
device permissions. Do not make the container privileged just to enable KVM.

## Wrapper Lite sign-in and services

Run setup and sign-in interactively as the service account, using TCG when KVM
is unavailable:

```sh
sudo -u apmyx env HOME=/var/lib/apmyx \
  APMYX_WRAPPER_RUNTIME=/var/lib/apmyx/wrapper-lite-qemu \
  /opt/apmyx/setup-wrapper-lite-qemu.sh --accel tcg
```

Complete Apple sign-in and verification in that terminal. Credentials are not
stored; only the wrapper's session data persists. The wrapper listens on
`127.0.0.1:12340`. A separately hosted Wrapper Lite can be selected in the web
settings instead.

Create `/etc/apmyx/web.env` with mode `0640` and owner `root:apmyx`:

```sh
install -d -m 0750 -o root -g apmyx /etc/apmyx
cat >/etc/apmyx/web.env <<'EOF'
APMYX_WEB_USER=admin
APMYX_WEB_PASSWORD=replace-with-a-long-random-secret
APMYX_DATA_DIR=/var/lib/apmyx
APMYX_MUSIC_DIR=/music
APMYX_STOREFRONT=us
EOF
chown root:apmyx /etc/apmyx/web.env
chmod 0640 /etc/apmyx/web.env
```

Choose a unique password and do not commit this file. The browser UI uses HTTP
Basic authentication. Keep the service on loopback and terminate TLS at the
reverse proxy; restrict proxy access to your trusted network.

Install and start the systemd units:

```sh
install -m 0644 /opt/apmyx/deploy/proxmox/apmyx-wrapper-lite.service /etc/systemd/system/
install -m 0644 /opt/apmyx/deploy/proxmox/apmyx-web.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now apmyx-wrapper-lite.service apmyx-web.service
```

Open the proxy URL and sign in with the configured service credentials. Use
`systemctl status apmyx-web apmyx-wrapper-lite` and
`journalctl -u apmyx-web -u apmyx-wrapper-lite` for service diagnostics. To
re-authenticate Wrapper Lite, stop the unit, run its launcher with
`--action login --accel tcg` as `apmyx` in an interactive terminal, then start
the unit again.

## Watches, private libraries, and verification limits

Public catalog playlists can be watched without an Apple account. The initial
successful scan records a baseline and does not backfill; choose **Backfill**
explicitly to queue existing items. Polling defaults to 15 minutes. Pausing or
removing a playlist never deletes local files. Downloads use the existing
bridge and wrapper routes, so an active subscription and a supported signed-in
wrapper are still required.

Authenticated library playlist scans currently use Wrapper v2's library API.
Favorite Songs is deliberately shown as unavailable until its signed-in
resource can be identified and membership changes verified. A localized
playlist title is not treated as proof; no signed-in account was available for
end-to-end validation as part of this implementation. With your signed-in
account, open `/api/library-playlists`, then
`/api/library-playlists/<playlist-id>` for the candidate. Both endpoints read
all pages. Favorite a known song and confirm it newly appears in that
same resource. Only then set `APMYX_VERIFIED_FAVORITE_PLAYLIST_ID` in `web.env`,
restart `apmyx-web`, and add the Favorite Songs watch. Reverify before switching
Apple accounts; leave the setting unset if Apple does not expose the resource.

The fixture suite can verify queue restart recovery, first-scan/bulk-backfill
semantics, duplicate suppression, retries, cancellation, and publication
verification. Live LXC acceptance still requires your account, wrapper
session, Proxmox mount, and subscription; confirm those on the target container
before enabling unattended downloads.
