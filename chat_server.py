"""
Локальный чат с автоматическим переключением между ИИ.
Чистый Python, без зависимостей.  Запуск: ярлык на рабочем столе или run.bat
"""

import base64
import binascii
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib import error, request

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
CONFIG_EXAMPLE = ROOT / "config.example.json"
SESSIONS_DIR = ROOT / "sessions"
ATTACH_DIR = ROOT / "sessions" / "attachments"
MAX_UPLOAD = 25 * 1024 * 1024

# файлы интерфейса, которые отдаём как есть
STATIC_TYPES = {
    "/manifest.webmanifest": "application/manifest+json; charset=utf-8",
    "/sw.js": "text/javascript; charset=utf-8",
    "/favicon.svg": "image/svg+xml",
    "/favicon.ico": "image/x-icon",
    "/icon-192.png": "image/png",
    "/icon-512.png": "image/png",
}

# --- провайдеры, совместимые с OpenAI API -------------------------------
PROVIDERS = {
    "github": {
        "base": "https://models.github.ai/inference/chat/completions",
        "env": "GITHUB_TOKEN",
        "note": "бесплатно, нужен GitHub-аккаунт (токен с правом models:read)",
    },
    "mistral": {
        "base": "https://api.mistral.ai/v1/chat/completions",
        "env": "MISTRAL_API_KEY",
        "note": "бесплатный тариф Experiment, без карты",
    },
    "cloudflare": {
        "base": "https://api.cloudflare.com/client/v4/accounts/{account}/ai/v1/chat/completions",
        "env": "CLOUDFLARE_API_TOKEN",
        "account_env": "CLOUDFLARE_ACCOUNT_ID",
        "note": "бесплатно 10 000 neurons/день, нужен account id",
    },
    "deepseek": {
        "base": "https://api.deepseek.com/chat/completions",
        "env": "DEEPSEEK_API_KEY",
        "note": "платно, но очень дёшево (~$0.28 / 1M токенов)",
    },
    "yandex": {
        "base": "https://llm.api.cloud.yandex.net/v1/chat/completions",
        "env": "YANDEX_API_KEY",
        "auth": "apikey",
        "note": "работает из РФ, есть стартовый грант",
    },
}

KEY_FIELDS = (
    "github", "mistral", "cloudflare", "cloudflare_account", "deepseek", "yandex"
)

COOLDOWN = {}
COOLDOWN_REASON = {}
COOLDOWN_SEC = 300
LOCK = threading.Lock()
SESS_LOCK = threading.Lock()
CFG_LOCK = threading.Lock()

# живой прогресс запроса: sessionID -> список событий
ACTIVITY = {}


def note(activity, kind, text, extra=None):
    if activity is None:
        return
    item = {"kind": kind, "text": str(text)[:180], "t": time.time()}
    if extra:
        item.update(extra)
    activity.append(item)
    if len(activity) > 60:
        activity.pop(0)

SKIP_DIRS = {
    "node_modules", ".git", "__pycache__", ".venv", "venv", "env", "dist",
    "build", ".idea", ".vscode", ".next", "target", ".cache", ".mypy_cache",
    "$recycle.bin", "system volume information", "appdata",
}
TEXT_EXT = {
    ".txt", ".md", ".rst", ".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".json",
    ".csv", ".tsv", ".html", ".htm", ".css", ".scss", ".yml", ".yaml", ".ini",
    ".cfg", ".conf", ".log", ".sql", ".sh", ".bat", ".ps1", ".cmd", ".xml",
    ".toml", ".rs", ".go", ".java", ".c", ".cpp", ".h", ".hpp", ".php", ".rb",
    ".swift", ".kt", ".lua", ".env", ".gitignore", ".dockerfile",
}
MAX_ENTRIES = 800
MAX_TOTAL_CHARS = 40000
MAX_FILE_CHARS = 6000
MAX_DEPTH = 3


class Fail(Exception):
    """Модель не смогла ответить — переходим к следующей."""

    def __init__(self, message, cooldown=0, all_opencode=False):
        super().__init__(message)
        self.cooldown = cooldown
        self.all_opencode = all_opencode


# --- конфиг --------------------------------------------------------------
def ensure_config():
    """Первый запуск: берём настройки из config.example.json."""
    if CONFIG_PATH.exists() or not CONFIG_EXAMPLE.exists():
        return
    CONFIG_PATH.write_text(CONFIG_EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    print("Создан config.json из config.example.json — впишите ключи в блок keys.")


def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    cfg.setdefault("keys", {})
    cfg.setdefault("chain", [])
    cfg.setdefault("system", "")
    cfg.setdefault("port", 8765)
    cfg.setdefault("app_window", True)
    cfg.setdefault("setup_complete", False)
    cfg.setdefault("open_settings_on_start", True)
    cfg.setdefault("request_timeout", 120)
    return cfg


def provider_info():
    """Описание провайдеров для экрана настроек."""
    out = [{"id": "opencode", "note": "бесплатные модели через opencode CLI",
            "fields": []}]
    for pid, p in PROVIDERS.items():
        fields = ["token"]
        if "{account}" in p["base"]:
            fields.append("account")
        out.append({"id": pid, "note": p["note"], "fields": fields,
                    "env": p.get("env", "")})
    return out


def public_config(cfg=None):
    """Настройки для локального интерфейса (сервер слушает только 127.0.0.1)."""
    cfg = cfg if cfg is not None else load_config()
    keys = cfg.get("keys") or {}
    return {
        "port": int(cfg.get("port", 8765)),
        "app_window": bool(cfg.get("app_window", True)),
        "system": cfg.get("system", ""),
        "keys": {k: str(keys.get(k) or "") for k in KEY_FIELDS},
        "chain": [
            {"provider": str(s.get("provider", "")), "model": str(s.get("model", ""))}
            for s in cfg.get("chain", []) if isinstance(s, dict)
        ],
        "setup_complete": bool(cfg.get("setup_complete", False)),
        "open_settings_on_start": bool(cfg.get("open_settings_on_start", True)),
        "request_timeout": int(cfg.get("request_timeout", 120)),
    }


def save_config(cfg):
    """Атомарная запись настроек, чтобы интерфейс не прочитал полфайла."""
    raw = json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"
    with CFG_LOCK:
        tmp = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
        tmp.write_text(raw, encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)


def normalize_config(data, current):
    """Проверяем и объединяем настройки, пришедшие из интерфейса."""
    if not isinstance(data, dict):
        raise ValueError("ожидался объект настроек")

    cfg = dict(current)

    try:
        port = int(data.get("port", cfg.get("port", 8765)))
    except (TypeError, ValueError):
        raise ValueError("порт должен быть числом")
    if not 1024 <= port <= 65535:
        raise ValueError("порт должен быть в диапазоне 1024–65535")
    cfg["port"] = port

    for flag in ("app_window", "open_settings_on_start"):
        if flag in data:
            cfg[flag] = bool(data[flag])

    if "request_timeout" in data:
        try:
            timeout = int(data["request_timeout"])
        except (TypeError, ValueError):
            raise ValueError("таймаут должен быть числом")
        if not 30 <= timeout <= 600:
            raise ValueError("таймаут должен быть от 30 до 600 секунд")
        cfg["request_timeout"] = timeout

    # раз настройки сохранены — мастер первого запуска больше не нужен
    cfg["setup_complete"] = True

    if "system" in data:
        system = data["system"]
        if not isinstance(system, str):
            raise ValueError("системный промпт должен быть текстом")
        cfg["system"] = system[:20000]

    if "keys" in data:
        keys = data["keys"]
        if not isinstance(keys, dict):
            raise ValueError("ключи должны быть объектом")
        cfg["keys"] = dict(cfg.get("keys") or {})
        for field in KEY_FIELDS:
            if field in keys:
                val = keys[field]
                if not isinstance(val, str):
                    raise ValueError("ключ «" + field + "» должен быть текстом")
                cfg["keys"][field] = val.strip()[:1000]

    if "chain" in data:
        chain_in = data["chain"]
        if not isinstance(chain_in, list):
            raise ValueError("цепочка моделей должна быть списком")
        allowed = {"opencode"} | set(PROVIDERS)
        steps = []
        for step in chain_in:
            if not isinstance(step, dict):
                raise ValueError("неверная запись модели")
            pid = str(step.get("provider", "")).strip()
            model = str(step.get("model", "")).strip()
            if pid not in allowed:
                raise ValueError("неизвестный провайдер: " + (pid or "—"))
            if not model or len(model) > 200:
                raise ValueError("неверная модель у провайдера " + pid)
            steps.append({"provider": pid, "model": model})
        cfg["chain"] = steps[:50]

    return cfg


def api_key(cfg, provider):
    key = (cfg.get("keys", {}).get(provider) or "").strip()
    if key:
        return key
    env = PROVIDERS.get(provider, {}).get("env")
    return (os.environ.get(env) or "").strip() if env else ""


def account_id(cfg, provider):
    val = (cfg.get("keys", {}).get(provider + "_account") or "").strip()
    if val:
        return val
    env = PROVIDERS.get(provider, {}).get("account_env")
    return (os.environ.get(env) or "").strip() if env else ""


def is_ready(cfg, provider):
    if provider == "opencode":
        return True
    if provider not in PROVIDERS:
        return False
    if not api_key(cfg, provider):
        return False
    if "{account}" in PROVIDERS[provider]["base"] and not account_id(cfg, provider):
        return False
    return True


def chain(cfg):
    now = time.time()
    items = []
    for i, step in enumerate(cfg["chain"]):
        pid, model = step["provider"], step["model"]
        if not is_ready(cfg, pid):
            continue
        mid = f"{pid}/{model}"
        items.append({
            "id": mid, "provider": pid, "model": model,
            "rank": i, "cooling": COOLDOWN.get(mid, 0) > now,
        })
    items.sort(key=lambda x: (x["cooling"], x["rank"]))
    return items


# --- сессии --------------------------------------------------------------
def sess_path(sid):
    return SESSIONS_DIR / f"{sid}.json"


def sess_list():
    SESSIONS_DIR.mkdir(exist_ok=True)
    out = []
    for f in SESSIONS_DIR.glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        out.append({
            "id": d.get("id", f.stem),
            "title": d.get("title", "Без названия"),
            "updated": d.get("updated", 0),
            "count": len(d.get("messages", [])),
            "folder": (d.get("folder") or {}).get("path"),
        })
    out.sort(key=lambda x: x["updated"], reverse=True)
    return out


def sess_get(sid):
    p = sess_path(sid)
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    # запрос мог остаться "выполняющимся" после падения/перезапуска сервера
    if d.get("running"):
        started = (d.get("running") or {}).get("started", 0)
        with LOCK:
            alive = sid in ACTIVITY
        if not alive or (started and time.time() - started > 600):
            d.pop("running", None)
    return d


def sess_save(d):
    """Атомарная запись: читатель не увидит наполовину записанный JSON."""
    SESSIONS_DIR.mkdir(exist_ok=True)
    d["updated"] = time.time()
    p = sess_path(d["id"])
    raw = json.dumps(d, ensure_ascii=False, indent=1)
    with SESS_LOCK:
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(raw, encoding="utf-8")
        os.replace(tmp, p)


def sess_new(title="Новый чат"):
    sid = uuid.uuid4().hex[:12]
    d = {"id": sid, "title": title, "created": time.time(),
         "updated": time.time(), "messages": [], "folder": None}
    sess_save(d)
    return d


def sess_add_user(sid, text):
    """Сохраняем вопрос сразу, не дожидаясь ответа модели."""
    d = sess_get(sid) if sid else None
    if not d:
        d = sess_new()
    d["messages"].append({"role": "user", "content": text})
    if d["title"] in ("Новый чат", "") and len(d["messages"]) == 1:
        d["title"] = text[:48].replace("\n", " ")
    sess_save(d)
    return d


# --- загруженные файлы ---------------------------------------------------
def save_uploads(sid, files):
    if not isinstance(files, list):
        raise ValueError("список файлов ожидался")
    if not files:
        return []
    if len(files) > 12:
        raise ValueError("можно приложить не больше 12 файлов за раз")

    folder = ATTACH_DIR / sid
    folder.mkdir(parents=True, exist_ok=True)
    result, total = [], 0
    for f in files:
        if not isinstance(f, dict):
            continue
        name = Path(str(f.get("name") or "файл")).name[:120] or "файл"
        data = str(f.get("data") or "")
        if data.startswith("data:") and "," in data:
            data = data.split(",", 1)[1]
        try:
            raw = base64.b64decode(data)
        except (binascii.Error, ValueError):
            raise ValueError("не удалось прочитать файл: " + name)
        if len(raw) > MAX_UPLOAD:
            raise ValueError("файл больше 25 МБ: " + name)
        total += len(raw)
        if total > 80 * 1024 * 1024:
            raise ValueError("суммарно больше 80 МБ")
        safe = re.sub(r"[^\w.\-() ]", "_", name)
        path = folder / (uuid.uuid4().hex[:8] + "_" + safe)
        path.write_bytes(raw)
        result.append({"name": name, "path": str(path), "size": len(raw),
                       "type": str(f.get("type") or "")})
    return result


# --- папка как контекст --------------------------------------------------
def human(n):
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if n < 1024:
            return f"{n:.0f}{unit}" if unit == "Б" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}ТБ"


def build_context(path):
    root = Path(path)
    if not root.is_dir():
        raise ValueError("это не папка")

    tree, blocks, files = [], [], []
    total = 0
    stopped = False

    for dirpath, dirnames, filenames in os.walk(root):
        rel = Path(dirpath).relative_to(root)
        depth = 0 if str(rel) == "." else len(rel.parts)
        dirnames[:] = sorted(
            d for d in dirnames
            if d.lower() not in SKIP_DIRS and not d.startswith(".")
        )
        if depth >= MAX_DEPTH:
            dirnames[:] = []

        prefix = "    " * depth
        if str(rel) != ".":
            tree.append(f"{prefix}{rel.name}/")

        for f in sorted(filenames):
            if len(files) >= MAX_ENTRIES:
                stopped = True
                break
            fp = Path(dirpath) / f
            try:
                size = fp.stat().st_size
            except OSError:
                size = 0
            files.append({"name": f, "rel": str(fp.relative_to(root)), "size": size})
            tree.append(f"{prefix}    {f}  ({human(size)})")

            if (fp.suffix.lower() in TEXT_EXT and size < 2_000_000
                    and total < MAX_TOTAL_CHARS):
                try:
                    content = fp.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    continue
                if len(content) > MAX_FILE_CHARS:
                    content = content[:MAX_FILE_CHARS] + "\n…(файл обрезан)"
                total += len(content)
                blocks.append(f"=== {fp.relative_to(root)} ===\n{content}")
        if stopped:
            break

    if not files:
        context = f"Папка: {root}\n(папка пустая)"
    else:
        context = (
            f"Папка: {root}\n"
            f"Файлов: {len(files)}{'+' if stopped else ''}\n\n"
            f"Структура:\n" + "\n".join(tree[:900])
        )
        if blocks:
            context += "\n\nСодержимое текстовых файлов:\n\n" + "\n\n".join(blocks)

    return {
        "path": str(root),
        "files": len(files),
        "chars": len(context),
        "context": context,
        "preview": files[:200],
        "built": time.time(),
    }


# --- вызов моделей -------------------------------------------------------
def flatten(messages, system):
    parts = []
    if system:
        parts.append(system)
    for m in messages:
        role = "Пользователь" if m["role"] == "user" else "Ассистент"
        parts.append(f"{role}: {m['content']}")
        files = m.get("attachments") or []
        if files:
            names = ", ".join(f.get("name", "?") for f in files)
            paths = "; ".join(f.get("path", "") for f in files)
            parts.append(
                f"Приложено файлов к сообщению: {names}\n"
                f"Пути на диске (доступны через инструменты): {paths}\n"
                "Изображения также переданы как вложения — посмотри их, если модель поддерживает зрение."
            )
    parts.append("Ассистент:")
    return "\n\n".join(parts)


def call_opencode(cfg, model, messages, system=None, activity=None, attachments=None):
    """Обычный путь opencode run — тот же, что у интерактивного чата.

    Экспериментальный /api/experimental/generate/text имеет отдельный лимит
    и почти всегда отдаёт 429, поэтому его не используем.
    """
    prompt = flatten(messages, cfg["system"] if system is None else system)
    args = ["opencode", "run", "--model", "opencode/" + model,
            "--format", "json", "--archived"]
    for f in attachments or []:
        p = f.get("path") if isinstance(f, dict) else str(f)
        if p and Path(p).is_file():
            args += ["--file", p]
    try:
        timeout = int(cfg.get("request_timeout", 120) or 120)
    except (TypeError, ValueError):
        timeout = 120
    timeout = max(30, min(timeout, 600))

    r = None
    for attempt in range(2):
        limit = timeout if attempt == 0 else min(timeout, 60)
        try:
            r = subprocess.run(
                args, input=prompt,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=limit, cwd=ROOT,
            )
            break
        except FileNotFoundError:
            raise Fail("opencode CLI не найден")
        except subprocess.TimeoutExpired:
            note(activity, "fail",
                 f"таймаут {limit} с" + (", повторяю" if attempt == 0 else ""))
            if attempt:
                raise Fail(f"таймаут {limit} с после повтора", cooldown=30)
    if r is None:
        raise Fail("не удалось запустить модель")

    events = []
    for line in (r.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        events.append(e)

        typ = e.get("type")
        part = e.get("part") if isinstance(e.get("part"), dict) else {}
        if typ in ("reasoning", "thinking") or part.get("type") in ("reasoning", "thinking"):
            txt = str(part.get("text") or "").strip()
            if txt:
                note(activity, "thought", txt[:90])
        elif typ == "tool_use":
            tool = part.get("tool") or "инструмент"
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            inp = state.get("input") if isinstance(state.get("input"), dict) else {}
            status = state.get("status") or ""
            path = inp.get("path") or inp.get("file") or inp.get("filePath") or ""

            if tool in ("write", "create", "new_file"):
                content = str(inp.get("content") or "")
                note(activity, "add", f"{path or 'файл'} · +{len(content.splitlines())} строк",
                     {"path": path, "content": content[:400]})
            elif tool in ("edit", "patch", "apply_patch", "replace"):
                old = str(inp.get("oldString") or inp.get("old") or "")
                new = str(inp.get("newString") or inp.get("new") or "")
                note(activity, "edit",
                     f"{path or 'файл'} · −{len(old.splitlines())} +{len(new.splitlines())}",
                     {"path": path, "old": old[:300], "new": new[:300]})
            elif tool in ("delete", "remove", "rm"):
                note(activity, "delete", str(path or inp.get("command") or "")[:180],
                     {"path": path})
            elif tool in ("bash", "shell", "terminal"):
                cmd = str(inp.get("command") or "")
                kind = "delete" if re.search(r"\b(rm|del|remove)\b", cmd, re.I) else "shell"
                note(activity, kind, cmd[:180], {"command": cmd[:400]})
            elif tool in ("read", "grep", "glob", "list"):
                detail = path or inp.get("pattern") or inp.get("query") or ""
                note(activity, "read", f"{tool}: {detail}"[:180],
                     {"path": str(detail)[:300]})
            else:
                detail = path or inp.get("url") or inp.get("query") or ""
                note(activity, "tool", f"{tool}: {detail}" if detail else tool)

            if status == "error":
                note(activity, "fail", str(state.get("error") or "ошибка инструмента")[:120])
        elif typ == "text":
            txt = str(part.get("text") or "").strip()
            if txt:
                note(activity, "answer", txt[:70])
        elif typ == "error":
            er = e.get("error") or {}
            em = er.get("message") or ""
            # лимит уже будет показан понятной фразой из ask()
            if "limit" not in (str(er.get("type") or "") + em).lower():
                note(activity, "fail", em[:90])

    err = next((e.get("error") for e in events if e.get("type") == "error"), None)
    if err:
        kind, msg = err.get("type") or "", err.get("message") or ""
        ms = err.get("retryAfterMs") or 0
        if "limit" in (kind + msg).lower() or ms:
            cool = (ms / 1000) if ms else COOLDOWN_SEC
            until = time.strftime("%H:%M", time.localtime(time.time() + cool))
            raise Fail(f"лимит до {until}", cooldown=cool, all_opencode=True)
        if "country" in msg.lower():
            raise Fail("недоступна в вашей стране", cooldown=86400, all_opencode=True)
        raise Fail(f"{kind}: {msg[:80]}")

    texts = [
        (e["part"].get("messageID"), e["part"].get("text", ""))
        for e in events
        if e.get("type") == "text" and isinstance(e.get("part"), dict)
    ]
    if not texts:
        detail = (r.stderr or r.stdout or "").replace("\n", " ")[:100]
        raise Fail(f"нет ответа (rc={r.returncode}): {detail}")

    last_id = texts[-1][0]
    text = "".join(t for mid, t in texts if mid == last_id).strip()
    if not text:
        raise Fail("пустой ответ")
    return text


def call_openai(cfg, provider, model, messages, max_tokens=None, system=None, activity=None):
    key = api_key(cfg, provider)
    if not key:
        raise Fail("нет ключа")
    note(activity, "model", f"подключаюсь к {provider}")

    base = PROVIDERS[provider]["base"]
    if "{account}" in base:
        base = base.replace("{account}", account_id(cfg, provider))

    sys_text = cfg["system"] if system is None else system
    payload = {"model": model, "messages": list(messages), "temperature": 0.7}
    if sys_text:
        payload["messages"] = [{"role": "system", "content": sys_text}] + list(messages)
    if max_tokens:
        payload["max_tokens"] = max_tokens

    headers = {"Content-Type": "application/json"}
    if PROVIDERS[provider].get("auth") == "apikey":
        headers["Authorization"] = f"Api-Key {key}"
    else:
        headers["Authorization"] = f"Bearer {key}"

    req = request.Request(base, data=json.dumps(payload).encode("utf-8"), headers=headers)
    try:
        with request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        if "<html" in raw.lower():
            raise Fail(f"заблокировано (HTTP {e.code}, Cloudflare/регион)", cooldown=86400)
        short = raw.replace("\n", " ")[:100]
        if e.code == 429:
            raise Fail(f"лимит (429): {short}", cooldown=COOLDOWN_SEC)
        if e.code in (401, 403):
            raise Fail(f"нет доступа ({e.code}): {short}", cooldown=COOLDOWN_SEC)
        raise Fail(f"HTTP {e.code}: {short}")
    except Exception as e:
        raise Fail(f"сеть: {str(e)[:80]}")

    try:
        text = data["choices"][0]["message"]["content"].strip()
        note(activity, "answer", "ответ получен")
        return text
    except Exception:
        raise Fail("непонятный формат ответа")


def call_model(cfg, step, messages, system=None, activity=None, attachments=None):
    if step["provider"] == "opencode":
        return call_opencode(cfg, step["model"], messages, system, activity, attachments)
    return call_openai(cfg, step["provider"], step["model"], messages,
                       system=system, activity=activity)


def ask(cfg, messages, only=None, system_override=None, activity=None, attachments=None):
    steps = chain(cfg)
    if only:
        steps = [s for s in steps if s["id"] == only] or steps

    # если все модели на перезарядке — не дёргаем их зря, выдаём причину сразу
    if not only and steps and all(s["cooling"] for s in steps):
        note(activity, "fail", "все модели на перезарядке")
        reasons = []
        for s in steps:
            r = COOLDOWN_REASON.get(s["id"], "недоступна")
            if r not in reasons:
                reasons.append(r)
        return {"ok": False, "text": "", "model": None, "ms": 0,
                "trace": [{"model": "—", "error": r} for r in reasons[:3]]}

    steps = [s for s in steps if not s["cooling"]] or steps
    system = cfg["system"] if system_override is None else system_override
    for f in attachments or []:
        name = f.get("name") if isinstance(f, dict) else ""
        if not name and isinstance(f, dict):
            name = Path(f.get("path") or "").name
        note(activity, "attach", "вложение: " + (name or "файл"))
    trace = []
    for step in steps:
        t0 = time.time()
        note(activity, "model", "пробую " + step["id"])
        try:
            text = call_model(cfg, step, messages, system, activity, attachments)
            ms = int((time.time() - t0) * 1000)
            with LOCK:
                COOLDOWN.pop(step["id"], None)
            return {"ok": True, "text": text, "model": step["id"],
                    "ms": ms, "trace": trace}
        except Fail as e:
            ms = int((time.time() - t0) * 1000)
            note(activity, "fail", str(e))
            trace.append({"model": step["id"], "error": str(e), "ms": ms})
            cool = getattr(e, "cooldown", 0)
            if not cool and ("лимит" in str(e) or "429" in str(e) or "нет доступа" in str(e)):
                cool = COOLDOWN_SEC
            if cool:
                with LOCK:
                    if getattr(e, "all_opencode", False):
                        # у бесплатных моделей OpenCode общий лимит на аккаунт
                        for other in cfg["chain"]:
                            if other["provider"] == "opencode":
                                mid = other["provider"] + "/" + other["model"]
                                COOLDOWN[mid] = time.time() + cool
                                COOLDOWN_REASON[mid] = str(e)
                    else:
                        COOLDOWN[step["id"]] = time.time() + cool
                        COOLDOWN_REASON[step["id"]] = str(e)
            continue

    return {"ok": False, "text": "", "model": None, "ms": 0, "trace": trace}


def failure_text(res):
    """Текст ошибки, который сохраняем в историю, чтобы он не исчезал."""
    tr = res.get("trace") or []
    if tr and all("лимит" in (x.get("error") or "").lower() for x in tr):
        return ("Бесплатный лимит моделей исчерпан. Дождитесь сброса "
                "или добавьте ключ другого провайдера в config.json.")
    lines = "\n".join(f"• {x.get('model')} — {x.get('error')}" for x in tr)
    return "Ни одна модель не ответила." + ("\n\n" + lines if lines else "")


def check_keys(cfg):
    results, seen = [], set()
    for step in cfg["chain"]:
        pid = step["provider"]
        if pid in seen or pid == "opencode":
            continue
        seen.add(pid)
        if not is_ready(cfg, pid):
            results.append({"provider": pid, "status": "нет ключа",
                            "note": PROVIDERS[pid]["note"]})
            continue
        t0 = time.time()
        try:
            call_openai(cfg, pid, step["model"],
                        [{"role": "user", "content": "ping"}], max_tokens=1)
            results.append({"provider": pid, "status": "работает",
                            "ms": int((time.time() - t0) * 1000)})
        except Fail as e:
            results.append({"provider": pid, "status": "ошибка", "error": str(e)})
    return results


# --- открытие окна приложения --------------------------------------------
def find_app_browser():
    """Edge или Chrome — умеют открывать страницу как отдельное окно."""
    if os.name != "nt":
        return None
    bases = [os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"),
             os.environ.get("LOCALAPPDATA")]
    rels = (r"Microsoft\Edge\Application\msedge.exe",
            r"Google\Chrome\Application\chrome.exe")
    for base in bases:
        if not base:
            continue
        for rel in rels:
            path = os.path.join(base, rel)
            if os.path.isfile(path):
                return path
    return None


def screen_size():
    """Реальное разрешение экрана — чтобы окно сразу открылось максимальным."""
    try:
        import ctypes
        u = ctypes.windll.user32
        return int(u.GetSystemMetrics(0)), int(u.GetSystemMetrics(1))
    except Exception:
        return 1280, 900


def maximize_chat_window():
    """Ставит окно чата в состояние «развёрнуто» через Win32."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        proto = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        found = []

        def cb(hwnd, _):
            if not u.IsWindowVisible(hwnd):
                return True
            n = u.GetWindowTextLengthW(hwnd)
            if not n:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(hwnd, buf, n + 1)
            if "AI-чат" in buf.value or "AI-chat" in buf.value:
                found.append(hwnd)
                return False
            return True

        u.EnumWindows(proto(cb), 0)
        for hwnd in found:
            u.ShowWindow(hwnd, 3)          # SW_MAXIMIZE
            u.SetForegroundWindow(hwnd)
        return bool(found)
    except Exception:
        return False


def open_window(url, app_window=True):
    """Открывает чат отдельным развёрнутым окном без адресной строки."""
    exe = find_app_browser() if app_window else None
    if exe:
        try:
            w, h = screen_size()
            subprocess.Popen([
                exe, f"--app={url}",
                "--start-maximized",
                f"--window-size={w},{h}",
                "--window-position=0,0",
            ])

            def wait_and_maximize():
                for _ in range(15):
                    time.sleep(0.4)
                    if maximize_chat_window():
                        break

            threading.Thread(target=wait_and_maximize, daemon=True).start()
            return
        except OSError:
            pass
    webbrowser.open(url)


# --- файловая система для выбора папки -----------------------------------
def browse(path):
    if not path:
        drives = []
        for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            d = Path(f"{letter}:\\")
            if d.exists():
                drives.append({"name": f"{letter}:\\", "path": str(d)})
        return {"path": "", "parent": None, "dirs": drives, "is_root": True}

    p = Path(path)
    if not p.is_dir():
        raise ValueError("нет такой папки")

    dirs = []
    try:
        for entry in sorted(p.iterdir(), key=lambda x: x.name.lower()):
            if entry.is_dir() and not entry.name.startswith("."):
                dirs.append({"name": entry.name, "path": str(entry)})
    except PermissionError:
        pass

    parent = str(p.parent) if p.parent != p else ""
    return {"path": str(p), "parent": parent, "dirs": dirs, "is_root": False}


# --- HTTP ----------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        raw = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def do_GET(self):
        from urllib.parse import parse_qs, urlparse
        u = urlparse(self.path)
        q = parse_qs(u.query)
        p = u.path

        try:
            if p in ("/", "/index.html"):
                self._send(200, (ROOT / "index.html").read_bytes(), "text/html; charset=utf-8")
            elif p in STATIC_TYPES:
                f = ROOT / p.lstrip("/")
                if f.is_file():
                    self._send(200, f.read_bytes(), STATIC_TYPES[p])
                else:
                    self._send(404, "not found", "text/plain; charset=utf-8")
            elif p == "/api/ping":
                self._json({"ok": True})
            elif p == "/api/config":
                self._json({"config": public_config(), "providers": provider_info()})
            elif p == "/api/models":
                self._json({"models": chain(load_config())})
            elif p == "/api/check":
                self._json({"results": check_keys(load_config())})
            elif p == "/api/activity":
                sid = (q.get("sessionID") or [""])[0]
                with LOCK:
                    items = list(ACTIVITY.get(sid, []))
                d = sess_get(sid)
                self._json({"items": items, "running": bool(d and d.get("running"))})
            elif p == "/api/sessions":
                self._json({"sessions": sess_list()})
            elif re.fullmatch(r"/api/sessions/[0-9a-f]{6,32}", p):
                d = sess_get(p.rsplit("/", 1)[1])
                self._json({"session": d} if d else {"error": "нет сессии"}, 200 if d else 404)
            elif p == "/api/browse":
                self._json(browse((q.get("path") or [""])[0]))
            else:
                self._send(404, "not found", "text/plain; charset=utf-8")
        except Exception as e:
            self._json({"error": str(e)}, 500)

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            return self._json({"error": "плохой JSON"}, 400)

        try:
            if self.path == "/api/sessions":
                self._json({"session": sess_new(data.get("title") or "Новый чат")})

            elif self.path == "/api/config":
                current = load_config()
                cfg = normalize_config(data, current)
                restart = (cfg["port"] != current.get("port")
                           or cfg["app_window"] != current.get("app_window"))
                save_config(cfg)
                with LOCK:
                    COOLDOWN.clear()
                    COOLDOWN_REASON.clear()
                self._json({"ok": True, "config": public_config(cfg),
                            "providers": provider_info(), "restart_needed": restart})

            elif self.path == "/api/config/reset":
                if CONFIG_EXAMPLE.exists():
                    cfg = json.loads(CONFIG_EXAMPLE.read_text(encoding="utf-8"))
                else:
                    cfg = load_config()
                save_config(cfg)
                with LOCK:
                    COOLDOWN.clear()
                    COOLDOWN_REASON.clear()
                self._json({"ok": True, "config": public_config(cfg),
                            "providers": provider_info(), "restart_needed": True})

            elif self.path == "/api/message":
                text = (data.get("message") or "").strip()
                if not text:
                    return self._json({"error": "пустое сообщение"}, 400)
                d = sess_add_user(data.get("sessionID"), text)
                self._json({"ok": True, "sessionID": d["id"], "session": d})

            elif self.path == "/api/upload":
                sid = data.get("sessionID")
                d = sess_get(sid) if sid else None
                if not d:
                    d = sess_new()
                    sid = d["id"]
                files = save_uploads(sid, data.get("files") or [])
                self._json({"ok": True, "sessionID": sid, "files": files})

            elif self.path == "/api/chat":
                self._json(self.handle_chat(data))

            elif self.path == "/api/context":
                sid, path = data.get("sessionID"), (data.get("path") or "").strip()
                d = sess_get(sid) if sid else None
                if not d:
                    return self._json({"error": "нет сессии"}, 404)
                info = build_context(path)
                d["folder"] = {k: info[k] for k in ("path", "files", "chars", "context", "built")}
                sess_save(d)
                info.pop("context")
                self._json({"ok": True, "folder": info, "session": d})

            elif re.fullmatch(r"/api/sessions/[0-9a-f]{6,32}/update", self.path):
                sid = self.path.split("/")[3]
                d = sess_get(sid)
                if not d:
                    return self._json({"error": "нет сессии"}, 404)
                if "title" in data:
                    d["title"] = (data["title"] or "").strip()[:80] or d["title"]
                if "folder" in data:
                    d["folder"] = data["folder"]
                sess_save(d)
                self._json({"session": d})

            elif re.fullmatch(r"/api/sessions/[0-9a-f]{6,32}/delete", self.path):
                sid = self.path.split("/")[3]
                p = sess_path(sid)
                if p.exists():
                    p.unlink()
                self._json({"ok": True})

            else:
                self._send(404, "not found", "text/plain; charset=utf-8")
        except Exception as e:
            self._json({"error": str(e)}, 500)

    def handle_chat(self, data):
        sid = data.get("sessionID")
        text = (data.get("message") or "").strip()
        only = data.get("model") or None
        if not text:
            return {"ok": False, "error": "пустое сообщение", "trace": []}

        d = sess_get(sid) if sid else None
        if not d:
            d = sess_new()
            sid = d["id"]

        attachments = data.get("attachments") or []
        if not isinstance(attachments, list):
            attachments = []

        activity = []
        with LOCK:
            for sid0, old_items in list(ACTIVITY.items()):
                if not old_items or time.time() - old_items[-1]["t"] > 600:
                    ACTIVITY.pop(sid0, None)
            ACTIVITY[sid] = activity

        # вопрос уже сохранён /api/message — не дублируем его в истории
        if not data.get("saved"):
            d["messages"].append({"role": "user", "content": text,
                                  "attachments": attachments})
            if d["title"] in ("Новый чат", "") and len(d["messages"]) == 1:
                d["title"] = text[:48].replace("\n", " ")
        elif attachments:
            for m in reversed(d["messages"]):
                if m.get("role") == "user":
                    m["attachments"] = attachments
                    break

        # помечаем запрос выполняющимся: после обновления страницы его видно
        d["running"] = {"started": time.time()}
        sess_save(d)

        cfg = load_config()
        system = cfg["system"]
        folder = d.get("folder")
        if folder and folder.get("context"):
            system = (system + "\n\n" + folder["context"] +
                      "\n\nОтвечай с учётом этой папки, если вопрос про неё.")

        res = None
        try:
            res = ask(cfg, d["messages"], only, system_override=system,
                      activity=activity, attachments=attachments)
            if res["ok"]:
                d["messages"].append({"role": "assistant", "content": res["text"]})
            else:
                d["messages"].append({
                    "role": "assistant",
                    "content": failure_text(res),
                    "error": True,
                })
        finally:
            note(activity, "done", "готово" if (res and res.get("ok")) else "ответа нет")
            if d["messages"] and d["messages"][-1].get("role") == "assistant":
                d["messages"][-1]["activity"] = list(activity)
            d.pop("running", None)
            if sess_path(sid).exists():
                sess_save(d)
        res["sessionID"] = sid
        res["title"] = d["title"]
        res["messages"] = d["messages"]
        res["activity"] = list(activity)
        return res


def main():
    ensure_config()
    cfg = load_config()
    port = int(cfg["port"])
    url = f"http://127.0.0.1:{port}/"
    app_window = bool(cfg.get("app_window", True))
    headless = "--no-browser" in sys.argv

    # если уже запущено — просто открыть окно и выйти
    try:
        with request.urlopen(url + "api/ping", timeout=1.5) as r:
            if r.status == 200:
                if not headless:
                    open_window(url, app_window)
                print("Уже запущено — открыл окно.")
                return
    except Exception:
        pass

    ready = chain(cfg)
    print(f"Моделей в цепочке: {len(ready)}")
    for s in ready:
        print("  -", s["id"])
    print("\nПровайдеры с ключами:")
    for pid in PROVIDERS:
        print(f"  {'+' if is_ready(cfg, pid) else '-'} {pid}")
    if not ready:
        print("!! Нет доступных моделей — проверьте config.json")

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"\nОткрыто: {url}\nCtrl+C — остановить.\n")
    if not headless:
        threading.Timer(1.0, lambda: open_window(url, app_window)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("Остановлено.")


if __name__ == "__main__":
    main()
