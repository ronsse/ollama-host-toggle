"""Core hosting actions — start/stop/status/preload/unload.

Thin wrappers around Ollama's HTTP API, Windows process control, and nvidia-smi.
All subprocess calls run windowless so nothing flashes a console under pythonw.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

from .config import Config

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)


def _run(args: list[str], timeout: int = 15) -> subprocess.CompletedProcess:
    return subprocess.run(
        args, capture_output=True, text=True, timeout=timeout,
        creationflags=_CREATE_NO_WINDOW,
    )


_OLLAMA_IMAGES = ("ollama.exe", "ollama app.exe")


def ollama_running() -> bool:
    try:
        out = _run(["tasklist", "/FO", "CSV", "/NH"]).stdout.lower()
    except Exception:
        return False
    return any(img in out for img in _OLLAMA_IMAGES)


def get_version(cfg: Config) -> str | None:
    try:
        r = requests.get(cfg.version_url, timeout=3)
        r.raise_for_status()
        return r.json().get("version")
    except Exception:
        return None


def get_loaded_models(cfg: Config) -> list[dict]:
    try:
        r = requests.get(cfg.ps_url, timeout=3)
        r.raise_for_status()
        return r.json().get("models", []) or []
    except Exception:
        return []


# --- installed models --------------------------------------------------------
# Ollama keeps one manifest file per model tag under <models>/manifests*/<host>/
# <namespace>/<model>/<tag>. Reading those directly lists installed models even
# while Ollama is stopped. When Ollama is serving, /api/tags adds details.

_DEFAULT_REGISTRIES = {"registry.ollama.ai", "ollama.com"}
_MANIFEST_DIRS = ("manifests", "manifests-v2")
_MANIFEST_MEDIA = ("manifest.v2+json", "manifest.list.v2+json")


def models_dir(cfg: Config) -> Path:
    if cfg.models_dir:
        return Path(os.path.expandvars(os.path.expanduser(cfg.models_dir)))
    env = os.environ.get("OLLAMA_MODELS")
    if env:
        return Path(env)
    return Path.home() / ".ollama" / "models"


def normalize_name(name: str) -> str:
    """Canonical form for comparing model names: lowercase, default registry and
    `library/` dropped, `:latest` added when there's no tag."""
    n = (name or "").strip().lower()
    for host in _DEFAULT_REGISTRIES:
        if n.startswith(host + "/"):
            n = n[len(host) + 1:]
    if n.startswith("library/"):
        n = n[len("library/"):]
    if ":" not in n.rsplit("/", 1)[-1]:
        n += ":latest"
    return n


def _display_name(host: str, namespace: str, model: str, tag: str) -> str:
    base = model if namespace == "library" else f"{namespace}/{model}"
    if host not in _DEFAULT_REGISTRIES:
        base = f"{host}/{base}"
    return f"{base}:{tag}"


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _manifest_size(manifest: dict, blobs: Path, depth: int = 0) -> int | None:
    """Total bytes of a model's layers. Follows a manifest list (the newer layout)
    to the gguf/llama.cpp entry, which is what Ollama runs on Windows."""
    if manifest.get("layers"):
        sizes = [
            int(layer.get("size") or 0)
            for layer in manifest["layers"]
            if not str(layer.get("mediaType", "")).endswith(_MANIFEST_MEDIA)
        ]
        return sum(sizes) or None
    entries = manifest.get("manifests") or []
    if not entries or depth > 2:
        return None
    entries = sorted(entries, key=lambda e: e.get("format") != "gguf")
    for entry in entries:
        digest = str(entry.get("digest", "")).replace(":", "-")
        nested = _read_json(blobs / digest) if digest else None
        if nested:
            size = _manifest_size(nested, blobs, depth + 1)
            if size:
                return size
    return None


def list_installed_on_disk(cfg: Config) -> list[dict]:
    root = models_dir(cfg)
    blobs = root / "blobs"
    found: dict[str, dict] = {}
    for sub in _MANIFEST_DIRS:
        base = root / sub
        if not base.is_dir():
            continue
        for path in base.glob("*/*/*/*"):
            if not path.is_file():
                continue
            rel = path.relative_to(base).parts
            if len(rel) != 4:
                continue
            name = _display_name(*rel)
            key = normalize_name(name)
            entry = found.setdefault(key, {"name": name, "sizeBytes": None, "modified": None})
            if entry["sizeBytes"] is None:
                manifest = _read_json(path)
                if manifest:
                    entry["sizeBytes"] = _manifest_size(manifest, blobs)
            try:
                mtime = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
                entry["modified"] = max(filter(None, (entry["modified"], mtime)))
            except OSError:
                pass
    return sorted(found.values(), key=lambda m: m["name"].lower())


def _list_installed_via_api(cfg: Config) -> list[dict] | None:
    try:
        r = requests.get(cfg.tags_url, timeout=3)
        r.raise_for_status()
        models = r.json().get("models") or []
    except Exception:
        return None
    out = []
    for m in models:
        name = m.get("name") or m.get("model")
        if not name:
            continue
        details = m.get("details") or {}
        out.append({
            "name": name,
            "sizeBytes": m.get("size"),
            "modified": m.get("modified_at"),
            "family": details.get("family"),
            "parameterSize": details.get("parameter_size"),
            "quantization": details.get("quantization_level"),
        })
    return sorted(out, key=lambda m: m["name"].lower())


def list_installed(cfg: Config, serving: bool | None = None) -> tuple[list[dict], str]:
    """Installed models and where the list came from: "ollama" when the server
    answered, otherwise "disk"."""
    if serving is None:
        serving = get_version(cfg) is not None
    if serving:
        via_api = _list_installed_via_api(cfg)
        if via_api is not None:
            return via_api, "ollama"
    return list_installed_on_disk(cfg), "disk"


def resolve_model(installed: list[dict], model: str) -> str | None:
    """The installed model's name matching `model`, or None if it isn't installed."""
    want = normalize_name(model)
    for m in installed:
        if normalize_name(m["name"]) == want:
            return m["name"]
    return None


def check_model(cfg: Config, model: str) -> tuple[bool, str]:
    """(True, installed name) or (False, error). If the installed list can't be
    read at all, the model is let through so a scan problem never blocks loading."""
    installed, _ = list_installed(cfg)
    if not installed:
        return True, model
    name = resolve_model(installed, model)
    if name:
        return True, name
    names = ", ".join(m["name"] for m in installed)
    return False, f"model '{model}' is not installed; installed: {names}"


def menu_models(cfg: Config, installed: list[dict]) -> list[str]:
    """Models for the tray menu: installed ones, with any listed in config
    `models` first in that order. Falls back to config `models` if none found."""
    if not installed:
        return list(cfg.models)
    names = [m["name"] for m in installed]
    pinned = [n for n in (resolve_model(installed, p) for p in cfg.models) if n]
    seen = set(pinned)
    return pinned + [n for n in names if n not in seen]


def get_vram(cfg: Config) -> tuple[int | None, int | None]:
    try:
        out = _run([
            cfg.nvidia_smi_path,
            "--query-gpu=memory.used,memory.total",
            "--format=csv,noheader,nounits",
        ]).stdout.strip()
        used_s, total_s = (p.strip() for p in out.splitlines()[0].split(","))
        return int(used_s), int(total_s)
    except Exception:
        return None, None


def get_state(cfg: Config) -> dict:
    running = ollama_running()
    version = get_version(cfg) if running else None
    serving = version is not None
    models = get_loaded_models(cfg) if serving else []
    installed, source = list_installed(cfg, serving)
    used, total = get_vram(cfg)
    default = cfg.default_preload or None
    return {
        "host": cfg.host_label,
        "ollamaRunning": running,
        "ollamaVersion": version,
        "loadedModels": [m.get("name") for m in models if m.get("name")],
        "installedModels": [m["name"] for m in installed],
        "installedSource": source,
        "defaultPreload": default,
        "defaultPreloadInstalled": (resolve_model(installed, default) is not None) if default else None,
        "vramUsedMB": used,
        "vramTotalMB": total,
        "serving": serving,
        "ts": datetime.now(timezone.utc).isoformat(),
    }


def get_models(cfg: Config) -> dict:
    """Installed models with sizes (and details when Ollama is serving)."""
    serving = get_version(cfg) is not None
    installed, source = list_installed(cfg, serving)
    loaded = {normalize_name(m.get("name", "")) for m in (get_loaded_models(cfg) if serving else [])}
    _, total = get_vram(cfg)
    default = cfg.default_preload or None
    models = []
    for m in installed:
        size = m.get("sizeBytes")
        models.append({
            **{k: v for k, v in m.items() if k != "sizeBytes"},
            "sizeMB": round(size / 2**20) if size else None,
            "loaded": normalize_name(m["name"]) in loaded,
        })
    return {
        "host": cfg.host_label,
        "serving": serving,
        "source": source,
        "models": models,
        "defaultPreload": default,
        "defaultPreloadInstalled": (resolve_model(installed, default) is not None) if default else None,
        "vramTotalMB": total,
        "ts": datetime.now(timezone.utc).isoformat(),
    }


def start_serving(cfg: Config, wait_secs: int = 20) -> tuple[bool, str]:
    if not ollama_running():
        if not os.path.isfile(cfg.ollama_app_path):
            return False, f"ollama app not found at {cfg.ollama_app_path}"
        try:
            env = dict(os.environ, OLLAMA_HOST="0.0.0.0:11434")
            subprocess.Popen(
                [cfg.ollama_app_path],
                env=env,
                creationflags=_CREATE_NO_WINDOW | _DETACHED_PROCESS,
                close_fds=True,
            )
        except Exception as e:  # noqa: BLE001
            return False, f"failed to launch ollama: {e}"

    for _ in range(wait_secs):
        if get_version(cfg) is not None:
            return True, "serving"
        time.sleep(1)
    return False, "ollama API did not respond in time"


def preload(cfg: Config, model: str) -> tuple[bool, str]:
    if not model:
        return False, "no model specified"
    ok, resolved = check_model(cfg, model)
    if not ok:
        return False, resolved
    model = resolved
    try:
        r = requests.post(
            cfg.generate_url,
            json={"model": model, "prompt": "", "keep_alive": -1},
            timeout=180,
        )
        r.raise_for_status()
        return True, f"{model} loaded"
    except Exception as e:  # noqa: BLE001
        return False, f"preload failed: {e}"


def unload(cfg: Config, model: str) -> tuple[bool, str]:
    if not model:
        return False, "no model specified"
    try:
        r = requests.post(
            cfg.generate_url,
            json={"model": model, "prompt": "", "keep_alive": 0},
            timeout=30,
        )
        r.raise_for_status()
        return True, f"{model} unloaded"
    except Exception as e:  # noqa: BLE001
        return False, f"unload failed: {e}"


def stop_serving(cfg: Config) -> tuple[bool, str]:
    killed_any = False
    # Kill the desktop app first so it can't respawn ollama.exe, then the server.
    for image in ("ollama app.exe", "ollama.exe"):
        try:
            if _run(["taskkill", "/F", "/T", "/IM", image]).returncode == 0:
                killed_any = True
        except Exception:
            pass
    time.sleep(1)
    if ollama_running():
        return False, "ollama still running after kill"
    return True, "stopped" if killed_any else "already stopped"


def host_on(cfg: Config, model: str | None = None) -> tuple[bool, str, int]:
    """Start serving and preload a model. Returns (ok, message, http status).

    A model the caller named that isn't installed is refused before anything
    starts (400). If no model is named and `default_preload` isn't installed,
    serving still starts and the preload is skipped with a warning."""
    explicit = bool(model)
    model = model or cfg.default_preload
    note = None
    if model:
        known, resolved = check_model(cfg, model)
        if known:
            model = resolved
        elif explicit:
            return False, resolved, 400
        else:
            note, model = f"default_preload skipped: {resolved}", None
    ok, msg = start_serving(cfg)
    if not ok:
        return False, msg, 500
    if not model:
        return True, f"{msg}; {note}" if note else msg, 200
    p_ok, p_msg = preload(cfg, model)
    return p_ok, f"{msg}; {p_msg}", 200 if p_ok else 500
