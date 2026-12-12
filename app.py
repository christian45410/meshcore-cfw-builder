"""
MeshCore Firmware Web Builder
Clones the latest MeshCore from GitHub, applies custom flags, builds, and serves the merged .bin
"""

import os
import re
import json
import uuid
import shutil
import subprocess
import threading
import tempfile
import time
import queue
import ipaddress
import signal
import unicodedata
from collections import deque
from pathlib import Path
from flask import Flask, render_template, request, jsonify, send_file, Response, stream_with_context

import logging
logging.getLogger('werkzeug').setLevel(logging.ERROR)  # no per-request logs

app = Flask(__name__)

GITHUB_URL = os.environ.get("MESHCORE_REPO_URL", "https://github.com/meshcore-dev/MeshCore.git")

# Locate the PlatformIO executable — works on both Windows (dev) and Linux (Docker)
if os.name == "nt":  # Windows
    PIO_EXE = str(Path.home() / ".platformio" / "penv" / "Scripts" / "pio.exe")
else:               # Linux / Docker
    import shutil as _shutil
    PIO_EXE = _shutil.which("pio") or str(Path.home() / ".platformio" / "penv" / "bin" / "pio")

BUILDS_DIR = Path(tempfile.gettempdir()) / "meshcore_builds"
BUILDS_DIR.mkdir(exist_ok=True)

# Extra example folders bundled with this app that may not be in the GitHub repo
EXTRA_EXAMPLES_DIR = Path(__file__).parent / "extra_examples"

def _rmtree(path):
    """Delete a folder tree. On Windows git marks object files read-only, which
    makes plain rmtree fail, so clear the flag and retry."""
    import stat

    def _on_error(func, p, _exc):
        try:
            os.chmod(p, os.stat(p).st_mode | stat.S_IWRITE)
            func(p)
        except Exception:
            pass

    shutil.rmtree(path, onerror=_on_error)


# ── Startup: wipe any leftover build dirs from previous runs ─────────────────
for _old in BUILDS_DIR.iterdir():
    try:
        _rmtree(_old)
    except Exception:
        pass

# ── Concurrency and abuse limits (overridable via environment) ──────────────
def _env_int(name: str, default: int, minimum: int = 0) -> int:
    """Read a whole number from the environment; bad or too-small values fall back safely."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        print(f"[config] {name}={raw!r} is not a whole number, using {default}", flush=True)
        return default
    if value < minimum:
        print(f"[config] {name}={value} is below the minimum, using {minimum}", flush=True)
        return minimum
    return value

MAX_CONCURRENT_BUILDS      = _env_int("MAX_CONCURRENT_BUILDS", 2, 1)       # pio processes at once
MAX_PENDING_BUILDS         = _env_int("MAX_PENDING_BUILDS", 10, 1)         # queued + running, all users
MAX_ACTIVE_BUILDS_PER_IP   = _env_int("MAX_ACTIVE_BUILDS_PER_IP", 1, 1)    # queued + running, per IP
MAX_BUILDS_PER_IP_PER_HOUR = _env_int("MAX_BUILDS_PER_IP_PER_HOUR", 20, 1)
JOB_TTL_SECONDS            = _env_int("JOB_TTL_SECONDS", 600, 60)          # keep finished builds this long
print(f"[config] {MAX_CONCURRENT_BUILDS} build(s) at a time, up to {MAX_PENDING_BUILDS} queued", flush=True)
build_semaphore = threading.Semaphore(MAX_CONCURRENT_BUILDS)
# PlatformIO keeps toolchains in one shared folder; two builds installing the
# same package at once can corrupt it, so installs run one at a time.
PIO_INSTALL_LOCK = threading.Lock()

app.config["MAX_CONTENT_LENGTH"] = 16 * 1024   # build requests are tiny

# Behind a reverse proxy every request appears to come from the proxy, so the
# per-IP limits would apply to all users together. Set TRUST_PROXY_HOPS to the
# number of proxies in front of the app (e.g. 1) to use X-Forwarded-For instead.
# Do NOT set it when the app is reachable directly: clients could fake the header.
TRUST_PROXY_HOPS = _env_int("TRUST_PROXY_HOPS", 0)
if TRUST_PROXY_HOPS > 0:
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=TRUST_PROXY_HOPS, x_proto=TRUST_PROXY_HOPS)

# ── Build registry ──────────────────────────────────────────────────────────
# job_id -> { status, log_queue, bin_path, error, env_id, platform, ip, finished_at, ... }
builds: dict[str, dict] = {}
builds_lock = threading.Lock()
build_starts_by_ip: dict[str, deque] = {}   # ip -> timestamps of recent build starts

# ── Supported platforms ─────────────────────────────────────────────────────
# Detected from the base section a variant extends (esp32_base, nrf52_base, ...).
# RP2040 and STM32 variants are not offered: their output files have not been
# verified with this builder.
PLATFORMS = {
    "esp32": {
        "pio_targets": ["-t", "mergebin"],
        "artifacts":   ["firmware-merged.bin", "*merged*.bin"],
        "ext":         ".bin",
        "flashable":   True,    # merged image can be flashed at 0x0 by the web flasher
    },
    "nrf52": {
        "pio_targets": ["-t", "create_uf2"],
        "artifacts":   ["firmware.uf2", "*.uf2"],
        "ext":         ".uf2",
        "flashable":   False,   # copied to the board's USB drive in bootloader mode
    },
}


def _detect_platform(ini_content: str) -> str | None:
    m = re.search(r'\b(esp32|nrf52|rp2040|stm32)\w*_base\b', ini_content)
    return m.group(1) if m else None

# ── Variant / environment discovery ─────────────────────────────────────────
# Firmware types we expose, matched against env names in each variant ini.
# _repeater_room_hybrid is matched first (before _repeater) to avoid false match.
ENV_SUFFIXES = [
    ("_companion_radio_ble",     "Companion Radio \u2013 BLE",      "companion_radio_ble"),
    ("_companion_radio_wifi",    "Companion Radio \u2013 WiFi",     "companion_radio_wifi"),
    ("_companion_radio_usb",     "Companion Radio \u2013 USB",      "companion_radio_usb"),
    ("_room_server",             "Room Server",                  "room_server"),
    ("_repeater_room_hybrid",    "Repeater + Room Server",       "repeater_room_hybrid"),
    ("_repeater",                "Repeater",                     "repeater"),
]

VARIANT_CACHE: list | None = None   # None = not yet loaded
ENV_TO_VARIANT: dict       = {}     # env_id → variant folder name
ENV_TYPE_MAP:   dict       = {}     # env_id → type_key
ENV_INJECT_INFO: dict      = {}     # env_id → {base_section, repeater_env_id} for synthetic hybrids
ENV_PLATFORM:   dict       = {}     # env_id → platform key from PLATFORMS
ENV_RADIO:      dict       = {}     # env_id → radio chip ("sx1276" or "")
VARIANT_CACHE_LOCK         = threading.Lock()
VARIANT_READY              = threading.Event()


def _variant_folder_to_label(name: str) -> str:
    """heltec_v3 → 'Heltec V3',  lilygo_tbeam_supreme_SX1262 → 'LilyGo TBeam Supreme SX1262'"""
    UPPER_WORDS = {
        "sx1262", "sx1268", "sx1276", "ble", "usb", "gps", "nrf", "nrf52",
        "rp2040", "esp32", "e22", "ct62", "c3", "c6", "s3", "l1",
        "v2", "v3", "v4", "m1", "m2", "m3", "m5", "m6",
    }
    parts = re.split(r'[-_]', name)
    result = [p.upper() if p.lower() in UPPER_WORDS else p.capitalize() for p in parts if p]
    return ' '.join(result)


def _env_matches_suffix(env_name: str, suffix: str) -> bool:
    """Return True if env_name (possibly with trailing underscore) ends with suffix."""
    return env_name.rstrip('_').lower().endswith(suffix.lower())


# ── Local MeshCore mirror ────────────────────────────────────────────────────
# One shallow clone of MeshCore is kept up to date in the background. The
# variant list is read from it and every build clones from it, so the list
# always matches the source being built, builds start faster, and GitHub's API
# (rate limits, truncated trees) is not needed.
MIRROR_DIR    = Path(os.environ.get("MESHCORE_MIRROR_DIR")
                     or Path(tempfile.gettempdir()) / "meshcore_mirror")
MIRROR_LOCK   = threading.Lock()   # held while the mirror is updated or cloned from
MIRROR_COMMIT: str | None = None   # commit the variant list was read from


def _git(*args, cwd=None, timeout=900) -> str:
    res = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                         encoding="utf-8", errors="replace", timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {(res.stderr or res.stdout).strip()[-500:]}")
    return res.stdout


def _update_mirror() -> str:
    """Bring the mirror up to date with GitHub. Returns the commit hash. Caller holds MIRROR_LOCK."""
    if (MIRROR_DIR / ".git").exists():
        _git("fetch", "--depth=1", "--no-tags", "origin", "HEAD", cwd=MIRROR_DIR)
        _git("reset", "--hard", "FETCH_HEAD", cwd=MIRROR_DIR)
        _git("clean", "-fdx", cwd=MIRROR_DIR)
        # Drop the previous commits so the shallow mirror doesn't grow forever
        _git("reflog", "expire", "--expire=now", "--all", cwd=MIRROR_DIR)
        _git("gc", "--quiet", "--prune=now", cwd=MIRROR_DIR)
    else:
        # Empty the folder rather than deleting it: it may be a mounted volume
        MIRROR_DIR.mkdir(parents=True, exist_ok=True)
        for child in MIRROR_DIR.iterdir():
            if child.is_dir() and not child.is_symlink():
                _rmtree(child)
            else:
                child.unlink()
        _git("clone", "--depth=1", "--no-tags", GITHUB_URL, str(MIRROR_DIR))
    return _git("rev-parse", "HEAD", cwd=MIRROR_DIR).strip()


def _discover_variants(repo_dir: Path) -> list:
    """Read the variants from a MeshCore checkout; return sorted list of {id, label, platform, envs}."""
    results = {}
    for ini in sorted((repo_dir / "variants").glob("*/platformio.ini")):
        folder = ini.parent.name
        try:
            content = ini.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        platform = _detect_platform(content)
        if platform not in PLATFORMS:
            continue
        all_envs = re.findall(r'\[env:([^\]]+)\]', content)
        matching = []
        found_types = set()
        for suffix, label, type_key in ENV_SUFFIXES:
            for env in all_envs:
                if _env_matches_suffix(env, suffix):
                    matching.append({"id": env, "label": label, "type": type_key})
                    found_types.add(type_key)
                    break

        # Synthesise a hybrid env for variants that have repeater + room_server
        # but no native repeater_room_hybrid env
        if ("repeater" in found_types and "room_server" in found_types
                and "repeater_room_hybrid" not in found_types):
            repeater_entry = next(e for e in matching if e["type"] == "repeater")
            hybrid_id = re.sub(r'_repeater_?$', '_repeater_room_hybrid',
                               repeater_entry["id"].rstrip('_'))
            base_sec  = _find_variant_base_section(content)
            matching.append({
                "id":              hybrid_id,
                "label":           "Repeater + Room Server",
                "type":            "repeater_room_hybrid",
                "inject":          True,
                "base_section":    base_sec,
                "repeater_env_id": repeater_entry["id"],
            })

        if matching:
            results[folder] = (platform, matching, _detect_radio(ini.parent, content))

    return [
        {"id": folder, "label": _variant_folder_to_label(folder),
         "platform": results[folder][0], "envs": results[folder][1],
         "radio": results[folder][2]}
        for folder in sorted(results, key=str.lower)
    ]


def _detect_radio(variant_dir: Path, ini_content: str) -> str:
    """Return "sx1276" for boards built around the SX1276, otherwise ""."""
    if re.search(r'RADIO_CLASS\s*=\s*CustomSX1276\b', ini_content):
        return "sx1276"
    for header in variant_dir.glob("*.h"):
        try:
            if re.search(r'\bCustomSX1276\b', header.read_text(encoding="utf-8", errors="ignore")):
                return "sx1276"
        except OSError:
            pass
    return ""


VARIANT_REFRESH_INTERVAL = _env_int("MESHCORE_REFRESH_SECONDS", 3600, 300)  # seconds between source refreshes
VARIANT_RETRY_INTERVAL   = 60    # retry sooner while no variant list is loaded


def _refresh_variants():
    """Update the mirror and the variant list together, under MIRROR_LOCK, so a
    build never clones source that doesn't match the list it was chosen from."""
    global VARIANT_CACHE, MIRROR_COMMIT
    with MIRROR_LOCK:
        try:
            commit = _update_mirror()
        except Exception as exc:
            app.logger.error(f"MeshCore mirror update failed: {exc}")
            if VARIANT_CACHE is not None or not (MIRROR_DIR / ".git").exists():
                return
            # First start while GitHub is unreachable: use the mirror we already have
            commit = _git("rev-parse", "HEAD", cwd=MIRROR_DIR).strip()

        data = _discover_variants(MIRROR_DIR)
        with VARIANT_CACHE_LOCK:
            VARIANT_CACHE = data
            MIRROR_COMMIT = commit
            ENV_TO_VARIANT.clear()
            ENV_TYPE_MAP.clear()
            ENV_INJECT_INFO.clear()
            ENV_PLATFORM.clear()
            ENV_RADIO.clear()
            for v in data:
                for e in v["envs"]:
                    ENV_TO_VARIANT[e["id"]] = v["id"]
                    ENV_TYPE_MAP[e["id"]]   = e["type"]
                    ENV_PLATFORM[e["id"]]   = v["platform"]
                    ENV_RADIO[e["id"]]      = v.get("radio", "")
                    if e.get("inject"):
                        ENV_INJECT_INFO[e["id"]] = {
                            "base_section":    e["base_section"],
                            "repeater_env_id": e["repeater_env_id"],
                        }
    VARIANT_READY.set()


def _load_variants_background():
    while True:
        try:
            _refresh_variants()
        except Exception as exc:
            app.logger.error(f"Variant discovery failed: {exc}")
        time.sleep(VARIANT_REFRESH_INTERVAL if VARIANT_CACHE is not None
                   else VARIANT_RETRY_INTERVAL)



# ── Configurable flags ───────────────────────────────────────────────────────
# section:   "$env"          → inject into [env:{env_id}]
#            "$variant_base" → inject into the first non-env section of variant ini
# env_types: "all" | list of type_key strings (values from ENV_SUFFIXES)
FLAGS = [
    # ── Node / Repeater / Room Server ─────────────────────────────────────────
    # validate: "text" (with max_bytes = firmware buffer size - 1), "lat", "lon", "digits6"
    {"key": "ADVERT_NAME",    "label": "Advertised Name",  "default": "My Node",
     "file": "variant", "section": "$env", "group": "Node Settings", "quoted": True,
     "validate": "text", "max_bytes": 31,
     "env_types": ["repeater", "room_server", "repeater_room_hybrid"]},
    {"key": "ADVERT_LAT",     "label": "Latitude",         "default": "0.0",
     "file": "variant", "section": "$env", "group": "Node Settings",
     "validate": "lat", "row": "start",
     "env_types": ["repeater", "room_server", "repeater_room_hybrid"]},
    {"key": "ADVERT_LON",     "label": "Longitude",        "default": "0.0",
     "file": "variant", "section": "$env", "group": "Node Settings",
     "validate": "lon", "row": "end",
     "env_types": ["repeater", "room_server", "repeater_room_hybrid"]},
    {"key": "ADMIN_PASSWORD", "label": "Admin Password",   "default": "password",
     "file": "variant", "section": "$env", "group": "Node Settings", "quoted": True,
     "validate": "text", "max_bytes": 15,
     "env_types": ["repeater", "room_server", "repeater_room_hybrid"]},
    # ── Room Server / Hybrid ─────────────────────────────────────────────────
    {"key": "ROOM_PASSWORD",  "label": "Room Password",    "default": "hello",
     "file": "variant", "section": "$env", "group": "Room Server Settings", "quoted": True,
     "validate": "text", "max_bytes": 15,
     "env_types": ["room_server", "repeater_room_hybrid"]},
    # ── BLE ───────────────────────────────────────────────────────────────────
    {"key": "BLE_PIN_CODE",   "label": "BLE PIN Code",     "default": "123456",
     "file": "variant", "section": "$env", "group": "BLE Settings",
     "validate": "digits6",
     "env_types": ["companion_radio_ble"]},
    # ── WiFi ──────────────────────────────────────────────────────────────────
    {"key": "WIFI_SSID",      "label": "WiFi SSID",        "default": "myssid",
     "file": "variant", "section": "$env", "group": "WiFi Settings", "quoted": True,
     "validate": "text", "max_bytes": 32,
     "env_types": ["companion_radio_wifi"]},
    {"key": "WIFI_PWD",       "label": "WiFi Password",    "default": "mypwd",
     "file": "variant", "section": "$env", "group": "WiFi Settings", "quoted": True,
     "validate": "text", "max_bytes": 63,
     "env_types": ["companion_radio_wifi"]},
    # ── Radio ─────────────────────────────────────────────────────────────────
    # These are the defaults a node starts with. Settings saved on the node
    # (changed from the app or CLI) take over after the first boot.
    {"key": "LORA_FREQ",      "label": "Frequency (MHz)",  "default": "869.618",
     "file": "variant", "section": "$env", "group": "Radio Settings",
     "validate": "number", "min": 137, "max": 1020, "decimals": 3,
     "note": "Use the same radio settings as the rest of your mesh. They are the "
             "node's starting values: settings saved on the node take over after first boot.",
     "env_types": "all"},
    {"key": "LORA_BW",        "label": "Bandwidth (kHz)",  "default": "62.5",
     "file": "variant", "section": "$env", "group": "Radio Settings",
     "validate": "choice",
     "choices": ["7.8", "10.4", "15.6", "20.8", "31.25", "41.7", "62.5", "125", "250", "500"],
     "env_types": "all"},
    {"key": "LORA_SF",        "label": "Spreading Factor", "default": "8",
     "file": "variant", "section": "$env", "group": "Radio Settings",
     "validate": "choice", "choices": ["7", "8", "9", "10", "11", "12"], "row": "start",
     "env_types": "all"},
    {"key": "LORA_CR",        "label": "Coding Rate",      "default": "5",
     "file": "variant", "section": "$env", "group": "Radio Settings",
     "validate": "choice", "choices": ["5", "6", "7", "8"],
     "choice_labels": ["4/5", "4/6", "4/7", "4/8"], "row": "end",
     "env_types": "all"},
    # Crystal drift correction, added to every frequency the radio tunes to.
    # Only offered for SX1276 boards (no TCXO); see patch_sx1276_offset().
    {"key": "LORA_FREQ_OFFSET_KHZ", "label": "Frequency Correction (kHz)", "default": "0",
     "file": "variant", "section": "$env", "group": "Radio Settings",
     "validate": "number", "min": -100, "max": 100, "decimals": 3,
     "note": "Corrects this board's crystal drift and applies on every frequency, "
             "including ones set later from the app. If its signal measures 5 kHz "
             "above where it should be, enter -5. Leave at 0 for no correction.",
     "env_types": "all", "radios": ["sx1276"]},
]
FLAGS_BY_KEY = {f["key"]: f for f in FLAGS}


# ── Flag value validation ────────────────────────────────────────────────────
# Values end up inside platformio.ini and on the compiler command line, so they
# must never be able to break out of their line or their quoting.
#   '  "  \  `   would end the shell / C string quoting
#   $  %         PlatformIO / configparser interpolation
#   ;  #         start an INI comment
#   control characters (including \n and \r) would start a new INI line
_FORBIDDEN_CHARS = set("'\"\\`$%;#")
_NUMBER_RE = re.compile(r'^-?\d{1,3}(\.\d{1,8})?$')


def validate_flag_value(flag: dict, value) -> tuple[str | None, str | None]:
    """Return (clean_value, None) if valid, or (None, error_message)."""
    label = flag["label"]
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return None, f"{label}: invalid value"
    value = str(value).strip()
    kind = flag.get("validate", "text")

    if kind == "digits6":
        # The PIN is compiled as a C integer literal: a leading 0 would make it
        # octal, so the PIN must be 100000-999999.
        if not re.fullmatch(r'[1-9]\d{5}', value):
            return None, f"{label}: must be 6 digits and not start with 0"
        return value, None

    if kind in ("lat", "lon"):
        limit = 90 if kind == "lat" else 180
        if not _NUMBER_RE.match(value) or abs(float(value)) > limit:
            return None, f"{label}: must be a number between -{limit} and {limit}"
        return value, None

    if kind == "number":
        decimals = flag.get("decimals", 3)
        lo, hi = flag["min"], flag["max"]
        pattern = r'-?\d{1,4}' + (r'(\.\d{1,%d})?' % decimals if decimals else "")
        if not re.fullmatch(pattern, value) or not lo <= float(value) <= hi:
            return None, (f"{label}: must be a number between {lo} and {hi}"
                          f" with at most {decimals} decimals")
        return value, None

    if kind == "choice":
        if value not in flag["choices"]:
            return None, f"{label}: must be one of {', '.join(flag['choices'])}"
        return value, None

    # free text
    if not value:
        return None, f"{label}: must not be empty"
    bad = sorted({c for c in value
                  if c in _FORBIDDEN_CHARS or unicodedata.category(c).startswith("C")})
    if bad:
        shown = " ".join(repr(c) for c in bad)
        return None, f"{label}: these characters are not allowed: {shown}"
    max_bytes = flag.get("max_bytes", 31)
    if len(value.encode("utf-8")) > max_bytes:
        return None, f"{label}: too long (max {max_bytes} bytes)"
    return value, None


def flag_applies(flag: dict, env_type: str, radio: str) -> bool:
    """True if this setting is offered for this firmware type and radio chip."""
    et = flag.get("env_types", "all")
    if et != "all" and env_type not in et:
        return False
    radios = flag.get("radios")
    return radios is None or radio in radios


def validate_flags(raw_flags, env_type: str, radio: str = "") -> tuple[dict, list[str]]:
    """Validate the user's flags for this env type. Returns (clean_flags, errors)."""
    if raw_flags is None:
        raw_flags = {}
    if not isinstance(raw_flags, dict):
        return {}, ["flags must be an object"]
    clean, errors = {}, []
    for key, value in raw_flags.items():
        flag = FLAGS_BY_KEY.get(key)
        if flag is None:
            errors.append(f"Unknown flag: {str(key)[:40]}")
            continue
        if not flag_applies(flag, env_type, radio):
            continue  # not used by this firmware type or radio; ignore
        val, err = validate_flag_value(flag, value)
        if err:
            errors.append(err)
        else:
            clean[key] = val
    return clean, errors


# ── Flag injection helpers ───────────────────────────────────────────────────

_SECTION_RE = re.compile(r'^\[([^\]]+)\]')
_KEY_RE     = re.compile(r'^([A-Za-z0-9_.\-]+)\s*=')


def _is_continuation(line: str) -> bool:
    """True for lines that belong to the previous key's multi-line value:
    indented lines, blank lines and full-line comments."""
    s = line.strip()
    return (not s) or s[0] in ";#" or line[:1] in (" ", "\t")


def set_flag_in_file(filepath: Path, section: str, flag_key: str, raw_value: str):
    """
    Set  -D FLAG_KEY=raw_value  in the build_flags of [section] only.
    An existing definition in that section is replaced; otherwise the flag is
    appended. If the section has no build_flags of its own, one is added that
    keeps the flags it inherits through 'extends'.
    """
    lines = filepath.read_text(encoding="utf-8").split("\n")
    new_flag = f"-D {flag_key}={raw_value}"
    token_re = re.compile(
        r'-D\s*' + re.escape(flag_key) +
        r'''(?:=(?:'[^']*'|"[^"]*"|\S*))?(?=\s|$)'''
    )

    # Locate the section
    start = next((i for i, l in enumerate(lines)
                  if (m := _SECTION_RE.match(l)) and m.group(1).strip() == section), None)
    if start is None:
        raise RuntimeError(f"Section [{section}] not found in {filepath.name}")
    end = next((i for i in range(start + 1, len(lines)) if _SECTION_RE.match(lines[i])),
               len(lines))

    # Locate build_flags (and extends) inside the section
    bf_start, extends = None, []
    for i in range(start + 1, end):
        m = _KEY_RE.match(lines[i])
        if not m:
            continue
        if m.group(1) == "build_flags":
            bf_start = i
        elif m.group(1) == "extends":
            extends = [e.strip() for e in lines[i].split("=", 1)[1].split(",") if e.strip()]

    if bf_start is None:
        inherited = [f"  ${{{e}.build_flags}}" for e in extends]
        block = ["build_flags ="] + inherited + [f"  {new_flag}"]
        lines[start + 1:start + 1] = block
        filepath.write_text("\n".join(lines), encoding="utf-8")
        return

    bf_end = bf_start + 1
    while bf_end < end and _is_continuation(lines[bf_end]):
        bf_end += 1

    replaced = False
    last_content = bf_start
    for i in range(bf_start, bf_end):
        stripped = lines[i].lstrip()
        if stripped[:1] in (";", "#"):
            continue                    # leave commented-out flags alone
        if stripped:
            last_content = i
        if token_re.search(lines[i]):
            lines[i] = token_re.sub(lambda _m: new_flag, lines[i])
            replaced = True

    if not replaced:
        # If the flag is also inherited (e.g. through ${env:x.build_flags}), the
        # compiler warns "redefined" and uses this later value. Don't add -U here:
        # PlatformIO moves -U flags after all -D flags, which would undefine it.
        lines.insert(last_content + 1, f"  {new_flag}")
    filepath.write_text("\n".join(lines), encoding="utf-8")


def _find_variant_base_section(content: str) -> str:
    """Return the first non-env [section] name found in the INI content."""
    for m in re.finditer(r'^\[([^\]]+)\]', content, re.MULTILINE):
        sec = m.group(1)
        if not sec.startswith('env:'):
            return sec
    return ""


def apply_custom_flags(repo_dir: Path, env_id: str, variant_folder: str,
                       env_type: str, custom: dict):
    """Apply user-supplied flag overrides to the cloned repo files."""
    root_ini    = repo_dir / "platformio.ini"
    variant_ini = repo_dir / "variants" / variant_folder / "platformio.ini"

    variant_base = ""
    if variant_ini.exists():
        variant_base = _find_variant_base_section(
            variant_ini.read_text(encoding="utf-8")
        )

    for flag in FLAGS:
        key = flag["key"]
        if key not in custom:
            continue
        value = str(custom[key]).strip()
        if not value:
            continue
        if key == "LORA_FREQ_OFFSET_KHZ" and float(value) == 0:
            continue    # no correction: leave the radio driver untouched

        # Filter by env type
        et = flag.get("env_types", "all")
        if et != "all" and env_type not in et:
            continue

        quoted = flag.get("quoted", False)
        raw_value = ("'" + '"' + value + '"' + "'") if quoted else value

        # Resolve dynamic section placeholders
        sec_tmpl = flag["section"]
        if sec_tmpl == "$env":
            section = f"env:{env_id}"
        elif sec_tmpl == "$variant_base":
            section = variant_base
        else:
            section = sec_tmpl

        target_file = root_ini if flag["file"] == "root" else variant_ini
        if target_file.exists():
            set_flag_in_file(target_file, section, key, raw_value)


# ── SX1276 frequency correction ──────────────────────────────────────────────
# SX1276 boards use a plain crystal, so their real frequency can be off by
# 10-20 kHz, enough to miss packets at narrow bandwidths. RadioLib sends every
# frequency change (begin(), the board's radio_set_params(), the wrapper) through
# the virtual SX1276::setFrequency(), so overriding it in CustomSX1276 corrects
# every tune, including after the frequency is changed from the app.
_SX1276_ANCHOR = re.compile(r'(CustomSX1276\s*\(\s*Module\s*\*\s*mod\s*\)\s*:\s*SX1276\s*\(\s*mod\s*\)\s*\{\s*\})')
_SX1276_OVERRIDE = """
#ifdef LORA_FREQ_OFFSET_KHZ
    // Added by the firmware builder: crystal drift correction
    int16_t setFrequency(float freq) override {
      return SX1276::setFrequency(freq + (float)(LORA_FREQ_OFFSET_KHZ) / 1000.0f);
    }
#endif
"""


def patch_sx1276_offset(repo_dir: Path):
    """Make CustomSX1276 add LORA_FREQ_OFFSET_KHZ to every frequency it tunes to."""
    header = repo_dir / "src" / "helpers" / "radiolib" / "CustomSX1276.h"
    if not header.exists():
        raise RuntimeError("Frequency correction: CustomSX1276.h not found in MeshCore")
    text = header.read_text(encoding="utf-8")
    if "setFrequency(float freq) override" in text:
        raise RuntimeError("Frequency correction: CustomSX1276 already overrides "
                           "setFrequency; the builder needs updating for this MeshCore version")
    new_text, n = _SX1276_ANCHOR.subn(lambda m: m.group(1) + _SX1276_OVERRIDE, text, count=1)
    if n != 1:
        raise RuntimeError("Frequency correction: could not find the CustomSX1276 "
                           "constructor; the builder needs updating for this MeshCore version")
    header.write_text(new_text, encoding="utf-8")


# ── Hybrid env injection ──────────────────────────────────────────────────

def _inject_hybrid_env(variant_ini: Path, env_id: str,
                       base_section: str, repeater_env_id: str, platform: str):
    """
    Append a [env:{env_id}] block (repeater + room server hybrid) to the variant
    platformio.ini. It extends the board's own repeater env, so the display,
    UI and every other board-specific setting carry over; only the example
    folder is swapped and the room password added.
    """
    rep = f"env:{repeater_env_id}"
    block = (
        f"\n[env:{env_id}]\n"
        f"extends = {rep}\n"
        f"build_flags =\n"
        f"  ${{{rep}.build_flags}}\n"
        f"  -D ROOM_PASSWORD='\"hello\"'\n"
        f"build_src_filter =\n"
        f"  ${{{rep}.build_src_filter}}\n"
        f"  -<../examples/simple_repeater>\n"
        f"  +<../examples/simple_repeater_room_server>\n"
    )
    content = variant_ini.read_text(encoding="utf-8")
    variant_ini.write_text(content.rstrip("\n") + "\n" + block, encoding="utf-8")


# ── Build worker ─────────────────────────────────────────────────────────────

def _popen(cmd, **kw):
    """Start a subprocess in its own process group so cancel can kill the whole tree
    (pio spawns scons, which spawns the compilers)."""
    if os.name == "nt":
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    return subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", **kw
    )


def _kill_proc_tree(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass


def _set_job(job_id: str, **fields):
    """Update a job record if it still exists."""
    with builds_lock:
        job = builds.get(job_id)
        if job is not None:
            job.update(fields)


def _remove_job(job_id: str):
    """Delete a job's files and its record."""
    _rmtree(BUILDS_DIR / job_id)
    with builds_lock:
        builds.pop(job_id, None)


class _Cancelled(Exception):
    pass


def run_build(job_id: str, env_id: str, variant_folder: str, env_type: str,
              platform: str, custom_flags: dict):
    job_dir = BUILDS_DIR / job_id
    plat = PLATFORMS[platform]

    q: queue.Queue = builds[job_id]["log_queue"]
    _semaphore_acquired = False

    def log(msg: str):
        q.put(msg)

    def is_cancelled() -> bool:
        # A job whose record has gone counts as cancelled, so the worker stops.
        with builds_lock:
            job = builds.get(job_id)
            return job is None or job.get("cancelled", False)

    def check_cancelled():
        if is_cancelled():
            raise _Cancelled()

    def set_proc(proc):
        """Store the current subprocess so cancel can kill it."""
        _set_job(job_id, current_proc=proc)
        # Cancel may have happened just before the proc was registered
        if is_cancelled():
            _kill_proc_tree(proc)

    try:
        # ── Wait for a free build slot ────────────────────────────────────────
        if not build_semaphore.acquire(blocking=False):
            log("[builder] Build queued — waiting for a free slot ...")
            # Poll with a timeout so a cancellation can unblock the wait
            while not build_semaphore.acquire(blocking=True, timeout=2):
                check_cancelled()
            _semaphore_acquired = True
            check_cancelled()
            _set_job(job_id, status="running")
            log("[builder] Slot acquired, starting build.")
        else:
            _semaphore_acquired = True
            _set_job(job_id, status="running")

        check_cancelled()
        job_dir.mkdir(parents=True, exist_ok=True)

        # 1. Copy the MeshCore source from the local mirror. Holding the lock
        #    keeps the mirror from being updated mid-copy.
        while not MIRROR_LOCK.acquire(timeout=2):
            check_cancelled()
        try:
            commit = MIRROR_COMMIT or "unknown"
            log(f"[builder] Copying MeshCore source (commit {commit[:10]}) ...")
            clone_proc = _popen(["git", "clone", "--depth=1", "--no-tags",
                                 MIRROR_DIR.as_uri(), str(job_dir / "repo")])
            set_proc(clone_proc)
            clone_out, _ = clone_proc.communicate()
        finally:
            MIRROR_LOCK.release()
        check_cancelled()
        if clone_proc.returncode != 0:
            raise RuntimeError(f"git clone failed:\n{clone_out}")
        _set_job(job_id, commit=commit)
        log("[builder] Source ready.")

        repo_dir = job_dir / "repo"

        # 1a. Copy any bundled extra examples into the cloned repo
        if EXTRA_EXAMPLES_DIR.exists():
            for extra in EXTRA_EXAMPLES_DIR.iterdir():
                dest = repo_dir / "examples" / extra.name
                if extra.is_dir() and not dest.exists():
                    shutil.copytree(str(extra), str(dest))
                    log(f"[builder] Injected bundled example: examples/{extra.name}")

        check_cancelled()

        # 1b. Inject hybrid env block if this is a synthetic repeater+room env
        with VARIANT_CACHE_LOCK:
            inject_info = ENV_INJECT_INFO.get(env_id)
        if inject_info:
            variant_ini = repo_dir / "variants" / variant_folder / "platformio.ini"
            if variant_ini.exists():
                log("[builder] Injecting repeater+room hybrid env block ...")
                _inject_hybrid_env(
                    variant_ini,
                    env_id,
                    inject_info["base_section"],
                    inject_info["repeater_env_id"],
                    platform,
                )
                log("[builder] Hybrid env injected.")
            else:
                raise RuntimeError(f"Variant ini not found: {variant_ini}")

        check_cancelled()

        # 2. Apply custom flags
        log("[builder] Applying custom build flags ...")
        apply_custom_flags(repo_dir, env_id, variant_folder, env_type, custom_flags)
        offset = custom_flags.get("LORA_FREQ_OFFSET_KHZ")
        if offset and float(offset) != 0:
            patch_sx1276_offset(repo_dir)
            log(f"[builder] Frequency correction: {float(offset):+g} kHz")
        log("[builder] Flags applied.")

        # 2b. Capture files for the debug viewer
        debug_files = {}

        # Variant platformio.ini (with any injected hybrid block + flag overrides)
        _v_ini = repo_dir / "variants" / variant_folder / "platformio.ini"
        if _v_ini.exists():
            debug_files[f"variants/{variant_folder}/platformio.ini"] = \
                _v_ini.read_text(encoding="utf-8")
        if offset and float(offset) != 0:
            _sx = repo_dir / "src" / "helpers" / "radiolib" / "CustomSX1276.h"
            debug_files["src/helpers/radiolib/CustomSX1276.h"] = _sx.read_text(encoding="utf-8")

        # Check whether examples/simple_repeater_room_server exists
        _hybrid_dir = repo_dir / "examples" / "simple_repeater_room_server"
        _bundled    = EXTRA_EXAMPLES_DIR / "simple_repeater_room_server"
        if _hybrid_dir.exists() and _hybrid_dir.is_dir():
            _files  = sorted(p.name for p in _hybrid_dir.iterdir())
            _source = "bundled with builder app" if _bundled.exists() else "present in GitHub repo"
            debug_files["examples/simple_repeater_room_server"] = (
                f"; Folder EXISTS ({_source})\n"
                f"; Path: {_hybrid_dir}\n"
                f";\n"
                f"; Files:\n" +
                "".join(f";   {f}\n" for f in _files)
            )
        else:
            debug_files["examples/simple_repeater_room_server"] = (
                f"; *** Folder NOT FOUND ***\n"
                f"; Checked: {_hybrid_dir}\n"
                f"; Bundled copy: {'FOUND at ' + str(_bundled) if _bundled.exists() else 'NOT FOUND'}\n"
                f"; This firmware type will fail to build.\n"
            )

        _set_job(job_id, debug_files=debug_files)
        check_cancelled()

        def run_streamed(cmd) -> int:
            proc = _popen(cmd, cwd=str(repo_dir))
            set_proc(proc)
            for line in proc.stdout:
                if is_cancelled():
                    _kill_proc_tree(proc)
                    break
                log(line.rstrip())
            proc.wait()
            check_cancelled()
            return proc.returncode

        # 3. Install the platform, toolchain and libraries (one build at a time)
        log("[builder] Checking toolchain and libraries ...")
        while not PIO_INSTALL_LOCK.acquire(timeout=2):
            check_cancelled()
        try:
            rc = run_streamed([PIO_EXE, "pkg", "install", "-e", env_id])
        finally:
            PIO_INSTALL_LOCK.release()
        if rc != 0:
            raise RuntimeError(f"PlatformIO package install failed (exit {rc})")

        # 4. Run PlatformIO build
        log(f"[builder] Starting build for env: {env_id} ...")
        rc = run_streamed([PIO_EXE, "run", "-e", env_id, *plat["pio_targets"], "-j", "2"])
        if rc != 0:
            raise RuntimeError(f"PlatformIO build failed (exit {rc})")

        # 5. Find the firmware file
        build_dir = repo_dir / ".pio" / "build" / env_id
        bin_path = None
        for pattern in plat["artifacts"]:
            matches = sorted(build_dir.glob(pattern))
            if matches:
                bin_path = matches[0]
                break
        if bin_path is None:
            raise RuntimeError(f"Build succeeded but no {plat['ext']} firmware file was found.")

        _set_job(job_id, status="done", bin_path=str(bin_path),
                 finished_at=time.time(), current_proc=None)
        log(f"[builder] Build complete: {bin_path.name}")

    except _Cancelled:
        log("[builder] Build cancelled.")
    except Exception as exc:
        if not is_cancelled():
            _set_job(job_id, status="error", error=str(exc),
                     finished_at=time.time(), current_proc=None)
            log(f"[builder] Error: {exc}")
            # Nothing to download: delete the clone now (it contains the user's
            # passwords). The job record stays for a while so the page can show the error.
            _rmtree(job_dir)
    finally:
        if _semaphore_acquired:
            build_semaphore.release()
        if is_cancelled():
            _remove_job(job_id)
        q.put(None)  # sentinel


def _reap_once():
    """Delete finished jobs nobody collected, and build folders with no job."""
    now = time.time()
    with builds_lock:
        expired = [jid for jid, j in builds.items()
                   if j.get("finished_at") and now - j["finished_at"] > JOB_TTL_SECONDS]
        known = set(builds)
    for jid in expired:
        _remove_job(jid)
    try:
        for d in BUILDS_DIR.iterdir():
            if d.name not in known and now - d.stat().st_mtime > JOB_TTL_SECONDS:
                _rmtree(d)
    except OSError:
        pass
    with builds_lock:
        for ip in [ip for ip, ts in build_starts_by_ip.items()
                   if not ts or now - ts[-1] > 3600]:
            build_starts_by_ip.pop(ip, None)


def _reap_old_jobs():
    while True:
        time.sleep(60)
        try:
            _reap_once()
        except Exception as exc:
            app.logger.error(f"Cleanup failed: {exc}")




# ── Routes ───────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html", flags=FLAGS)


@app.route("/privacy")
def privacy():
    return render_template("privacy.html")


@app.route("/credits")
def credits():
    return render_template("credits.html")


@app.route("/api/variants")
def api_variants():
    """Return the list of hardware variants and their available envs."""
    with VARIANT_CACHE_LOCK:
        data = VARIANT_CACHE
        commit = MIRROR_COMMIT
    if data is None:
        return jsonify({"status": "loading", "variants": []})
    return jsonify({"status": "ready", "variants": data, "commit": commit})


@app.route("/api/flags")
def api_flags():
    return jsonify(FLAGS)


def _per_ip_limits_apply(ip: str) -> bool:
    """Per-IP limits only make sense when the address identifies one visitor.
    Without TRUST_PROXY_HOPS, a private or loopback address is usually a reverse
    proxy or Docker's port forwarding, which every visitor shares; limiting it
    would let one visitor block everyone. MAX_PENDING_BUILDS still applies."""
    if TRUST_PROXY_HOPS > 0:
        return True
    try:
        return ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


def _rate_limited(ip: str) -> bool:
    """True if this IP has started MAX_BUILDS_PER_IP_PER_HOUR builds in the last hour.
    Records the attempt otherwise. Caller must hold builds_lock."""
    now = time.time()
    starts = build_starts_by_ip.setdefault(ip, deque())
    while starts and now - starts[0] > 3600:
        starts.popleft()
    if len(starts) >= MAX_BUILDS_PER_IP_PER_HOUR:
        return True
    starts.append(now)
    return False


@app.route("/api/build", methods=["POST"])
def api_build():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    env_id = data.get("env")
    if not isinstance(env_id, str):
        return jsonify({"error": "Invalid env"}), 400

    with VARIANT_CACHE_LOCK:
        cache_loaded   = VARIANT_CACHE is not None
        variant_folder = ENV_TO_VARIANT.get(env_id)
        env_type       = ENV_TYPE_MAP.get(env_id, "")
        platform       = ENV_PLATFORM.get(env_id, "")
        radio          = ENV_RADIO.get(env_id, "")

    if not variant_folder:
        if not cache_loaded:
            return jsonify({"error": "Variants still loading – please wait and try again"}), 503
        return jsonify({"error": "Invalid env"}), 400

    custom_flags, errors = validate_flags(data.get("flags"), env_type, radio)
    if errors:
        return jsonify({"error": "; ".join(errors), "errors": errors}), 400

    ip = request.remote_addr or "unknown"
    job_id = str(uuid.uuid4())

    with builds_lock:
        active = [j for j in builds.values() if j["status"] in ("queued", "running")]
        if len(active) >= MAX_PENDING_BUILDS:
            return jsonify({"error": "The build server is busy – please try again in a few minutes"}), 503
        if _per_ip_limits_apply(ip):
            if sum(1 for j in active if j.get("ip") == ip) >= MAX_ACTIVE_BUILDS_PER_IP:
                return jsonify({"error": "You already have a build in progress – wait for it to finish"}), 429
            if _rate_limited(ip):
                return jsonify({"error": "Too many builds from your address – please try again later"}), 429

        builds[job_id] = {
            "status": "queued",
            "log_queue": queue.Queue(),
            "bin_path": None,
            "error": None,
            "env_id": env_id,
            "variant_folder": variant_folder,
            "platform": platform,
            "cancelled": False,
            "current_proc": None,
            "ip": ip,
            "finished_at": None,
        }

    t = threading.Thread(target=run_build,
                         args=(job_id, env_id, variant_folder, env_type, platform, custom_flags),
                         daemon=True)
    t.start()

    return jsonify({"job_id": job_id})


@app.route("/api/debug/<job_id>")
def api_debug(job_id: str):
    """Return captured ini file contents for the debug viewer."""
    with builds_lock:
        if job_id not in builds:
            return jsonify({"error": "Unknown job"}), 404
        files = builds[job_id].get("debug_files")
    if files is None:
        return jsonify({"ready": False, "files": {}})
    return jsonify({"ready": True, "files": files})


@app.route("/api/log/<job_id>")
def api_log(job_id: str):
    """Server-Sent Events stream of build log lines."""
    with builds_lock:
        if job_id not in builds:
            return jsonify({"error": "Unknown job"}), 404
        q: queue.Queue = builds[job_id]["log_queue"]

    def generate():
        while True:
            try:
                line = q.get(timeout=30)
            except queue.Empty:
                # Check if the job is still alive (queued or running) — if so,
                # send a keepalive comment and keep waiting indefinitely.
                with builds_lock:
                    status = builds.get(job_id, {}).get("status", "gone")
                if status in ("queued", "running"):
                    yield ": keepalive\n\n"
                    continue
                # Job is gone, done, error, or cancelled — stop streaming.
                yield "data: [timeout]\n\n"
                break
            if line is None:
                yield "data: __DONE__\n\n"
                break
            yield f"data: {json.dumps(line)}\n\n"

    return Response(stream_with_context(generate()),
                    mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route("/api/cancel/<job_id>", methods=["POST"])
def api_cancel(job_id: str):
    """Cancel a queued or running build. Called via sendBeacon when the page unloads.
    The build thread notices the flag, stops, and deletes the job's files itself."""
    with builds_lock:
        job = builds.get(job_id)
        if job is None or job["status"] not in ("queued", "running"):
            return jsonify({"ok": True})  # already gone or finished
        job["cancelled"] = True
        job["status"] = "cancelled"
        proc = job.get("current_proc")

    # Kill the subprocess tree outside the lock to avoid blocking
    _kill_proc_tree(proc)
    return jsonify({"ok": True})


@app.route("/api/status/<job_id>")
def api_status(job_id: str):
    with builds_lock:
        if job_id not in builds:
            return jsonify({"error": "Unknown job"}), 404
        job = builds[job_id]
        env_id = job.get("env_id", "")

        # Calculate queue position (1-indexed) among jobs with status "queued"
        queue_position = None
        if job["status"] == "queued":
            pos = 0
            for jid, j in builds.items():
                if j["status"] == "queued":
                    pos += 1
                if jid == job_id:
                    break
            queue_position = pos

        return jsonify({
            "status":         job["status"],
            "error":          job["error"],
            "filename":       _env_filename(env_id, job.get("platform", "")),
            "flashable":      PLATFORMS.get(job.get("platform"), {}).get("flashable", False),
            "queue_position": queue_position,
        })


def _env_filename(env_id: str, platform: str = "esp32") -> str:
    """Generate a download filename from env_id."""
    ext = PLATFORMS.get(platform, {}).get("ext", ".bin")
    return f"meshcore_{env_id}{ext}"


def _env_display_label(env_id: str) -> str:
    """Return 'Variant Label – Firmware Type' for an env_id."""
    with VARIANT_CACHE_LOCK:
        folder = ENV_TO_VARIANT.get(env_id, "")
        for v in (VARIANT_CACHE or []):
            if v["id"] == folder:
                for e in v["envs"]:
                    if e["id"] == env_id:
                        return f"{v['label']} – {e['label']}"
    return env_id

@app.route("/api/download/<job_id>")
def api_download(job_id: str):
    with builds_lock:
        if job_id not in builds:
            return jsonify({"error": "Unknown job"}), 404
        job = dict(builds[job_id])  # copy so we can delete safely

    if job["status"] != "done" or not job["bin_path"]:
        return jsonify({"error": "Build not ready"}), 400

    bin_path = Path(job["bin_path"])
    env_id = job.get("env_id", "")
    download_name = _env_filename(env_id, job.get("platform", ""))

    # Read binary into memory so we can clean up the temp dir immediately
    bin_data = bin_path.read_bytes()

    # ── Privacy: wipe all build artefacts and job record right away ──────────
    job_dir = BUILDS_DIR / job_id
    _rmtree(job_dir)
    with builds_lock:
        builds.pop(job_id, None)

    return send_file(
        __import__('io').BytesIO(bin_data),
        as_attachment=True,
        download_name=download_name,
        mimetype="application/octet-stream"
    )


@app.route("/api/manifest/<job_id>")
def api_manifest(job_id: str):
    """
    Returns an esp-web-tools manifest JSON for the given build job.
    The merged .bin is flashed at offset 0x0 (it already includes bootloader + partitions).
    """
    with builds_lock:
        if job_id not in builds:
            return jsonify({"error": "Unknown job"}), 404
        job = builds[job_id]

    if job["status"] != "done" or not job["bin_path"]:
        return jsonify({"error": "Build not ready"}), 400

    env_id  = job.get("env_id", "")
    label   = _env_display_label(env_id)

    manifest = {
        "name": f"MeshCore – {label}",
        "version": "custom-build",
        "builds": [
            {
                "chipFamily": "ESP32-S3",
                "parts": [
                    {
                        "path": f"/api/firmware/{job_id}",
                        "offset": 0
                    }
                ]
            }
        ]
    }
    resp = jsonify(manifest)
    # esp-web-tools fetches the manifest cross-origin from the button element
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


@app.route("/api/firmware/<job_id>")
def api_firmware(job_id: str):
    """Serves the raw merged .bin for esp-web-tools, then wipes all build artefacts."""
    with builds_lock:
        if job_id not in builds:
            return jsonify({"error": "Unknown job"}), 404
        job = dict(builds[job_id])

    if job["status"] != "done" or not job["bin_path"]:
        return jsonify({"error": "Build not ready"}), 400

    bin_path = Path(job["bin_path"])
    bin_data = bin_path.read_bytes()

    # Privacy: wipe artefacts and job record immediately
    job_dir = BUILDS_DIR / job_id
    _rmtree(job_dir)
    with builds_lock:
        builds.pop(job_id, None)

    resp = send_file(
        __import__('io').BytesIO(bin_data),
        mimetype="application/octet-stream"
    )
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


# Background threads start last, once every function they use is defined.
threading.Thread(target=_load_variants_background, daemon=True).start()
threading.Thread(target=_reap_old_jobs, daemon=True).start()


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", 5000))
    print(f"Using pio: {PIO_EXE}")
    print(f"Build temp dir: {BUILDS_DIR}")
    print(f"Listening on http://{host}:{port}")
    app.run(host=host, port=port, debug=False)
