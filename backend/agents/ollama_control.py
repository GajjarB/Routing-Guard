"""Start the local Ollama server and locate installed models.

Lets the user launch Ollama and pick any model already on their machine —
including models stored on a non-default drive, by pointing OLLAMA_MODELS at
that folder when starting. Everything here is local and free.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time

from backend.agents.spec_extractor import OLLAMA_HOST


class OllamaControlError(RuntimeError):
    """Raised when Ollama cannot be located or started."""


def find_ollama() -> str | None:
    """Return the ollama executable path, or None if not on PATH."""
    return shutil.which("ollama")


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
