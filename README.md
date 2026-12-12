# MeshCore CFW Builder

![MeshCore firmware builder, board selection step](Screenshot.png)

A web-based firmware builder for [MeshCore](https://github.com/meshcore-dev/MeshCore). Select your board, firmware type, and custom flags — get a compiled `.bin` back.

Demo: [https://meshcorecfw.lunars.cloud/](https://meshcorecfw.lunars.cloud)

DockerHub: [https://hub.docker.com/r/christian45410/meshcore-cfw-builder](https://hub.docker.com/r/christian45410/meshcore-cfw-builder)

## What it does

- Keeps a local copy of the latest MeshCore source from GitHub (refreshed hourly)
- Lets you pick a board variant and firmware type (Repeater, Room Server, Companion Radio, etc.)
- Builds in your settings: node name, location, passwords, Bluetooth PIN, WiFi details and radio settings
- Compiles via PlatformIO and streams logs live
- Serves the merged `.bin` for download

## Stack

- Python / Flask
- PlatformIO
- Docker

## Run with Docker

```bash
docker compose up -d
```

Then open [http://localhost:5000](http://localhost:5000).

PlatformIO packages and the MeshCore source are cached in named Docker volumes (`pio-cache`, `meshcore-mirror`) so later builds are fast. The container serves the app with Gunicorn and runs builds as an unprivileged `builder` user.

## Run locally (dev)

```bash
pip install -r requirements.txt
python app.py
```

> Requires git and PlatformIO. On Windows, `start.bat` uses the PlatformIO install in `%USERPROFILE%\.platformio`; on Linux `pio` must be on your PATH. This runs Flask's development server, which is fine for local use; the Docker image uses Gunicorn.

## Notes

- ESP32 boards get a merged `.bin` (download or flash from the browser); nRF52 boards get a `.uf2` to copy onto the board's USB drive. RP2040 and STM32 boards are not offered.
- Build artifacts are stored in a temp directory. They are deleted when the firmware is fetched, when a build fails or is cancelled, after `JOB_TTL_SECONDS` if nobody collects them, and on restart.

### Radio settings

The settings step has a **Radio** section for every board:

- **Frequency, bandwidth, spreading factor and coding rate.** These are the values the node starts with. Once the node has saved settings (changed from the app or CLI), those take over, so set these before first boot or after a full erase. They must match the rest of your mesh.
- **Frequency correction (kHz)**, for SX1276 boards only (Heltec V2, LilyGO T3S3 SX1276, T-Beam SX1276, T-LoRa V2.1). These boards use a plain crystal that can drift 10-20 kHz, enough to miss packets at narrow bandwidths. The builder patches the SX1276 driver to add the offset to every frequency it tunes to, so the correction stays even after the frequency is changed from the app. If the board's signal measures 5 kHz above where it should be, enter `-5`. Leave it at `0` for no correction. Other radio chips don't get this field yet.

### Settings (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `MAX_CONCURRENT_BUILDS` | 2 | Builds compiling at the same time. Each needs about 1-1.5 GB RAM and a CPU core |
| `MAX_PENDING_BUILDS` | 10 | Queued + running builds across all users |
| `MAX_ACTIVE_BUILDS_PER_IP` | 1 | Queued + running builds per IP address |
| `MAX_BUILDS_PER_IP_PER_HOUR` | 20 | Build starts per IP address per hour |
| `JOB_TTL_SECONDS` | 600 | How long an uncollected finished build is kept |
| `MESHCORE_REPO_URL` | MeshCore on GitHub | Git URL of the MeshCore source to build |
| `MESHCORE_MIRROR_DIR` | temp folder | Where the local MeshCore copy is kept |
| `MESHCORE_REFRESH_SECONDS` | 3600 | How often the MeshCore source is refreshed (minimum 300) |
| `TRUST_PROXY_HOPS` | 0 | Set to the number of reverse proxies in front of the app (usually `1`) so per-IP limits use the real client address. Leave at 0 if the app is reachable directly. |

> **Behind a reverse proxy** (nginx, Caddy, Cloudflare Tunnel…) set `TRUST_PROXY_HOPS=1`. Otherwise every visitor arrives from the proxy's private address, and the per-IP limits are switched off (they only apply to public addresses), leaving just `MAX_PENDING_BUILDS`. The same happens with Docker Desktop, which forwards all connections from one internal address.
