import argparse
import asyncio
import hashlib
import json
import math
import struct
from urllib.parse import urlsplit
import os
import secrets
import signal
import sys
import shutil
from pathlib import Path
from typing import Optional, Set, List
import platform
import re
import time
import zipfile
from datetime import datetime

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from fastapi.websockets import WebSocket, WebSocketDisconnect
import msgpack
from websockets.asyncio.client import connect as connect_websocket
from websockets.exceptions import WebSocketException
import uvicorn

# PROS_PROJECT_DIR can be updated via API
PROS_PROJECT_DIR = None
# Lock will be created when needed (can't create Lock outside async context)
PROS_PROJECT_DIR_LOCK = None
BRIDGE_TOKEN = ""
ALLOWED_ORIGINS: Set[str] = set()

def _get_lock():
    """Get or create the lock for PROS_PROJECT_DIR updates."""
    global PROS_PROJECT_DIR_LOCK
    if PROS_PROJECT_DIR_LOCK is None:
        try: 
            PROS_PROJECT_DIR_LOCK = asyncio.Lock()
        except RuntimeError:
            # No event loop running, create new lock
            PROS_PROJECT_DIR_LOCK = asyncio.Lock()
    return PROS_PROJECT_DIR_LOCK

def _candidate_vscode_install_bases() -> List[Path]:
    """
    Returns candidate base directories that should contain:
      .../User/globalStorage/sigbots.pros/install
    across VS Code stable/insiders and VSCodium.
    """
    sys = platform.system()

    if sys == "Darwin":
        app_support = Path.home() / "Library" / "Application Support"
        roots = [
            app_support / "Code",
            app_support / "Code - Insiders",
            app_support / "VSCodium",
        ]
        return [r / "User" / "globalStorage" / "sigbots.pros" / "install" for r in roots]

    if sys == "Windows":
        # APPDATA points at: C:\Users\<you>\AppData\Roaming
        appdata = os.environ.get("APPDATA", "")
        if not appdata:
            return []
        roots = [
            Path(appdata) / "Code",
            Path(appdata) / "Code - Insiders",
            Path(appdata) / "VSCodium",
        ]
        return [r / "User" / "globalStorage" / "sigbots.pros" / "install" for r in roots]

    # Linux
    # Common locations: ~/.config/Code, ~/.config/Code - Insiders, ~/.config/VSCodium
    config = Path.home() / ".config"
    roots = [
        config / "Code",
        config / "Code - Insiders",
        config / "VSCodium",
    ]
    return [r / "User" / "globalStorage" / "sigbots.pros" / "install" for r in roots]

def _prepend_path(p: Path):
    if not p.is_dir():
        return
    cur = os.environ.get("PATH", "")
    sep = ";" if platform.system() == "Windows" else ":"
    parts = cur.split(sep) if cur else []
    s = str(p)
    if s not in parts:
        os.environ["PATH"] = s + (sep + cur if cur else "")

def configure_pros_env_from_vscode() -> Optional[str]:
    """
    If PROS is installed by the sigbots.pros VS Code extension, configure PATH/PROS_TOOLCHAIN
    similarly to "PROS: Integrated Terminal", and return absolute path to pros executable.
    """
    sys = platform.system()

    for base in _candidate_vscode_install_bases():
        if not base.is_dir():
            continue

        if sys == "Darwin":
            pros_dir = base / "pros-cli-macos"
            toolchain_dir = base / "pros-toolchain-macos"
            vexcom_dir = base / "vex-vexcom-macos"
            pros_exe = pros_dir / "pros"
        elif sys == "Windows":
            pros_dir = base / "pros-cli-windows"
            toolchain_dir = base / "pros-toolchain-windows"
            vexcom_dir = base / "vex-vexcom-windows"
            pros_exe = pros_dir / "pros.exe"
        else:
            pros_dir = base / "pros-cli-linux"
            toolchain_dir = base / "pros-toolchain-linux"
            vexcom_dir = base / "vex-vexcom-linux"
            pros_exe = pros_dir / "pros"

        if not pros_exe.exists():
            continue

        # PROS_TOOLCHAIN matches what the extension typically sets
        if toolchain_dir.is_dir():
            os.environ["PROS_TOOLCHAIN"] = str(toolchain_dir)

        # PATH entries (order matters: prepend)
        if sys == "Windows":
            # On Windows the toolchain binaries commonly live under ...\usr\bin
            _prepend_path(vexcom_dir)
            _prepend_path(toolchain_dir / "usr" / "bin")
            _prepend_path(pros_dir)
        else:
            _prepend_path(vexcom_dir)
            _prepend_path(toolchain_dir / "bin")
            _prepend_path(pros_dir)

        return str(pros_exe)

    return None

def _bundle_search_roots_from_env() -> List[Path]:
    raw = os.environ.get("MOTIONVIEW_BUNDLE_ROOTS", "")
    if not raw:
        return []

    roots: List[Path] = []
    for part in raw.split(os.pathsep):
        part = part.strip()
        if not part:
            continue
        try:
            roots.append(Path(part).expanduser().resolve())
        except Exception:
            continue
    return roots

def _expand_bundle_search_roots(base_roots: List[Path]) -> List[Path]:
    expanded: List[Path] = []
    for root in base_roots:
        expanded.extend([
            root,
            root / "bin",
            root / "src-tauri" / "bin",
            root / "_up_",
            root / "_up_" / "bin",
            root / "_up_" / "src-tauri" / "bin",
            root / "__up__",
            root / "__up__" / "bin",
            root / "__up__" / "src-tauri" / "bin",
            root / "Resources",
            root / "Resources" / "bin",
            root / "Resources" / "src-tauri" / "bin",
            root / "Resources" / "_up_",
            root / "Resources" / "_up_" / "src-tauri" / "bin",
        ])
    return expanded

def _is_dev_target_build_root(root: Path) -> bool:
    return (
        not getattr(sys, "frozen", False)
        and "target" in root.parts
        and any(part in {"debug", "release"} for part in root.parts)
    )

def _ensure_executable(path: Path) -> Optional[str]:
    if not path.exists() or not path.is_file():
        return None
    if platform.system() != "Windows":
        try:
            path.chmod(path.stat().st_mode | 0o755)
        except Exception:
            pass
    try:
        return str(path.resolve())
    except Exception:
        return str(path)

def _bridge_log(message: str) -> None:
    print(f"[MotionView Bridge] {message}", file=sys.stderr, flush=True)

class TimestampResume(BaseModel):
    timestampMs: int = Field(ge=0, le=9_007_199_254_740_991)
    elapsedMs: float = Field(ge=0, allow_inf_nan=False)


class StartRequest(BaseModel):
    resume: Optional[TimestampResume] = None


def _pros_launch_env(resume: Optional[TimestampResume] = None) -> dict:
    env = os.environ.copy()
    env["MOTIONVIEW_HEADLESS"] = "1"
    env["PYTHONWARNINGS"] = "ignore"
    # This configures the local decoder only; robot communication stays one-way.
    env.pop("MOTIONVIEW_TIMESTAMP_ANCHOR", None)
    if resume is not None:
        env["MOTIONVIEW_TIMESTAMP_ANCHOR"] = json.dumps({
            "timestamp": resume.timestampMs,
            "monotonic": time.monotonic() - resume.elapsedMs / 1_000,
        })
    return env

def resolve_bundled_pros_exe() -> Optional[str]:
    exe_ext = ".exe" if platform.system() == "Windows" else ""

    roots: List[Path] = []
    roots.extend(_expand_bundle_search_roots(_bundle_search_roots_from_env()))
    if getattr(sys, "frozen", False):
        try:
            exe_dir = Path(sys.executable).resolve().parent
            roots.extend([
                exe_dir,
                exe_dir / "bin",
                exe_dir / "_up_",
                exe_dir / "_up_" / "bin",
                exe_dir / "_up_" / "src-tauri" / "bin",
                exe_dir / "_up_" / "src-tauri" / "bin" / "motionview-pros" / "motionview-pros",
                exe_dir / "__up__",
                exe_dir / "__up__" / "bin",
                exe_dir / "__up__" / "src-tauri" / "bin",
                exe_dir.parent,
                exe_dir.parent / "bin",
                exe_dir.parent / "Resources",
                exe_dir.parent / "Resources" / "bin",
                exe_dir.parent / "Resources" / "_up_",
                exe_dir.parent / "Resources" / "_up_" / "src-tauri" / "bin",
                exe_dir.parent / "Resources" / "src-tauri" / "bin",
                exe_dir.parent / "_up_",
                exe_dir.parent / "_up_" / "bin",
                exe_dir.parent / "_up_" / "src-tauri" / "bin",
                exe_dir.parent / "_up_" / "src-tauri" / "bin" / "motionview-pros" / "motionview-pros",
                exe_dir.parent / "__up__",
                exe_dir.parent / "__up__" / "bin",
                exe_dir.parent / "__up__" / "src-tauri" / "bin",
            ])
        except Exception:
            pass
    else:
        repo_root = Path(__file__).resolve().parent.parent
        roots.extend([
            repo_root / "src-tauri" / "bin",
            repo_root / "dist",
        ])

    seen: Set[str] = set()
    for root in roots:
        try:
            resolved_root = root.expanduser().resolve()
        except Exception:
            continue
        if not resolved_root.is_dir():
            continue

        candidate_groups: List[List[Path]] = [
            [resolved_root / "motionview-pros" / f"motionview-pros{exe_ext}"],
        ]
        if not _is_dev_target_build_root(resolved_root):
            candidate_groups.extend([
                [resolved_root / f"motionview-pros{exe_ext}"],
                sorted(resolved_root.glob(f"motionview-pros-*{exe_ext}")),
            ])

        for candidates in candidate_groups:
            for candidate in candidates:
                normalized = candidate.expanduser()
                key = str(normalized)
                if key in seen:
                    continue
                seen.add(key)
                resolved = _ensure_executable(normalized)
                if resolved:
                    return resolved

        if getattr(sys, "frozen", False):
            archive_path = resolved_root / "motionview-pros.zip"
            try:
                resolved_archive = archive_path.expanduser().resolve()
            except Exception:
                resolved_archive = None
            if resolved_archive and resolved_archive.exists() and resolved_archive.is_file():
                extracted = extract_bundled_pros_archive(resolved_archive)
                if extracted:
                    return extracted

    return None

def motionview_support_dir() -> Path:
    sys_name = platform.system()
    if sys_name == "Darwin":
        return Path.home() / "Library" / "Application Support" / "com.motionview.motionview"
    if sys_name == "Windows":
        base = os.environ.get("APPDATA")
        if base:
            return Path(base) / "com.motionview.motionview"
        return Path.home() / "AppData" / "Roaming" / "com.motionview.motionview"
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg) / "com.motionview.motionview"
    return Path.home() / ".local" / "share" / "com.motionview.motionview"

def extract_bundled_pros_archive(archive_path: Path) -> Optional[str]:
    exe_ext = ".exe" if platform.system() == "Windows" else ""
    runtime_root = motionview_support_dir() / "Runtime"
    archive_hash = hashlib.sha256()
    with archive_path.open("rb") as archive_file:
        for chunk in iter(lambda: archive_file.read(1024 * 1024), b""):
            archive_hash.update(chunk)
    archive_id = archive_hash.hexdigest()

    # The runtime is a cache of the bundled archive. Keep each archive in its
    # own content-addressed directory so a newly installed bundle can never be
    # mistaken for a prior extraction because of installer timestamps.
    runtime_dir = runtime_root / "motionview-pros"
    extract_root = runtime_dir / archive_id
    expected_exe = extract_root / "motionview-pros" / f"motionview-pros{exe_ext}"

    try:
        if not expected_exe.exists():
            runtime_dir.mkdir(parents=True, exist_ok=True)
            temporary_root = runtime_dir / f".{archive_id}.tmp"
            shutil.rmtree(temporary_root, ignore_errors=True)
            temporary_root.mkdir(parents=True)
            with zipfile.ZipFile(archive_path) as zf:
                zf.extractall(temporary_root)
            temporary_exe = temporary_root / "motionview-pros" / f"motionview-pros{exe_ext}"
            if not temporary_exe.exists():
                raise RuntimeError("bundled PROS archive is missing its executable")
            if extract_root.exists():
                _bridge_log(f"replacing stale runtime dir: {extract_root}")
                shutil.rmtree(extract_root, ignore_errors=True)
            temporary_root.rename(extract_root)
        return _ensure_executable(expected_exe)
    except Exception:
        shutil.rmtree(runtime_dir / f".{archive_id}.tmp", ignore_errors=True)
        return None

def resolve_extracted_pros_exe() -> Optional[str]:
    exe_ext = ".exe" if platform.system() == "Windows" else ""
    candidates = [
        motionview_support_dir() / "Runtime" / "motionview-pros" / "motionview-pros" / f"motionview-pros{exe_ext}",
        motionview_support_dir() / "Runtime" / "motionview-pros" / f"motionview-pros{exe_ext}",
    ]

    for candidate in candidates:
        resolved = _ensure_executable(candidate.expanduser())
        if resolved:
            return resolved
    return None

def resolve_pros_exe() -> Optional[str]:
    # The packaged archive is authoritative. Only use an old Runtime extraction
    # as a fallback when no bundled archive can be located.
    return resolve_bundled_pros_exe() or resolve_extracted_pros_exe()

def resolve_pros_command() -> Optional[List[str]]:
    if not getattr(sys, "frozen", False):
        repo_root = Path(__file__).resolve().parent.parent
        entry = repo_root / "src" / "pros-cli" / "motionview_terminal_entry.py"
        if entry.is_file():
            venv_python = repo_root / ".venv" / ("Scripts/python.exe" if platform.system() == "Windows" else "bin/python")
            # Resolving a venv's interpreter symlink selects the base Python
            # and loses dependencies installed only in that environment.
            python = str(venv_python) if venv_python.is_file() else sys.executable
            return [python, str(entry)]
    executable = resolve_pros_exe()
    return [executable] if executable else None

def current_bridge_exe() -> str:
    if getattr(sys, "frozen", False):
        try:
            return str(Path(sys.executable).resolve())
        except Exception:
            return str(sys.executable)
    try:
        return str(Path(__file__).resolve())
    except Exception:
        return str(__file__)

# Development runs the checked-in fork directly so parser edits do not require
# rebuilding PyInstaller. Packaged applications use the bundled executable.
PROS_COMMAND = resolve_pros_command()
_bridge_log(f"bridge executable: {current_bridge_exe()}")
_bridge_log(f"resolved motionview-pros command: {PROS_COMMAND}")
if not PROS_COMMAND:
    _bridge_log("Bundled MotionView PROS CLI not found. Live streaming may not work.")
# Resource paths (PyInstaller-friendly)
# ----------------------------
def resource_base_dir() -> Path:
    """
    When bundled with PyInstaller onefile, assets land in sys._MEIPASS.
    Otherwise use the script directory.
    """
    if hasattr(sys, "_MEIPASS"):
        return Path(getattr(sys, "_MEIPASS")).resolve()
    return Path(__file__).resolve().parent

# Matches common ANSI escape sequences:
# - CSI: ESC [ ... command
# - OSC: ESC ] ... BEL or ST (ESC \)
# - 2-char escapes: ESC <char>
_ANSI_RE = re.compile(
    r"""
    \x1B  # ESC
    (?:
        \[[0-?]*[ -/]*[@-~]            # CSI ... Cmd
      | \][^\x07]*(?:\x07|\x1B\\)      # OSC ... BEL or ST
      | [@-Z\\-_]                      # 2-char sequences
    )
    """,
    re.VERBOSE,
)

def strip_ansi(s: str) -> str:
    return _ANSI_RE.sub("", s)

BASE_DIR = resource_base_dir()

app = FastAPI()

def _has_valid_token(token: str) -> bool:
    return bool(BRIDGE_TOKEN) and secrets.compare_digest(token, BRIDGE_TOKEN)

def _cors_headers(origin: Optional[str]) -> dict:
    if origin not in ALLOWED_ORIGINS:
        return {}
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, X-MotionView-Token",
        "Access-Control-Max-Age": "600",
        "Vary": "Origin",
    }


@app.middleware("http")
async def require_bridge_token(request: Request, call_next):
    origin = request.headers.get("origin")
    cors_headers = _cors_headers(origin)
    if request.method == "OPTIONS":
        if not cors_headers:
            return Response(status_code=403)
        return Response(status_code=204, headers=cors_headers)

    token = request.headers.get("x-motionview-token", "")
    if not _has_valid_token(token):
        return JSONResponse(status_code=401, content={"ok": False, "status": "unauthorized"}, headers=cors_headers)

    response = await call_next(request)
    for name, value in cors_headers.items():
        response.headers[name] = value
    return response

LOG_PATH = os.environ.get("MOTIONVIEW_LOG_PATH")

def _append_log(line: str) -> None:
    if not LOG_PATH:
        return
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line.rstrip("\n") + "\n")
    except Exception:
        pass

def log_line(level: str, msg: str, tag: Optional[str] = None) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    t = f"[{tag}] " if tag else ""
    _append_log(f"{ts} [{level}] {t}{msg}")


# ----------------------------
# WebSocket clients + broadcast
# ----------------------------
clients: Set[WebSocket] = set()
_clients_lock = asyncio.Lock()

@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket):
    origin = websocket.headers.get("origin")
    token = websocket.query_params.get("token", "")
    if origin not in ALLOWED_ORIGINS or not _has_valid_token(token):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    async with _clients_lock:
        clients.add(websocket)
    try:
        # Keep alive: some clients send pings; if not, this just waits.
        while True:
            await websocket.receive_text()
    except Exception:
        pass
    finally:
        async with _clients_lock:
            clients.discard(websocket)

NT4_SUBPROTOCOLS = ("v4.1.networktables.first.wpi.edu", "networktables.first.wpi.edu")


def nt4_request(config):
    if not isinstance(config, dict):
        raise ValueError("Expected an NT4 connection request.")
    host = config.get("host")
    topics = config.get("topics")
    if not isinstance(host, str) or len(host) > 255 or not re.fullmatch(r"[A-Za-z0-9._:\[\]-]+", host):
        raise ValueError("Enter an NT4 host name or IP address, optionally followed by a port.")
    address = urlsplit("ws://" + host)
    if not address.hostname or address.port == 0:
        raise ValueError("Invalid NT4 server address.")
    if (not isinstance(topics, list) or not 1 <= len(topics) <= 16
            or any(not isinstance(topic, str) or not topic.startswith("/") or len(topic) > 256
                   for topic in topics)):
        raise ValueError("Enter 1–16 exact NT4 topic names starting with /.")
    authority = address.netloc if address.port is not None else address.netloc + ":5810"
    return "ws://" + authority + "/nt/guantrace", set(topics)


def nt4_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def nt4_values(frame, announced):
    unpacker = msgpack.Unpacker(raw=False, max_buffer_size=2**20)
    unpacker.feed(frame)
    for message in unpacker:
        if not isinstance(message, list) or len(message) != 4:
            continue
        topic_id, timestamp, _, value = message
        if type(topic_id) is not int or type(timestamp) is not int or not 0 < timestamp < 2**53:
            continue
        if topic_id not in announced:
            continue
        name, kind = announced[topic_id]
        if kind == "struct:Pose2d" and isinstance(value, bytes) and len(value) == 24:
            value = struct.unpack("<ddd", value)
        if (nt4_number(value) or isinstance(value, str) and len(value) <= 256
                or isinstance(value, (list, tuple)) and len(value) == 3 and all(map(nt4_number, value))):
            yield {"name": name, "us": timestamp, "value": value}


async def relay_nt4(websocket, url, topics):
    # NT4.0 servers may mishandle client WebSocket pings. Both versions have
    # timestamp messages, and NT4.1 supports regular WebSocket ping/pong.
    async with connect_websocket(url, subprotocols=NT4_SUBPROTOCOLS, proxy=None, compression=None,
                                 open_timeout=5, close_timeout=1, ping_interval=None, max_size=2**20) as robot:
        if robot.subprotocol not in NT4_SUBPROTOCOLS:
            raise ValueError("The server did not negotiate NT4.")
        announced = {-1: ("", "int")}
        await robot.send(msgpack.packb([-1, 0, 2, time.monotonic_ns() // 1000]))

        async def capture_start():
            while True:
                frame = await robot.recv()
                if isinstance(frame, bytes):
                    for value in nt4_values(frame, announced):
                        if not value["name"]:
                            return value["us"]

        started_at = await asyncio.wait_for(capture_start(), 2)
        await robot.send(json.dumps([{"method": "subscribe", "params": {
            "topics": sorted(topics), "subuid": 1, "options": {"all": True, "periodic": 0.02},
        }}]))
        await websocket.send_json({"kind": "connected"})
        last_ping = last_reply = time.monotonic()
        while True:
            if time.monotonic() - last_reply > 9:
                raise ValueError("The NT4 server stopped responding.")
            if time.monotonic() - last_ping >= 3:
                if robot.subprotocol == NT4_SUBPROTOCOLS[0]:
                    pong = await robot.ping()
                    await asyncio.wait_for(pong, 3)
                await robot.send(msgpack.packb([-1, 0, 2, time.monotonic_ns() // 1000]))
                last_ping = time.monotonic()
            try:
                frame = await asyncio.wait_for(robot.recv(), max(0.01, 3 - (time.monotonic() - last_ping)))
            except asyncio.TimeoutError:
                continue
            if isinstance(frame, str):
                messages = json.loads(frame)
                if not isinstance(messages, list):
                    continue
                for message in messages:
                    if not isinstance(message, dict) or not isinstance(message.get("params"), dict):
                        continue
                    params = message["params"]
                    topic_id = params.get("id")
                    if type(topic_id) is not int or topic_id < 0:
                        continue
                    if message.get("method") == "unannounce":
                        announced.pop(topic_id, None)
                    elif message.get("method") == "announce" and isinstance(params.get("name"), str) and params["name"] in topics:
                        announced[topic_id] = (params["name"], params.get("type"))
                        await websocket.send_json({"kind": "topic", "name": params["name"], "type": params.get("type")})
                continue
            values = list(nt4_values(frame, announced))
            if any(value["name"] == "" for value in values):
                last_reply = time.monotonic()
            # NT retains initial values. Preserve a latched test state, but avoid
            # mixing old cached measurements into the start of a new capture.
            values = [value for value in values if value["name"] and
                      (value["us"] >= started_at or isinstance(value["value"], str))]
            for start in range(0, len(values), 256):
                await websocket.send_json({"kind": "samples", "values": values[start:start + 256]})


@app.websocket("/ws/sysid-nt4")
async def nt4_endpoint(websocket: WebSocket):
    if websocket.headers.get("origin") not in ALLOWED_ORIGINS or not _has_valid_token(websocket.query_params.get("token", "")):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    tasks = []
    try:
        request = await asyncio.wait_for(websocket.receive_text(), 5)
        if len(request) > 8192:
            raise ValueError("NT4 connection request is too large.")
        url, topics = nt4_request(json.loads(request))
        relay = asyncio.create_task(relay_nt4(websocket, url, topics))
        disconnected = asyncio.create_task(websocket.receive())
        tasks = [relay, disconnected]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if disconnected not in done:
            await relay
    except (WebSocketDisconnect, RuntimeError):
        return
    except (ValueError, OSError, WebSocketException, asyncio.TimeoutError) as error:
        try:
            message = str(error)[:200] or "The NT4 server did not respond."
            await websocket.send_json({"kind": "error", "message": message})
        except (WebSocketDisconnect, RuntimeError):
            return
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await websocket.close()
        except (WebSocketDisconnect, RuntimeError):
            pass


async def broadcast(line: str):
    line = strip_ansi(line)
    # Take useless lines and remove them
    if "resolve_v5_port - No v5 ports were found" in line:
        line = "No v5 devices were found."
    elif "You must be in a PROS project directory" in line:
        line = "The PROS Path selected is not inside of a PROS Project."
    elif "The PROS Path selected is not inside of a PROS Project" in line:
        line = "The PROS Path selected is not inside of a PROS Project."
        
    elif "Usage: pros terminal [OPTIONS] [PORT]" in line:
        return
    elif "Try 'pros terminal --help' for help" in line:
        return
    elif ("Press Ctrl" in line
        or "Sentry is attempting to send" in line
        or "Waiting up to" in line):
        return
    elif "Connection to" in line and "broken" in line and "Device not configured" in line:
        return
    elif "Stopping terminal" in line:
        return
    elif "warnings.warn(" in line:
        return
    elif ("NotOpenSSLWarning" in line
        or "RequestsDependencyWarning" in line
        or "currently the 'ssl' module is compiled with 'LibreSSL" in line
        or "Unable to find acceptable character detection dependency" in line
        or "Traceback (most recent call last):" in line
        or "During handling of the above exception" in line
        or "Exception in thread serial-rx-term:" in line
        or "Failed to restore V5 pit channel during disconnect cleanup" in line
        or "serial.serialutil.SerialException: read failed:" in line
        or "PortConnectionException: read failed:" in line
        or line.strip().startswith("[Errno 6] Device not configured")
        or line.strip().startswith("OSError: [Errno 6] Device not configured")
        or line.strip().startswith("TypeError: argument must be an int, or have a fileno() method.")
    ):
        return

    async with _clients_lock:
        current = list(clients)

    dead = []
    for ws in current:
        try:
            await ws.send_text(line)
        except Exception:
            dead.append(ws)

    if dead:
        async with _clients_lock:
            for ws in dead:
                clients.discard(ws)


# ----------------------------
# PROS terminal process manager
# ----------------------------
class ProsTerminalRunner:
    def __init__(self):
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.reader_task: Optional[asyncio.Task] = None
        self._broadcast_task: Optional[asyncio.Task] = None
        self._broadcast_queue: Optional[asyncio.Queue[str]] = None
        self._pty_paused = False
        self._op_lock = asyncio.Lock()

        # Unix PTY support
        self._pty_master_fd: Optional[int] = None
        self._pty_buf: bytes = b""
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._timestamp_resume: Optional[TimestampResume] = None

    def _ensure_broadcast_worker(self):
        if self._broadcast_task is not None and not self._broadcast_task.done():
            return
        self._broadcast_queue = asyncio.Queue(maxsize=1_024)
        self._broadcast_task = asyncio.create_task(self._broadcast_lines())

    async def _broadcast_lines(self):
        assert self._broadcast_queue is not None
        while True:
            lines = [await self._broadcast_queue.get()]
            # Drain ready records without adding a batching delay. Keep control
            # messages separate and ordered; only telemetry records share a WS frame.
            while len(lines) < 128 and not self._broadcast_queue.empty():
                lines.append(self._broadcast_queue.get_nowait())
            try:
                telemetry = []
                for line in lines:
                    if line.startswith(("GT1,", "GTD1,", "GTE1,", "GTE2,")):
                        telemetry.append(line)
                        continue
                    if telemetry:
                        await broadcast("\n".join(telemetry))
                        telemetry.clear()
                    await broadcast(line)
                if telemetry:
                    await broadcast("\n".join(telemetry))
            finally:
                for _ in lines:
                    self._broadcast_queue.task_done()
                if self._pty_paused and not self._broadcast_queue.full():
                    self._drain_pty_buffer()

    async def _stop_broadcast_worker(self):
        if self._broadcast_task is None:
            return
        self._broadcast_task.cancel()
        try:
            await self._broadcast_task
        except BaseException:
            pass
        self._broadcast_task = None
        self._broadcast_queue = None

    def _prune_exited_process_state(self):
        if self.proc is not None and self.proc.returncode is not None:
            self.proc = None
            self.reader_task = None
            self._close_pty_reader()

    def _close_pty_reader(self):
        if self._loop is not None and self._pty_master_fd is not None:
            try:
                self._loop.remove_reader(self._pty_master_fd)
            except Exception:
                pass
        if self._pty_master_fd is not None:
            try:
                os.close(self._pty_master_fd)
            except Exception:
                pass
            self._pty_master_fd = None
        self._pty_buf = b""
        self._pty_paused = False

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    @property
    def pid(self) -> Optional[int]:
        return None if self.proc is None else self.proc.pid

    async def start(self, resume: Optional[TimestampResume] = None) -> dict:
        async with self._op_lock:
            self._prune_exited_process_state()
            if self.running:
                return {"ok": True, "status": "already running", "pid": self.pid}

            self._timestamp_resume = resume

            self._loop = asyncio.get_running_loop()
            self._ensure_broadcast_worker()

            # If a previous session exited without cleanup, clear stale PTY/reader state.
            if self._pty_master_fd is not None:
                self._close_pty_reader()

            try:
                await asyncio.wait_for(self._start_pipes(), timeout=3.0)
                return {"ok": True, "status": "started", "pid": self.pid, "mode": "pipes"}
            except Exception as e:
                if os.name != "nt":
                    try:
                        await asyncio.wait_for(self._start_unix_pty(), timeout=3.0)
                        return {"ok": True, "status": "started", "pid": self.pid, "mode": "pty"}
                    except Exception as pty_error:
                        return {"ok": False, "status": f"start failed: pipes={e}; pty={pty_error}"}
                return {"ok": False, "status": f"start failed: {e}"}

    async def stop(self) -> dict:
        async with self._op_lock:
            self._prune_exited_process_state()
            if not self.running:
                # Still clean up stale PTY/reader state if present.
                if self.proc is None and self.reader_task is None and self._pty_master_fd is None and self._broadcast_task is None:
                    return {"ok": True, "status": "not running"}
                try:
                    await asyncio.wait_for(self._terminate(graceful=True), timeout=3.0)
                    return {"ok": True, "status": "cleaned"}
                except Exception as e:
                    return {"ok": False, "status": f"stop failed: {e}"}

            try:
                await asyncio.wait_for(self._terminate(graceful=True), timeout=3.0)
                return {"ok": True, "status": "stopped"}
            except Exception as e:
                return {"ok": False, "status": f"stop failed: {e}"}

    async def kill(self) -> dict:
        async with self._op_lock:
            self._prune_exited_process_state()
            if not self.running:
                return {"ok": True, "status": "not running"}

            try:
                await asyncio.wait_for(self._terminate(graceful=False), timeout=3.0)
                return {"ok": True, "status": "killed"}
            except Exception as e:
                return {"ok": False, "status": f"kill failed: {e}"}

    async def _terminate(self, graceful: bool):
        # Stop reader first (so it doesn't race against FD close)
        if self.reader_task:
            self.reader_task.cancel()
            try:
                await self.reader_task
            except BaseException:
                pass
            self.reader_task = None

        # Finish broadcasting complete records already read at the stop boundary.
        # Detach the PTY before awaiting queue space so it cannot refill the buffer.
        pending_pty = self._pty_buf
        self._close_pty_reader()
        queue = self._broadcast_queue
        if graceful and queue is not None:
            for raw in pending_pty.split(b"\n")[:-1]:
                line = raw.decode("utf-8", errors="replace").rstrip("\r").strip()
                if line:
                    await queue.put(line)
            await queue.join()
        await self._stop_broadcast_worker()

        proc = self.proc
        self.proc = None
        if proc is None:
            return

        # Try graceful termination
        try:
            if graceful:
                if os.name != "nt":
                    # Terminate the whole process group if we started it that way.
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except Exception:
                        proc.terminate()
                else:
                    try:
                        import subprocess
                        subprocess.run(
                            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                            check=False,
                        )
                    except Exception:
                        proc.terminate()
            else:
                if os.name != "nt":
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except Exception:
                        proc.kill()
                else:
                    try:
                        import subprocess
                        subprocess.run(
                            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                            check=False,
                        )
                    except Exception:
                        proc.kill()
        except Exception:
            pass

        # Wait a bit, then kill if needed
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0 if graceful else 0.5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except BaseException:
                pass

    async def _start_unix_pty(self):
        import pty  # Unix only

        if self._loop is None:
            self._loop = asyncio.get_running_loop()

        master_fd, slave_fd = pty.openpty()
        self._pty_master_fd = master_fd
        self._pty_buf = b""

        # On Unix, start a new process group so we can terminate the group cleanly
        def _preexec():
            os.setsid()

        # Get current PROS_PROJECT_DIR (may have been updated)
        lock = _get_lock()
        async with lock:
            pros_dir = str(PROS_PROJECT_DIR)
        env = _pros_launch_env(self._timestamp_resume)
        # Spawn `pros terminal` with stdio attached to PTY slave
        if not PROS_COMMAND:
            raise RuntimeError("MotionView PROS terminal is unavailable")
        _bridge_log(f"launching motionview-pros (pty): {PROS_COMMAND}")
        self.proc = await asyncio.create_subprocess_exec(
            *PROS_COMMAND, "terminal", "--no-banner",
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            preexec_fn=_preexec,
            cwd=pros_dir,
            env=env,
        )

        # Parent closes slave; we only read from master
        try:
            os.close(slave_fd)
        except Exception:
            pass

        # Add readable callback for PTY master
        self._loop.add_reader(master_fd, self._on_pty_data_ready)

    def _on_pty_data_ready(self):
        if self._pty_master_fd is None or self._loop is None:
            return
        try:
            data = os.read(self._pty_master_fd, 4096)
        except OSError:
            self._close_pty_reader()
            return
        if not data:
            # EOF: remove reader to avoid busy loop, and close master.
            self._close_pty_reader()
            return

        self._pty_buf += data
        if len(self._pty_buf) > 256 * 1024:
            self._pty_buf = self._pty_buf[-256 * 1024:]
        self._drain_pty_buffer()

    def _drain_pty_buffer(self):
        queue = self._broadcast_queue
        if queue is None or self._pty_master_fd is None or self._loop is None:
            return
        while b"\n" in self._pty_buf:
            if queue.full():
                if not self._pty_paused:
                    self._loop.remove_reader(self._pty_master_fd)
                    self._pty_paused = True
                return
            raw, self._pty_buf = self._pty_buf.split(b"\n", 1)
            line = raw.decode("utf-8", errors="replace").rstrip("\r").strip()
            if line:
                queue.put_nowait(line)
        if self._pty_paused:
            self._loop.add_reader(self._pty_master_fd, self._on_pty_data_ready)
            self._pty_paused = False

    async def _start_pipes(self):
        creationflags = 0
        if os.name == "nt":
            # Keep it in its own process group to make termination more reliable
            try:
                import subprocess
                creationflags = (
                    subprocess.CREATE_NEW_PROCESS_GROUP
                    | subprocess.CREATE_NO_WINDOW
                )
            except Exception:
                creationflags = 0

        # Get current PROS_PROJECT_DIR (may have been updated)
        lock = _get_lock()
        async with lock:
            pros_dir = str(PROS_PROJECT_DIR)
        env = _pros_launch_env(self._timestamp_resume)
        if not PROS_COMMAND:
            raise RuntimeError("MotionView PROS terminal is unavailable")
        _bridge_log(f"launching motionview-pros (pipes): {PROS_COMMAND}")
        self.proc = await asyncio.create_subprocess_exec(
            *PROS_COMMAND, "terminal", "--no-banner",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            stdin=asyncio.subprocess.DEVNULL,
            cwd=pros_dir,
            creationflags=creationflags,
            env=env,
        )
        print(f"runner._start_pipes: proc started pid={self.proc.pid}", file=sys.stderr)

        self.reader_task = asyncio.create_task(self._read_pipe_output())

    async def _read_pipe_output(self):
        assert self.proc is not None
        if self.proc.stdout is None:
            return

        proc = self.proc
        queue = self._broadcast_queue
        assert queue is not None
        stdout = proc.stdout
        discarding_line = False
        while True:
            try:
                # Unlike readline(), readuntil() leaves an over-limit line in
                # the buffer. This lets us discard the entire physical line,
                # even when its remaining bytes arrive in subsequent reads.
                line = await stdout.readuntil(b"\n")
            except asyncio.LimitOverrunError as error:
                if not discarding_line:
                    await queue.put(
                        f"Decoder Error: {type(error).__name__}: {error}"
                    )
                discarding_line = True
                await stdout.readexactly(error.consumed)
                continue
            except asyncio.IncompleteReadError as error:
                line = error.partial
                if discarding_line:
                    break
            if not line:
                break
            if discarding_line:
                # readuntil() consumed the bad line's terminating newline,
                # leaving any following valid records available for the loop.
                discarding_line = False
                continue
            text = line.decode("utf-8", errors="replace").rstrip("\r\n")
            if text.strip():
                await queue.put(text)

        # The child hit EOF on its own (robot unplugged, brain rebooted, etc.)
        # rather than via stop()/kill(), which cancel this task before it can
        # reach here. Reap it and tell the frontend so it doesn't stay stuck
        # in "streaming" until the user notices and clicks Stop.
        returncode = await proc.wait()
        async with self._op_lock:
            if self.proc is proc:
                self._prune_exited_process_state()
                if returncode == 0:
                    # This control marker lets the frontend clear its live
                    # streaming state without adding a misleading success
                    # exit diagnostic to the console.
                    await queue.put("[INTERNAL] terminal closed")
                else:
                    await queue.put(f"[UI] terminal exited (code {returncode})")


runner = ProsTerminalRunner()


# ----------------------------
# API endpoints
# ----------------------------
@app.on_event("shutdown")
async def _shutdown():
    # Ensure child process is cleaned up when server exits
    try:
        await runner.stop()
    except Exception:
        pass

@app.post("/api/start")
async def api_start(body: Optional[StartRequest] = None):
    try:
        return await runner.start(body.resume if body else None)
    except FileNotFoundError:
        return {"ok": False, "status": "Bundled MotionView PROS CLI not found"}
    except Exception as e:
        return {"ok": False, "status": f"start failed: {e}"}

@app.post("/api/stop")
async def api_stop():
    try:
        return await runner.stop()
    except Exception as e:
        return {"ok": False, "status": f"stop failed: {e}"}

@app.post("/api/kill")
async def api_kill():
    try:
        return await runner.kill()
    except Exception as e:
        return {"ok": False, "status": f"kill failed: {e}"}

class LogMessage(BaseModel):
    level: str = "INFO"
    message: str
    tag: Optional[str] = None

@app.post("/api/log")
async def api_log(msg: LogMessage):
    try:
        log_line(msg.level.upper(), msg.message, msg.tag)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "status": f"log failed: {e}"}

@app.get("/api/status")
async def api_status():
    lock = _get_lock()
    async with lock:
        pros_dir = str(PROS_PROJECT_DIR)
    return {
        "running": runner.running,
        "pid": runner.pid,
        "clients": len(clients),
        "pros_dir": pros_dir,
        "log_path": str(LOG_PATH) if LOG_PATH else None,
    }

@app.get("/api/pros-dir")
async def api_get_pros_dir():
    """Get the current PROS project directory."""
    lock = _get_lock()
    async with lock:
        return {"ok": True, "dir": str(PROS_PROJECT_DIR)}

def _search_roots_for_pros() -> List[Path]:
    home = Path.home()
    roots = [
        home / "Documents",
        home / "Desktop",
        home / "Projects",
        home / "Code",
        home / "pros",
    ]
    return [r for r in roots if r.exists() and r.is_dir()]

def _find_pros_projects(max_depth: int = 4, max_results: int = 10, time_budget_s: float = 1.5) -> List[str]:
    """
    Find directories containing a PROS project (project.pros) under common roots.
    Bounded by depth, results, and a short time budget to keep UI responsive.
    """
    results: List[str] = []
    start = time.time()
    for root in _search_roots_for_pros():
        for dirpath, dirnames, filenames in os.walk(root):
            if time.time() - start > time_budget_s:
                return results
            depth = len(Path(dirpath).relative_to(root).parts)
            if depth > max_depth:
                dirnames[:] = []
                continue
            if "project.pros" in filenames:
                results.append(str(Path(dirpath).resolve()))
                if len(results) >= max_results:
                    return results
    return results

@app.get("/api/pros-dir/auto")
async def api_auto_pros_dir():
    """Auto-detect PROS projects and return candidates."""
    try:
        candidates = _find_pros_projects()
        return {"ok": True, "candidates": candidates}
    except Exception as e:
        return {"ok": False, "status": f"error: {e}", "candidates": []}

@app.post("/api/pros-dir")
async def api_set_pros_dir(request: Request):
    """Set the PROS project directory. Expects JSON body with 'dir' field."""
    try:
        body = await request.json()
        dir_path = body.get("dir")
        
        if not dir_path:
            return {"ok": False, "status": "missing 'dir' field"}
        
        path = Path(dir_path).expanduser().resolve()
        if not path.exists():
            return {"ok": False, "status": f"path does not exist: {path}"}
        if not path.is_dir():
            return {"ok": False, "status": f"path is not a directory: {path}"}
        
        lock = _get_lock()
        async with lock:
            global PROS_PROJECT_DIR
            PROS_PROJECT_DIR = path
        
        return {"ok": True, "dir": str(PROS_PROJECT_DIR)}
    except Exception as e:
        return {"ok": False, "status": f"error: {e}"}


# ----------------------------
# Entrypoint
# ----------------------------
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--token", required=True)
    parser.add_argument("--allowed-origin", action="append", default=[])
    args = parser.parse_args()
    global BRIDGE_TOKEN, ALLOWED_ORIGINS
    BRIDGE_TOKEN = args.token
    ALLOWED_ORIGINS = {origin for origin in args.allowed_origin if origin}
    if not ALLOWED_ORIGINS:
        parser.error("at least one --allowed-origin is required")
    uvicorn.run(app, host=args.host, port=args.port, ws="websockets")

if __name__ == "__main__":
    main()
