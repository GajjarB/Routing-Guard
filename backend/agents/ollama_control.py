"""Start the local Ollama server and locate installed models.

Lets the user launch Ollama and pick any model already on their machine —
including models stored on a non-default drive, by pointing OLLAMA_MODELS at
that folder when starting. Everything here is local and free.
"""

from __future__ import annotations

import os
import shutil
import string
import subprocess
import sys
import time
from pathlib import Path

from backend.agents.spec_extractor import OLLAMA_HOST, get_model, set_model

# Model families preferred for structured JSON / SQL, best first. Used to
# auto-pick a model when the active one is not installed.
_MODEL_PREFERENCE = (
    "qwen2.5-coder", "qwen3-coder", "deepseek-coder", "codellama", "sqlcoder",
    "qwen2.5", "llama3.1", "llama3", "mistral", "gemma", "phi",
)


class OllamaControlError(RuntimeError):
    """Raised when Ollama cannot be located or started."""


def find_ollama() -> str | None:
    """Return the ollama executable path, or None if not on PATH."""
    return shutil.which("ollama")


def detect_models_dirs() -> list[str]:
    """Auto-detect existing Ollama model folders across the machine.

    Checks OLLAMA_MODELS, the default ~/.ollama/models, and (on Windows) common
    locations on every drive — so the user never has to type a path.
    """
    candidates: list[str] = []
    env_dir = os.environ.get("OLLAMA_MODELS")
    if env_dir:
        candidates.append(env_dir)
    candidates.append(str(Path.home() / ".ollama" / "models"))
    if sys.platform.startswith("win"):
        for letter in string.ascii_uppercase:
            root = f"{letter}:\\"
            if os.path.exists(root):
                candidates.append(os.path.join(root, ".ollama", "models"))
                candidates.append(os.path.join(root, "ollama", "models"))

    existing: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        normalized = os.path.normpath(candidate)
        key = normalized.lower()
        if key in seen:
            continue
        seen.add(key)
        if os.path.isdir(normalized):
            existing.append(normalized)
    return existing


def auto_select_model(installed: list[str]) -> str:
    """Pick the active model automatically.

    Keeps the current model if it is installed; otherwise chooses the best
    available by preference; otherwise the first installed. Returns the active
    model name.
    """
    current = get_model()
    if current in installed:
        return current
    for family in _MODEL_PREFERENCE:
        for model in installed:
            if model == family or model.startswith(family) or family in model:
                return set_model(model)
    if installed:
        return set_model(installed[0])
    return current


def auto_detect(start: bool = True) -> dict[str, object]:
    """One-call auto setup: locate, start if needed, list, and select a model.

    The UI calls this on load so the user enters nothing.
    """
    from backend.agents.spec_extractor import _ollama_disabled, ollama_status

    executable = find_ollama()
    model_dirs = detect_models_dirs()
    note: str | None = None
    started = False

    if _ollama_disabled():
        start = False
        note = "Ollama is disabled (OLLAMA_DISABLED); auto-start skipped."

    running = _is_ready()
    if not running and start and executable:
        models_path = None
        if model_dirs and not os.environ.get("OLLAMA_MODELS"):
            models_path = model_dirs[0]
        try:
            result = start_ollama(models_path)
            started = bool(result.get("started"))
            running = bool(result.get("ready")) or _is_ready()
        except OllamaControlError as exc:
            note = str(exc)
    elif not executable:
        note = "Ollama not found on PATH. Install from https://ollama.com."

    status = ollama_status()
    installed = status.get("installed_models", []) if isinstance(status, dict) else []
    active = auto_select_model(installed)

    return {
        "executable": executable,
        "models_dirs": model_dirs,
        "active_model": active,
        "installed_models": installed,
        "running": running or bool(status.get("available")),
        "started": started,
        "note": note,
        "host": OLLAMA_HOST,
    }


def _is_ready(timeout: float = 1.5) -> bool:
    try:
        import httpx

        response = httpx.get(f"{OLLAMA_HOST}/api/tags", timeout=timeout)
        return response.status_code == 200
    except Exception:  # noqa: BLE001
        return False


def wait_until_ready(seconds: float = 8.0) -> bool:
    """Poll the Ollama API until it responds or the timeout elapses."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if _is_ready():
            return True
        time.sleep(0.5)
    return _is_ready()


def start_ollama(models_path: str | None = None) -> dict[str, object]:
    """Start ``ollama serve`` detached. Optionally point it at a models folder.

    ``models_path`` can be any directory on any drive that holds Ollama models;
    it is exposed to the new process via the OLLAMA_MODELS environment variable.
    """
    if _is_ready():
        return {"started": False, "already_running": True, "ready": True}

    exe = find_ollama()
    if not exe:
        raise OllamaControlError(
            "Could not find 'ollama' on PATH. Install it from https://ollama.com "
            "(or add it to PATH), then try again."
        )

    env = os.environ.copy()
    if models_path:
        cleaned = models_path.strip().strip('"')
        if not os.path.isdir(cleaned):
            raise OllamaControlError(f"Models path does not exist: {cleaned}")
        env["OLLAMA_MODELS"] = cleaned

    creationflags = 0
    start_new_session = False
    if sys.platform.startswith("win"):
        # Detach so the server keeps running independently of this request.
        creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    else:
        start_new_session = True

    try:
        subprocess.Popen(  # noqa: S603 - launching the trusted local ollama binary
            [exe, "serve"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
            start_new_session=start_new_session,
        )
    except OSError as exc:
        raise OllamaControlError(f"Failed to start Ollama: {exc}") from exc

    ready = wait_until_ready()
    return {
        "started": True,
        "already_running": False,
        "ready": ready,
        "models_path": env.get("OLLAMA_MODELS"),
        "executable": exe,
    }
