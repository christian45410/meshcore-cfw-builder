# MeshCore Custom Firmware Builder

A self-hosted web app that builds custom [MeshCore](https://github.com/meshcore-dev/MeshCore) firmware. Pick your board and firmware type, enter your node name, passwords and radio settings, then download a ready-to-flash file or flash ESP32 boards straight from the browser.

---

## Features

- **Lots of boards:** every ESP32 and nRF52 board MeshCore supports (Heltec, RAK, LilyGO, Seeed and more), with search
- **6 firmware types:** Companion Radio (Bluetooth / WiFi / USB), Repeater, Room Server, and a combined Repeater + Room Server
- **Your settings built in:** node name, location, admin and room passwords, Bluetooth PIN, WiFi details
- **Radio settings:** frequency, bandwidth, spreading factor and coding rate, plus frequency correction for SX1276 boards
- **Flash from the browser:** ESP32 boards flash over USB in Chrome or Edge. nRF52 boards get a `.uf2` file you copy onto the board.
- **Always current:** builds from the latest MeshCore source, refreshed every hour
- **Build queue:** limits how many builds run at once and how many each visitor can start
- **Nothing kept:** build files are deleted once the firmware is downloaded, if the build fails, or after 10 minutes. No accounts, cookies or analytics.
- **Light and dark theme,** and it works on phones

---

## Radio settings

- **Frequency, bandwidth, spreading factor, coding rate:** the values the node starts with. Once the node has saved settings (changed from the app or CLI), those take over, so set these before first boot or after a full erase.
- **Frequency correction (kHz), SX1276 boards only** (Heltec V2, LilyGO T3S3 SX1276, T-Beam SX1276, T-LoRa V2.1): these boards use a plain crystal that can drift 10–20 kHz. The offset is added to every frequency the radio tunes to, including ones changed later from the app. If the board's signal measures 5 kHz high, enter `-5`.

---

## Quick start

```bash
docker run -d \
  --name meshcore-builder \
  -p 5000:5000 \
  --shm-size=256m \
  -v pio-cache:/home/builder/.platformio \
  -v meshcore-mirror:/home/builder/meshcore_mirror \
  --restart unless-stopped \
  christian45410/meshcore-cfw-builder
```

Open **http://localhost:5000**.

> **First build is slow.** PlatformIO downloads the compilers and libraries for your board (a few GB in total across boards) into the cache volume. Later builds take one to two minutes.

---

## Docker Compose

```yaml
services:
  meshcore-builder:
    image: christian45410/meshcore-cfw-builder
    container_name: meshcore-builder
    ports:
      - "5000:5000"
    volumes:
      - pio-cache:/home/builder/.platformio
      - meshcore-mirror:/home/builder/meshcore_mirror
    environment:
      - MAX_CONCURRENT_BUILDS=2
    shm_size: 256m
    restart: unless-stopped

volumes:
  pio-cache:
  meshcore-mirror:
```

---

## Volumes

| Container path | What it holds |
|---|---|
| `/home/builder/.platformio` | Compilers and libraries. Keep it on an SSD. |
| `/home/builder/meshcore_mirror` | Local copy of the MeshCore source |

Both are safe to delete; they're rebuilt automatically. Host folders can be owned by any user: the container fixes ownership on start and then runs as an unprivileged user (uid 1000). Don't map `/tmp`.

---

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `MAX_CONCURRENT_BUILDS` | `2` | Builds compiling at once. Each needs about 1–1.5 GB RAM and a CPU core. |
| `MAX_PENDING_BUILDS` | `10` | Running + waiting builds, all visitors together |
| `MAX_ACTIVE_BUILDS_PER_IP` | `1` | Builds one visitor can have going at once |
| `MAX_BUILDS_PER_IP_PER_HOUR` | `20` | Hourly limit per visitor |
| `JOB_TTL_SECONDS` | `600` | How long an uncollected build is kept |
| `MESHCORE_REFRESH_SECONDS` | `3600` | How often the MeshCore source is refreshed |
| `MESHCORE_REPO_URL` | official repo | Build from a fork instead |
| `TRUST_PROXY_HOPS` | not set | Set to `1` behind a reverse proxy (nginx, Caddy, Cloudflare Tunnel) so per-visitor limits see real IPs |
| `PORT` | `5000` | Port inside the container |

Per-visitor limits only apply to public IP addresses, so local and LAN use is never blocked.

---

## Unraid

Add two **Path** entries:

- `/home/builder/.platformio` → `/mnt/user/appdata/meshcore-cfw-builder/platformio`
- `/home/builder/meshcore_mirror` → `/mnt/user/appdata/meshcore-cfw-builder/mirror`

Add `--shm-size=256m` under **Extra Parameters** (Advanced View), and keep appdata on the cache pool.

---

## Requirements

- Docker (Linux containers, amd64)
- Around 2 GB RAM per concurrent build
- For USB flashing: Chrome or Edge on a computer, and the board connected by USB

---

## Links

- Builder source: [github.com/christian45410/meshcore-cfw-builder](https://github.com/christian45410/meshcore-cfw-builder)
- MeshCore: [github.com/meshcore-dev/MeshCore](https://github.com/meshcore-dev/MeshCore)
