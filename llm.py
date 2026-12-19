"""Model client for HwCheckerAgent with three backends.
Backends (select with backend=... or the LLM_BACKEND environment variable):
  api       OpenAI-compatible HTTP API (DeepSeek, OpenAI, OpenRouter, LM Studio, ...)
  opencode  opencode CLI: opencode run --model <provider/model> --format json
  ollama    local Ollama HTTP API: POST /api/chat on http://localhost:11434
Environment variables (also loaded from a .env file; real env vars win):
  LLM_BACKEND      api | opencode | ollama        (default: opencode)
  LLM_ENV_FILE     optional path to a .env file to load
  LLM_MODEL        global model id override for any backend
  OPENCODE_MODEL   model id for the opencode backend
                   (default: opencode/deepseek-v4.1-flash-free)
  OPENCODE_BIN     path to the opencode executable
  API_BASE_URL     base url for the api backend, e.g. https://api.deepseek.com/v1
  API_KEY          api key for the api backend (optional for local servers)
  API_MODEL        model id for the api backend
  OLLAMA_BASE_URL  base url for the ollama backend (default: http://localhost:11434)
  OLLAMA_MODEL     model id for the ollama backend
Legacy names LLM_BASE_URL and LLM_API_KEY are still accepted as aliases.
Usage:
    from llm import LLMClient
    client = LLMClient(backend="api", model="deepseek-chat",
                       base_url="https://api.deepseek.com/v1",
                       api_key="sk-...")
    print(client.complete(system_prompt, user_prompt).text)
"""
from __future__ import annotations
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
DEFAULT_TIMEOUT = 900.0
DEFAULT_BACKEND = "opencode"
DEFAULT_OPENCODE_MODEL = "opencode/deepseek-v4.1-flash-free"
# Kept for compatibility: default model of the opencode backend.
DEFAULT_MODEL = DEFAULT_OPENCODE_MODEL
DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434"
def _load_env_file() -> None:
    """Load KEY=VALUE pairs from a .env file into os.environ (without overriding)."""
    explicit = os.environ.get("LLM_ENV_FILE")
    candidates: list[Path] = [Path(explicit)] if explicit else [
        Path.cwd() / ".env",
        Path(__file__).resolve().parent / ".env",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if key and key not in os.environ:
                os.environ[key] = value
        if explicit:
            break
_load_env_file()
class LLMError(RuntimeError):
    """Raised when a model call fails."""
@dataclass
class LLMResult:
    """One model response."""
    text: str
    model: str
    duration_s: float
    raw: str = ""
def _bin() -> str:
    """Locate the opencode executable (OPENCODE_BIN/PATH/common install dirs)."""
    override = os.environ.get("OPENCODE_BIN")
    if override:
        if Path(override).is_file():
            return override
        raise LLMError(f"OPENCODE_BIN points to a missing file: {override}")
    found = shutil.which("opencode")
    if found:
        return found
    home = Path.home()
    candidates = [
        home / ".opencode" / "bin" / "opencode",
        home / ".local" / "bin" / "opencode",
        home / "bin" / "opencode",
        home / ".bun" / "bin" / "opencode",
        home / ".npm-global" / "bin" / "opencode",
        Path("/usr/local/bin/opencode"),
        Path("/opt/homebrew/bin/opencode"),
        Path("/usr/bin/opencode"),
    ]
    candidates.extend(sorted(home.glob(".nvm/versions/node/*/bin/opencode")))
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise LLMError(
        "opencode executable not found; install opencode, add it to PATH, "
        "or set OPENCODE_BIN to its full path"
    )
def _run(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            [_bin(), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise LLMError(f"opencode timed out after {timeout}s") from exc
    except FileNotFoundError as exc:
        raise LLMError(f"opencode executable not found: {_bin()}") from exc
def _collect_text(obj: Any, out: list[str]) -> None:
    if isinstance(obj, dict):
        if obj.get("type") == "text" and isinstance(obj.get("text"), str):
            out.append(obj["text"])
            return
        for value in obj.values():
            _collect_text(value, out)
    elif isinstance(obj, list):
        for value in obj:
            _collect_text(value, out)
def _extract_text(stdout: str) -> str:
    """Extract assistant text from `opencode run --format json` (NDJSON) output."""
    texts: list[str] = []
    plain: list[str] = []
    for raw_line in stdout.splitlines():
        line = ANSI_RE.sub("", raw_line).strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            plain.append(line)
            continue
        _collect_text(event, texts)
    if texts:
        return "".join(texts).strip()
    return "\n".join(plain).strip()
def _messages(system: str, user: str) -> list[dict[str, str]]:
    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": user})
    return messages
def _http_post_json(url: str, payload: dict, timeout: float, api_key: str = "") -> Any:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:600]
        except Exception:
            detail = ""
        raise LLMError(f"HTTP {exc.code} from {url}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise LLMError(f"request to {url} failed: {exc.reason}") from exc
    except OSError as exc:
        raise LLMError(f"request to {url} failed: {exc}") from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LLMError(f"response from {url} is not JSON: {raw[:300]}") from exc
def _api_chat_url(base_url: str) -> str:
    base = base_url.rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"
def _complete_api(
    system: str, user: str, model: str, base_url: str, api_key: str, timeout: float
) -> tuple[str, str]:
    url = _api_chat_url(base_url)
    payload = {
        "model": model,
        "messages": _messages(system, user),
        "temperature": 0,
        "stream": False,
    }
    response = _http_post_json(url, payload, timeout, api_key)
    choices = response.get("choices") if isinstance(response, dict) else None
    if not isinstance(choices, list) or not choices:
        raise LLMError(f"api response has no choices: {str(response)[:300]}")
    first = choices[0] if isinstance(choices[0], dict) else {}
    message = first.get("message") if isinstance(first, dict) else {}
    content = message.get("content") if isinstance(message, dict) else None
    text = content if isinstance(content, str) else ""
    if not text.strip():
        raise LLMError("api returned no text")
    return text, json.dumps(response, ensure_ascii=False)
def _complete_ollama(
    system: str, user: str, model: str, base_url: str, timeout: float
) -> tuple[str, str]:
    url = base_url.rstrip("/") + "/api/chat"
    payload = {
        "model": model,
        "messages": _messages(system, user),
        "stream": False,
        "options": {"temperature": 0},
    }
    response = _http_post_json(url, payload, timeout)
    message = response.get("message") if isinstance(response, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    text = content if isinstance(content, str) else ""
    if not text.strip():
        raise LLMError("ollama returned no text")
    return text, json.dumps(response, ensure_ascii=False)
def _complete_opencode(system: str, user: str, model: str, timeout: float) -> tuple[str, str]:
    prompt = f"SYSTEM INSTRUCTIONS:\n{system}\n\n{user}" if system else user
    process = _run(["run", "--model", model, "--format", "json", prompt], timeout)
    if process.returncode != 0:
        detail = (process.stderr or process.stdout or "").strip()[:600]
        raise LLMError(f"opencode run failed (exit {process.returncode}): {detail}")
    text = _extract_text(process.stdout or "")
    if not text:
        raise LLMError("opencode returned no text")
    return text, process.stdout or ""
def _ollama_base_url(base_url: str | None = None) -> str:
    value = (
        base_url
        or os.environ.get("OLLAMA_BASE_URL")
        or os.environ.get("LLM_BASE_URL")
        or DEFAULT_OLLAMA_BASE_URL
    )
    return value.rstrip("/")
def _list_ollama_models(base_url: str, timeout: float) -> list[str]:
    url = base_url.rstrip("/") + "/api/tags"
    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:600]
        except Exception:
            detail = ""
        raise LLMError(f"HTTP {exc.code} from {url}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise LLMError(f"cannot reach Ollama at {base_url}: {exc.reason}") from exc
    except OSError as exc:
        raise LLMError(f"cannot reach Ollama at {base_url}: {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LLMError(f"response from {url} is not JSON: {raw[:300]}") from exc
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return []
    return [
        item["name"]
        for item in models
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    ]
def list_models(
    timeout: float = 120.0, backend: str | None = None, base_url: str | None = None
) -> list[str]:
    """Return the model ids available to the selected backend (opencode or ollama)."""
    name = (backend or os.environ.get("LLM_BACKEND") or DEFAULT_BACKEND).strip().lower()
    if name == "opencode":
        process = _run(["models"], timeout)
        if process.returncode != 0:
            detail = (process.stderr or process.stdout or "").strip()[:600]
            raise LLMError(f"opencode models failed (exit {process.returncode}): {detail}")
        models: list[str] = []
        for line in (process.stdout or "").splitlines():
            line = ANSI_RE.sub("", line).strip()
            if line:
                models.append(line)
        return models
    if name == "ollama":
        return _list_ollama_models(_ollama_base_url(base_url), timeout)
    raise LLMError(f"list_models is not supported for backend '{name}'")
class LLMClient:
    """Call a model through the api, opencode or ollama backend."""
    def __init__(
        self,
        model: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        backend: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
    ):
        self.backend = (backend or os.environ.get("LLM_BACKEND") or DEFAULT_BACKEND).strip().lower()
        self.timeout = float(timeout)
        self.api_key = (
            api_key
            if api_key is not None
            else (os.environ.get("API_KEY") or os.environ.get("LLM_API_KEY", ""))
        )
        if self.backend == "opencode":
            self.model = (
                model
                or os.environ.get("LLM_MODEL")
                or os.environ.get("OPENCODE_MODEL")
                or DEFAULT_OPENCODE_MODEL
            )
            self.base_url = base_url or ""
        elif self.backend == "api":
            self.model = model or os.environ.get("LLM_MODEL") or os.environ.get("API_MODEL")
            self.base_url = (
                base_url
                or os.environ.get("API_BASE_URL")
                or os.environ.get("LLM_BASE_URL")
                or ""
            ).rstrip("/")
        elif self.backend == "ollama":
            self.model = model or os.environ.get("LLM_MODEL") or os.environ.get("OLLAMA_MODEL")
            self.base_url = _ollama_base_url(base_url)
        else:
            raise LLMError(f"unknown backend '{self.backend}'; use api, opencode or ollama")
    def complete(self, system: str, user: str, model: str | None = None) -> LLMResult:
        """Run the prompt through the configured backend and return the assistant text."""
        resolved = model or self.model
        if not resolved:
            raise LLMError(
                f"no model specified for backend '{self.backend}': pass model=... or set LLM_MODEL"
            )
        if self.backend == "api" and not self.base_url:
            raise LLMError("api backend requires LLM_BASE_URL or base_url=...")
        started = time.perf_counter()
        if self.backend == "opencode":
            text, raw = _complete_opencode(system, user, resolved, self.timeout)
        elif self.backend == "api":
            text, raw = _complete_api(
                system, user, resolved, self.base_url, self.api_key, self.timeout
            )
        else:
            text, raw = _complete_ollama(system, user, resolved, self.base_url, self.timeout)
        return LLMResult(
            text=text,
            model=resolved,
            duration_s=time.perf_counter() - started,
            raw=raw,
        )