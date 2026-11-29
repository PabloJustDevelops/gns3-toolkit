#!/usr/bin/env python3
"""MCP server para GNS3 2.2 (API REST v2) — local, sin secretos en el prompt.

Credenciales y rutas salen de ~/.config/GNS3/2.2/gns3_server.conf
(override por env: GNS3_URL, GNS3_USER, GNS3_PASSWORD).

Transporte: stdio. Uso: gns3-mcp  (o python -m gns3_mcp_server)
"""
from __future__ import annotations

import asyncio
import base64
import configparser
import fnmatch
import html
import importlib.util
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, Optional

import httpx
import websockets
from fastmcp import FastMCP

import gns3core as core

CONF = Path(os.path.expanduser("~/.config/GNS3/2.2/gns3_server.conf"))

mcp = FastMCP("gns3")


# ────────────────────────────── configuración ──────────────────────────────
_GNS3_CONF = "~/.config/GNS3/2.2/gns3_server.conf"
_HINT_CONF = (f"arranca el servidor GNS3 o revisa host/port en {_GNS3_CONF}; "
              "GNS3_URL lo sobrescribe")
_HINT_AUTH = (f"revisa user/password en {_GNS3_CONF} "
              "(o GNS3_USER/GNS3_PASSWORD)")
_HINT_PROJECT = ("usa gns3_projects(action='list') para ver los nombres exactos "
                 "o pasa project_id")

# La firma del fichero y del entorno decide si vale la lectura memoizada.
_conf_cache: Optional[tuple[tuple, dict[str, str]]] = None


def _conf_signature() -> tuple:
    try:
        st = CONF.stat()
        file_signature: tuple = (st.st_mtime_ns, st.st_size)
    except OSError:
        file_signature = (None, None)
    return (str(CONF), *file_signature, os.environ.get("GNS3_URL"),
            os.environ.get("GNS3_USER"), os.environ.get("GNS3_PASSWORD"))


def _conf() -> dict[str, str]:
    """Config memoizada por firma del fichero y del entorno; devuelve una copia."""
    global _conf_cache
    signature = _conf_signature()
    if _conf_cache is not None and _conf_cache[0] == signature:
        return dict(_conf_cache[1])
    data = _conf_uncached()
    _conf_cache = (signature, data)
    return dict(data)


def _conf_uncached() -> dict[str, str]:
    # Sin interpolación: una contraseña con `%` debe leerse literal, no reventar.
    cfg = configparser.ConfigParser(interpolation=None)
    data = {"host": "127.0.0.1", "port": "3080", "user": "admin", "password": ""}
    if CONF.exists():
        cfg.read(CONF)
        sec = cfg["Server"] if cfg.has_section("Server") else {}
        for k in ("host", "port", "user", "password"):
            if sec.get(k):
                data[k] = sec[k]
        data["images_path"] = sec.get("images_path", "")
        data["projects_path"] = sec.get("projects_path", "")
        data["appliances_path"] = sec.get("appliances_path", "")
        data["configs_path"] = sec.get("configs_path", "")
        data["ubridge_path"] = sec.get("ubridge_path", "")
    host = data["host"]
    if host in ("localhost", "0.0.0.0"):
        host = "127.0.0.1"
    data["url"] = os.environ.get("GNS3_URL", f"http://{host}:{data['port']}")
    data["user"] = os.environ.get("GNS3_USER", data["user"])
    data["password"] = os.environ.get("GNS3_PASSWORD", data["password"])
    return data


# Un cliente httpx por (url, credenciales) reutiliza la conexión TCP entre lecturas.
_http_clients: dict[tuple[str, tuple[str, str]], Any] = {}
_http_client_lock = threading.Lock()


def _http_client(origin: str, auth: tuple[str, str]):
    """Cliente con keep-alive para lecturas GET; se crea una vez por origen."""
    key = (origin, auth)
    client = _http_clients.get(key)
    if client is None:
        with _http_client_lock:
            client = _http_clients.get(key)
            if client is None:
                client = httpx.Client(
                    auth=auth, headers={"Content-Type": "application/json"})
                _http_clients[key] = client
    return client


def _drop_http_client(origin: str, auth: tuple[str, str], client) -> None:
    """Saca del pool un cliente con la conexión muerta antes de reintentar.

    No se cierra el cliente prestado: otros hilos pueden tener la referencia y estar
    usándola; cerrarlo sin sincronizar rompería sus peticiones. Solo se retira del pool
    bajo el lock; el reintento usa un cliente nuevo.
    """
    with _http_client_lock:
        if _http_clients.get((origin, auth)) is client:
            _http_clients.pop((origin, auth), None)


def _api_get(c: dict[str, str], url: str, auth: tuple[str, str], timeout: float):
    """GET reutilizando conexión; una conexión muerta del pool se reintenta una vez."""
    origin = c["url"]
    client = _http_client(origin, auth)
    try:
        return client.request("GET", url, timeout=timeout)
    except (httpx.RemoteProtocolError, httpx.ConnectError,
            httpx.ReadError, httpx.WriteError):
        _drop_http_client(origin, auth, client)
        return _http_client(origin, auth).request("GET", url, timeout=timeout)


def _api(method: str, path: str, body: Any = None, timeout: float = 60.0, raw: bool = False):
    c = _conf()
    url = c["url"] + path
    auth = (c["user"], c["password"])
    try:
        if method.upper() == "GET":
            r = _api_get(c, url, auth, timeout)
        else:
            r = httpx.request(
                method,
                url,
                json=body,
                auth=auth,
                timeout=timeout,
                headers={"Content-Type": "application/json"},
            )
    except httpx.HTTPError as e:
        return {"error": "no se pudo conectar con el servidor GNS3", "url": url,
                "detail": str(e), "hint": _HINT_CONF}

    if r.status_code >= 400:
        return {"error": f"HTTP {r.status_code}", "path": path, "detail": r.text[:1500]}
    if raw:
        return r.content
    if not r.content:
        return None
    try:
        return r.json()
    except json.JSONDecodeError:
        return {"body": r.text[:2000]}


def _server_up() -> tuple[bool, Any]:
    info = _api("GET", "/v2/version", timeout=5)
    if isinstance(info, dict) and info.get("error"):
        return False, info
    return True, info


def _err_msg(status: int, body: Any, what: str) -> dict:
    """Error de la API con el mensaje interno, no con el volcado de schema anidado."""
    msg = body.get("message") if isinstance(body, dict) else body
    if isinstance(msg, str) and "JSON schema error" in msg:
        tail = re.search(r"\}'\s*:\s*(.+)$", msg, re.S)
        if tail:
            msg = tail.group(1)
        else:
            m = re.search(r'"message"\s*:\s*"([^"]+)"', msg[msg.find("{"):])
            if m:
                msg = m.group(1)
            else:
                m = re.search(r"['\"]([^'\"]+)['\"]\]", msg[msg.find("{"):])
                if m:
                    msg = m.group(1)
    if msg is None:
        msg = "sin detalle"
    out = {"error": f"{what} falló: [{status}] {str(msg)[:400]}"}
    if status in (401, 403):
        out["hint"] = _HINT_AUTH
    elif status == 404:
        out["hint"] = ("comprueba el id/nombre con una tool de listado (p. ej. "
                       "gns3_projects, gns3_nodes o gns3_links)")
    return out


def _api_error(status: int, body: Any, what: str) -> dict:
    """Error de compute con status explícito y sin sustituir su mensaje por contenido inventado."""
    msg = body.get("message") if isinstance(body, dict) else body
    if isinstance(msg, bytes):
        msg = msg.decode(errors="replace")
    out = {"error": f"{what} falló: [{status}] {str(msg)[:4000] if msg is not None else 'sin detalle'}",
           "status": status}
    if status in (401, 403):
        out["hint"] = _HINT_AUTH
    return out


def _unknown_action(action: str, valid: list[str], what: str = "acción") -> dict:
    """Error uniforme de acción inválida: dice cuáles valen y cómo usarlas."""
    return {"error": f"{what} desconocida: {action}", "valid": valid,
            "hint": "usa una de: " + ", ".join(valid)}


def _unexpected_keys(body: Any) -> list[str]:
    """Claves que el schema de la API rechazó (`Additional properties ... were unexpected`)."""
    msg = body.get("message") if isinstance(body, dict) else body
    if not isinstance(msg, str):
        return []
    m = re.search(r"\(([^)]*)\) were unexpected", msg)
    return re.findall(r"'([^']+)'", m.group(1)) if m else []


def _verified_list(client, path: str, items: list[dict], what: str) -> tuple[list[dict], Optional[dict]]:
    """Distinguue una lista vacía real de un fallo que el wrapper del núcleo convirtió en []."""
    if items:
        return items, None
    try:
        st, body = client.get(path)
    except ConnectionError as e:
        return [], {"error": str(e)}
    if st == 200 and isinstance(body, list):
        return body, None
    return [], _err_msg(st, body, what)


# ────────────────────────────── helpers ──────────────────────────────
def _projects() -> list[dict]:
    return _api("GET", "/v2/projects") or []


def _resolve_project(project_id: Optional[str], name: Optional[str] = None) -> tuple[Optional[str], Optional[dict]]:
    projs = _projects()
    if not isinstance(projs, list):
        return None, None
    if project_id:
        return project_id, next((p for p in projs if p["project_id"] == project_id), None)
    if name:
        for p in projs:
            if p["name"].lower() == name.lower():
                return p["project_id"], p
        return None, None
    opened = [p for p in projs if p.get("status") == "opened"]
    if len(opened) == 1:
        return opened[0]["project_id"], opened[0]
    if len(projs) == 1:
        return projs[0]["project_id"], projs[0]
    return None, None


def _nodes(project_id: str) -> list[dict]:
    res = _api("GET", f"/v2/projects/{project_id}/nodes")
    return res if isinstance(res, list) else []


def _project_missing(project_id: Optional[str] = None,
                     project_name: Optional[str] = None) -> dict:
    """Proyecto inexistente: nombres reales y la tool para listarlos."""
    projs = _projects()
    if not isinstance(projs, list):
        detail = projs.get("error") if isinstance(projs, dict) else None
        return {"error": detail or "no se pudieron listar los proyectos",
                "hint": _HINT_CONF}
    out: dict = {"error": "proyecto no encontrado", "project_id": project_id,
                 "project_name": project_name, "hint": _HINT_PROJECT}
    available = sorted(str(p["name"]) for p in projs if p.get("name"))
    if available:
        out["available"] = available
    return out


def _ensure_open(project_id: str) -> Optional[dict]:
    """Abre el proyecto si está cerrado (GNS3 responde 403 'project is not opened' si no)."""
    info = _api("GET", f"/v2/projects/{project_id}")
    if not isinstance(info, dict) or info.get("error"):
        return info if isinstance(info, dict) else None
    if info.get("status") in ("opened", "closed", None):
        if info.get("status") == "opened":
            return None
        res = _api("POST", f"/v2/projects/{project_id}/open", timeout=300)
        if isinstance(res, dict) and res.get("error"):
            return res
        return None
    return None


def _match_nodes(nodes: list[dict], pattern: Optional[str]) -> list[dict]:
    if not pattern:
        return []
    if pattern in ("*", "all"):
        return nodes
    if "," in pattern or pattern.strip().startswith("["):
        pats = [p.strip() for p in pattern.strip("[]").replace(",", " ").split()] or [pattern]
    else:
        pats = [pattern]
    out = []
    for n in nodes:
        for pat in pats:
            if n["name"].lower() == pat.lower() or fnmatch.fnmatch(n["name"].lower(), pat.lower()):
                out.append(n)
                break
        else:
            if n.get("node_id") == pattern:
                out.append(n)
    return out


def _node_summary(n: dict) -> dict:
    return {
        "name": n.get("name"),
        "node_id": n.get("node_id"),
        "type": n.get("node_type"),
        "status": n.get("status"),
        "console": n.get("console"),
        "ports": [p.get("name") for p in (n.get("ports") or [])],
    }


def _mcp_templates(client) -> list[dict]:
    """Plantillas del servidor; un fallo HTTP no es «no hay plantillas»."""
    tpls = client.json_or_die("/v2/templates", "plantillas")
    if not isinstance(tpls, list):
        raise RuntimeError(f"plantillas: respuesta no válida ({type(tpls).__name__})")
    return tpls


def _resolve_template(client, template_id: Optional[str] = None,
                      name: Optional[str] = None) -> tuple[Optional[dict], Optional[dict]]:
    """Plantilla por id (admite prefijo) o nombre (exacto, luego parcial único)."""
    tpls = _mcp_templates(client)
    names = [t.get("name") for t in tpls]
    if not tpls:
        return None, {"error": "el servidor no tiene plantillas"}
    if template_id:
        hit = next((t for t in tpls if t["template_id"] == template_id), None) or next(
            (t for t in tpls if str(t["template_id"]).startswith(template_id)), None)
        if hit:
            return hit, None
        return None, {"error": f"plantilla no encontrada: {template_id}", "available": names}
    if not name:
        return None, {"error": "indica name o template_id"}
    low = name.lower()
    hits = [t for t in tpls if str(t.get("name", "")).lower() == low]
    if not hits:
        hits = [t for t in tpls if low in str(t.get("name", "")).lower()
                or str(t.get("template_id", "")).startswith(name)]
    if len(hits) == 1:
        return hits[0], None
    if not hits:
        return None, {"error": f"plantilla no encontrada: {name}", "available": names}
    return None, {"error": f"'{name}' es ambiguo", "candidates": [t.get("name") for t in hits]}


def _endpoint_error(node: dict, adapter: int, port: int, side: str = "") -> Optional[dict]:
    """Explica un extremo imposible antes de que GNS3 devuelva un 404 opaco."""
    name, ntype = node.get("name"), node.get("node_type")
    ports = node.get("ports") or []
    prefix = f"{side}_" if side else ""
    if ntype == "ethernet_switch":
        max_port = max((p.get("port_number", 0) for p in ports), default=7)
        if adapter != 0:
            return {"error": f"{name} es un ethernet_switch: sus {max_port + 1} puertos viven todos "
                             f"en el adapter 0. Con {prefix}adapter={adapter}, {prefix}port={port} GNS3 "
                             f"respondería 'Port {adapter}/{port} for {name} not found'. Usa "
                             f"{prefix}adapter=0 y {prefix}port=N (0-{max_port})."}
        if not 0 <= port <= max_port:
            return {"error": f"{name} no tiene el puerto {port} en el adapter 0 (rango 0-{max_port})",
                    "ports": [f"0/{p.get('port_number')}" for p in ports]
                    or [f"0/{i}" for i in range(max_port + 1)]}
        return None
    if ports:
        valid = {(p.get("adapter_number", 0), p.get("port_number", 0)) for p in ports}
        if (adapter, port) not in valid:
            return {"error": f"{name} no tiene el puerto {adapter}/{port}",
                    "ports": [f"{a}/{p}" for a, p in sorted(valid)]}
    return None


# ────────────────────────────── tools ──────────────────────────────
@mcp.tool
def gns3_status() -> dict:
    """Estado del servidor GNS3 local: versión, computes y proyecto abierto. Úsala para
    confirmar que el servidor responde antes de cualquier otra tool. **Lectura**."""
    up, info = _server_up()
    if not up:
        return {"running": False, "detail": info}
    compute_error = None
    try:
        computes = _client().json_list_or_die("/v2/computes", "computes")
    except (ConnectionError, RuntimeError) as e:
        computes = []
        compute_error = str(e)
    projs = _projects()
    opened = [p["name"] for p in projs if p.get("status") == "opened"] if isinstance(projs, list) else []
    c = _conf()
    try:
        st_v1, version_v1 = _client().v1_version()
    except ConnectionError as e:
        version_v1 = {"error": str(e)}
    else:
        if st_v1 != 200:
            version_v1 = _api_error(st_v1, version_v1, "obtener versión v1")
    return {
        "running": True,
        "version": info.get("version") if isinstance(info, dict) else info,
        "version_v1": version_v1,
        "url": c["url"],
        "local": info.get("local") if isinstance(info, dict) else None,
        "computes": [{"id": x.get("compute_id"), "name": x.get("name"), "connected": x.get("connected")} for x in computes],
        "projects": len(projs) if isinstance(projs, list) else 0,
        "opened_projects": opened,
        "paths": {k: c.get(k) for k in ("images_path", "projects_path", "appliances_path", "configs_path", "ubridge_path")},
        **({"error": compute_error} if compute_error else {}),
    }


@mcp.tool
def gns3_projects(action: str = "list", name: Optional[str] = None, project_id: Optional[str] = None,
                  project_name: Optional[str] = None, new_name: Optional[str] = None) -> Any:
    """Proyectos: action=list|create|open|close|update|delete|info. Úsala para ver o
    cambiar proyectos; `list`/`info` leen y el resto escribe (`delete` es destructivo).
    **Mixta**: list e info leen; create/open/close/update/delete escriben.

    Identifica por project_id, name o project_name. `update` renombra con `new_name`.
    """
    action = action.lower()
    name = name or project_name
    if action == "list":
        projs = _projects()
        return [
            {"name": p["name"], "project_id": p["project_id"], "status": p["status"],
             "path": p.get("path"), "filename": p.get("filename")}
            for p in projs
        ] if isinstance(projs, list) else projs
    client = _client()
    if action == "create":
        if not name:
            return {"error": "name es obligatorio para create"}
        path = os.path.join(_conf().get("projects_path") or os.path.expanduser("~/GNS3/projects"), name)
        try:
            st, res = client.post("/v2/projects", {"name": name, "path": path}, timeout=120)
        except ConnectionError as e:
            return {"error": str(e)}
        return res if st in (200, 201) else _err_msg(st, res, "crear proyecto")
    pid, proj = _resolve_project(project_id, name)
    if not pid:
        return _project_missing(project_id, name)
    if action == "open":
        try:
            st, res = client.post(f"/v2/projects/{pid}/open", timeout=180)
        except ConnectionError as e:
            return {"error": str(e)}
        if st not in (200, 201):
            return _err_msg(st, res, "abrir proyecto")
    elif action == "close":
        try:
            st, res = client.project_close(pid)
        except ConnectionError as e:
            return {"error": str(e)}
        if st not in (200, 201):
            return _err_msg(st, res, "cerrar proyecto")
    elif action == "update":
        if not new_name:
            return {"error": "update exige new_name"}
        try:
            st, res = client.put(f"/v2/projects/{pid}", {"name": new_name}, timeout=120)
        except ConnectionError as e:
            return {"error": str(e)}
        if st not in (200, 201):
            return _err_msg(st, res, "actualizar proyecto")
        return {"updated": True, "project_id": pid, "name": (res or {}).get("name", new_name)}
    elif action == "delete":
        try:
            st, res = client.project_delete(pid)
        except ConnectionError as e:
            return {"error": str(e)}
        out = {"deleted": st in (200, 204), "project_id": pid}
        if not out["deleted"]:
            out.update(_err_msg(st, res, "borrar proyecto"))
        return out
    elif action != "info":
        return _unknown_action(action, ["list", "create", "open", "close",
                                        "update", "delete", "info"])
    try:
        return client.project_get(pid)
    except (ConnectionError, RuntimeError) as e:
        return {"error": str(e)}


def _pfsense_module():
    """Carga pfSense sólo al usarlo para no frenar el arranque del MCP."""
    try:
        import pfsense
    except ImportError as e:
        raise RuntimeError("pfsense.py no está disponible en esta rama") from e
    return pfsense


def _capture_module(filename: str):
    """Carga un módulo opcional de capturas desde la raíz, una sola vez."""
    name = Path(filename).stem
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    path = Path(__file__).resolve().parent / filename
    if not path.is_file():
        raise RuntimeError(f"{filename} no está disponible en esta rama")
    module_spec = importlib.util.spec_from_file_location(name, path)
    if module_spec is None or module_spec.loader is None:
        raise RuntimeError(f"no se pudo cargar {filename}: {path}")
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[name] = module
    try:
        module_spec.loader.exec_module(module)
    except Exception as exc:
        sys.modules.pop(name, None)
        raise RuntimeError(f"no se pudo cargar {filename}: {exc}") from exc
    return module


_LABSPEC_MODULE_NAME = "_gns3_toolkit_labspec"


def _labspec_module():
    """Carga scripts/labspec.py una vez, sin añadir scripts/ al sys.path."""
    cached = sys.modules.get(_LABSPEC_MODULE_NAME)
    if cached is not None:
        return cached
    path = Path(__file__).resolve().parent / "scripts" / "labspec.py"
    if not path.is_file():
        raise RuntimeError(f"no se encontró el módulo de laboratorio: {path}")
    module_spec = importlib.util.spec_from_file_location(_LABSPEC_MODULE_NAME, path)
    if module_spec is None or module_spec.loader is None:
        raise RuntimeError(f"no se pudo cargar el módulo de laboratorio: {path}")
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[_LABSPEC_MODULE_NAME] = module
    try:
        module_spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(_LABSPEC_MODULE_NAME, None)
        raise
    return module


def _lab_redact(text: Any) -> str:
    """Quita credenciales de errores y salidas sin alterar el resto del literal."""
    value = str(text)
    secrets: list[str] = []
    for key in ("GNS3_USER", "GNS3_PASSWORD", "PFSENSE_USER", "PFSENSE_PASSWORD"):
        secret = os.environ.get(key)
        if secret:
            secrets.append(secret)
    try:
        conf = _conf()
    except Exception:
        conf = {}
    for key in ("user", "password"):
        secret = str(conf.get(key) or "")
        if secret:
            secrets.append(secret)
    # Secretos más largos primero: una contraseña que contiene el usuario no deja residuo.
    for secret in sorted(set(secrets), key=len, reverse=True):
        value = value.replace(secret, "[redactado]")
    value = re.sub(r"(?i)\b(?:https?|wss?)://[^/@\s]+@",
                   lambda match: match.group(0).split("://", 1)[0] + "://", value)
    return re.sub(r"(?i)\bBasic\s+[A-Za-z0-9+/=]{8,}", "Basic [redactado]", value)


def _lab_redact_any(value: Any) -> Any:
    """Redacta credenciales también dentro de estructuras anidadas."""
    if isinstance(value, str):
        return _lab_redact(value)
    if isinstance(value, dict):
        return {key: _lab_redact_any(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_lab_redact_any(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_lab_redact_any(item) for item in value)
    return value


def _lab_error(action: str, error: Any, **extra) -> dict:
    detail = _lab_redact(str(error) or "error desconocido")
    return {"ok": False, "action": action, "error": detail, **extra}


def _lab_action_error(action: str, error: Optional[dict]) -> dict:
    extra = {key: _lab_redact_any(value)
             for key, value in (error or {}).items() if key != "error"}
    return _lab_error(action, (error or {}).get("error", "error desconocido"), **extra)


def _lab_resource_error(error: Any, **extra) -> dict:
    return {"error": _lab_redact(str(error) or "error desconocido"), **extra}


def _lab_normalize_spec(labspec, data: Any, source: str = "spec"):
    if not isinstance(data, dict):
        return None, {"error": f"{source}: la raíz debe ser un mapa"}
    try:
        errors = labspec.validar(data)
    except Exception as exc:
        return None, {"error": _lab_redact(str(exc) or type(exc).__name__)}
    if errors:
        detail = "; ".join(str(error) for error in errors)
        return None, {"error": f"{source}: spec inválida: {detail}", "errors": errors}
    try:
        return labspec.normalizar(data), None
    except Exception as exc:
        return None, {"error": _lab_redact(str(exc) or type(exc).__name__)}


def _lab_desired_spec(labspec):
    route = os.environ.get("GNS3_LAB_SPEC")
    if not route or not route.strip():
        return None, {"error": "GNS3_LAB_SPEC no está definida",
                      "hint": "define GNS3_LAB_SPEC"}
    try:
        exists = Path(route).expanduser().is_file()
    except OSError:
        exists = False
    if not exists:
        return None, {"error": f"GNS3_LAB_SPEC no existe: {route}",
                      "hint": "define GNS3_LAB_SPEC"}
    return _lab_spec_from_input(labspec, route)


def _lab_spec_from_input(labspec, value: Optional[str | dict]):
    if value is None:
        return _lab_desired_spec(labspec)
    if isinstance(value, dict):
        return _lab_normalize_spec(labspec, value)
    if not isinstance(value, str) or not value.strip():
        return None, {"error": "spec debe ser una ruta YAML o un dict"}
    try:
        data = labspec.leer(value)
    except Exception as exc:
        return None, {"error": _lab_redact(str(exc) or type(exc).__name__)}
    return _lab_normalize_spec(labspec, data, value)


def _lab_topology_from_input(value: str | dict) -> tuple[Optional[dict], Optional[dict]]:
    if isinstance(value, dict):
        return value, None
    if not isinstance(value, str) or not value.strip():
        return None, {"error": "topology debe ser un dict o una ruta JSON"}
    try:
        path = Path(value).expanduser()
        if not path.is_file():
            return None, {"error": f"no existe el fichero de topología: {value}"}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, {"error": _lab_redact(str(exc) or type(exc).__name__)}
    if not isinstance(data, dict):
        return None, {"error": f"{value}: la topología JSON debe ser un objeto"}
    return data, None


def _lab_project_name(topology: dict, fallback: Optional[str] = None) -> Optional[str]:
    project = topology.get("project")
    if isinstance(project, dict):
        project = project.get("name") or project.get("project_id")
    if isinstance(project, str) and project.strip():
        return project
    return fallback


def _lab_export(labspec, topology: dict,
                project: str) -> tuple[Optional[dict], Optional[dict]]:
    """Adapta el resumen público del resource y delega la exportación en labspec."""
    exporter = getattr(labspec, "export", None)
    if not callable(exporter):
        return None, {"error": "scripts/labspec.py no proporciona export; falta integrar dclcore"}
    prepared = dict(topology)
    nodes = prepared.get("nodes")
    if isinstance(nodes, list):
        mapped = []
        for node in nodes:
            if (isinstance(node, dict) and not node.get("node_type")
                    and not node.get("template") and node.get("type")):
                node = {**node, "node_type": node["type"]}
            mapped.append(node)
        prepared["nodes"] = mapped
    try:
        exported = exporter(prepared, project)
    except Exception as exc:
        return None, {"error": _lab_redact(str(exc) or type(exc).__name__)}
    if not isinstance(exported, dict):
        return None, {"error": "labspec.export no devolvió un dict"}
    return exported, None


def _lab_empty_actual(labspec, project: str) -> tuple[Optional[dict], Optional[dict]]:
    """Actual vacío interno: valida todo con labspec salvo la lista de nodos."""
    candidate = {"version": getattr(labspec, "VERSION", 1), "project": project,
                 "nodes": [], "links": [], "expect": {}}
    try:
        errors = [str(error) for error in labspec.validar(candidate)
                  if not str(error).startswith("nodes:")]
    except Exception as exc:
        return None, {"error": _lab_redact(str(exc) or type(exc).__name__)}
    if errors:
        return None, {"error": "topología vacía inválida: " + "; ".join(errors),
                      "errors": errors}
    try:
        return labspec.normalizar(candidate), None
    except Exception as exc:
        return None, {"error": _lab_redact(str(exc) or type(exc).__name__)}


def _lab_topology_to_spec(labspec, topology: dict,
                          project: Optional[str] = None) -> tuple[Optional[dict], Optional[dict]]:
    """Convierte topología cruda con labspec.export; acepta también una spec normalizada."""
    project_name = _lab_project_name(topology, project)
    if not project_name:
        return None, {"error": "la topología no declara project"}
    nodes = topology.get("nodes")
    links = topology.get("links")
    if not nodes and not links:
        return _lab_empty_actual(labspec, project_name)
    raw = False
    if isinstance(nodes, list):
        raw = any(isinstance(node, dict) and
                  any(key in node for key in ("node_type", "type", "properties"))
                  for node in nodes)
    if isinstance(links, list):
        raw = raw or any(isinstance(link, dict) and "ends" in link for link in links)
    if not raw:
        return _lab_normalize_spec(labspec, topology, "topology")
    return _lab_export(labspec, topology, project_name)


def _lab_plan(labspec, desired: dict, actual: dict,
              server: Optional[str]) -> tuple[Optional[list[list[str]]], Optional[dict]]:
    planner = getattr(labspec, "plan", None)
    try:
        if callable(planner):
            return planner(desired, actual, server), None
        if actual:
            return None, {"error": "scripts/labspec.py no proporciona plan; falta integrar dclcore"}
        return labspec.ordenes(desired), None
    except Exception as exc:
        return None, {"error": _lab_redact(str(exc) or type(exc).__name__)}


def _lab_readable_plan(labspec, commands: list[list[str]], server: Optional[str]) -> list[str]:
    try:
        show = getattr(labspec, "_mostrar")
        return [_lab_redact(show(command, server)) for command in commands]
    except Exception as exc:
        raise RuntimeError(_lab_redact(str(exc) or type(exc).__name__)) from exc


_lab_capture_lock = threading.Lock()


def _lab_capture_call(labspec, function, *args, **kwargs) -> tuple[int, str]:
    """Captura también stdout de la CLI para no romper el transporte stdio del MCP."""
    stdout = StringIO()
    stderr = StringIO()
    with _lab_capture_lock:
        original = getattr(labspec, "ejecutar", None)
        order_real = getattr(labspec, "_orden_real", None)
        capture_child = (callable(original) and callable(order_real)
                         and getattr(original, "__module__", None) == getattr(labspec, "__name__", None)
                         and getattr(original, "__name__", None) == "ejecutar")

        def captured_execute(argv, server=None):
            process = subprocess.run(order_real(argv, server), text=True,
                                     capture_output=True, check=False)
            stdout.write(process.stdout or "")
            stderr.write(process.stderr or "")
            return process.returncode

        if capture_child:
            labspec.ejecutar = captured_execute
        try:
            with redirect_stdout(stdout), redirect_stderr(stderr):
                exit_code = function(*args, **kwargs)
        finally:
            if capture_child:
                labspec.ejecutar = original
    return int(exit_code), _lab_redact(stdout.getvalue() + stderr.getvalue())


def _pfsense_node(project_id: Optional[str], project_name: Optional[str],
                  node: Optional[str]) -> tuple[Optional[dict], Optional[dict], dict]:
    """Localiza un único pfSense sin abrir el proyecto ni usar SSH.

    Si el nombre no coincide, busca el disco ``hda_disk_image``: en los labs de
    examen los cortafuegos se llaman PF1/PFS2 pero usan imágenes pfSense-*.qcow2.
    """
    pid, _ = _resolve_project(project_id, project_name)
    if not pid:
        return None, _project_missing(project_id, project_name), {}
    nodes = _nodes(pid)
    if node:
        matches = _match_nodes(nodes, node)
    else:
        matches = [n for n in nodes if "pfsense" in str(n.get("name", "")).casefold()]
    info: dict = {}
    if not matches and not node:
        by_disk = [n for n in nodes
                   if "pfsense" in str((n.get("properties") or {})
                                       .get("hda_disk_image") or "").casefold()]
        if by_disk:
            candidatos = sorted(by_disk, key=lambda n: str(n.get("name", "")).casefold())
            nombres = [str(n.get("name", "")) for n in candidatos]
            info = {"node": nombres[0], "matched_by": "hda_disk_image"}
            if len(candidatos) > 1:
                info["note"] = (f"varios nodos con disco pfSense ({', '.join(nombres)}); "
                                f"se elige {nombres[0]} por orden de nombre")
            matches = candidatos[:1]
    if not matches:
        return None, {"error": "no se encontró el nodo pfSense",
                      "available": [n.get("name") for n in nodes]}, info
    if len(matches) > 1:
        return None, {"error": "hay varios nodos pfSense; indica node",
                      "candidates": [n.get("name") for n in matches]}, info
    return matches[0], None, info


def gns3_pfsense(action: str = "status", project_id: Optional[str] = None,
                 project_name: Optional[str] = None, node: Optional[str] = None,
                 **kwargs) -> Any:
    """Opera pfSense por SSH; ``detect`` sólo lee el nodo GNS3.

    Las acciones SSH leen ``PFSENSE_PASSWORD`` del entorno; ``PFSENSE_USER`` es
    opcional. Para ``rule``, ``rule_action`` corresponde al parámetro ``action`` de pfSense.
    """
    action = action.lower()
    valid = {"status", "config", "assign", "ip", "dhcp", "rule", "nat", "ssh", "detect"}
    if action not in valid:
        return {"ok": False, "data": None,
                **_unknown_action(action, sorted(valid))}
    if action != "detect" and not os.environ.get("PFSENSE_PASSWORD"):
        return {"ok": False, "data": None,
                "error": "falta la variable de entorno PFSENSE_PASSWORD"}

    try:
        pf = _pfsense_module()
    except RuntimeError as e:
        return {"ok": False, "data": None, "error": str(e)}

    if action == "detect":
        target, error, match_info = _pfsense_node(project_id, project_name, node)
        if error:
            return error
        try:
            detected = pf.detect_ifnames(target)
        except Exception as e:
            return {"error": str(e) or type(e).__name__}
        adapter_type = (target.get("properties") or {}).get("adapter_type")
        return {**detected, "adapter_type": adapter_type, **match_info}

    methods = {
        "status": "status",
        "config": "get_config",
        "assign": "assign",
        "ip": "set_ip",
        "dhcp": "dhcp",
        "rule": "rule",
        "nat": "nat",
        "ssh": "enable_ssh",
    }
    call_kwargs = dict(kwargs)
    if action == "rule" and "rule_action" in call_kwargs:
        call_kwargs["action"] = call_kwargs.pop("rule_action")
    try:
        client = pf.PfSense.from_env()
        data = getattr(client, methods[action])(**call_kwargs)
    except Exception as e:
        return {"ok": False, "data": None, "error": str(e) or type(e).__name__}
    failed = isinstance(data, dict) and data.get("ok") is False
    error = None
    if failed:
        error = data.get("error") or data.get("detail") or _literal(data)
    return {"ok": not failed, "data": data, "error": error}


@mcp.tool(name="gns3_pfsense")
def _gns3_pfsense_mcp(
    action: str = "status",
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
    node: Optional[str] = None,
    mapping: Optional[dict] = None,
    rule_action: Optional[str] = None,
    ifname: Optional[str] = None,
    ip: Optional[str] = None,
    mask: Optional[str] = None,
    gateway: Optional[str] = None,
    start: Optional[str] = None,
    end: Optional[str] = None,
    dns: Optional[str | list[str]] = None,
    proto: Optional[str] = None,
    src: Optional[str] = None,
    dst: Optional[str] = None,
    port: Optional[int] = None,
    target: Optional[str] = None,
) -> Any:
    """pfSense nativo: action=status|config|assign|ip|dhcp|rule|nat|ssh|detect. Úsala para
    operar un pfSense ya instalado sin VNC: `detect` es lectura y el resto escribe por SSH.
    **Mixta**: detect lee el nodo GNS3; las demás cambian la configuración por SSH.

    ``detect`` localiza el nodo pfSense y deduce interfaces desde su adapter_type,
    sin SSH. Las demás acciones delegan en ``pfsense.PfSense.from_env()`` y exigen
    ``PFSENSE_PASSWORD``; ``PFSENSE_USER`` es opcional. En ``rule``, ``rule_action``
    es pass/block.
    """
    kwargs = {key: value for key, value in {
        "mapping": mapping,
        "rule_action": rule_action,
        "ifname": ifname,
        "ip": ip,
        "mask": mask,
        "gateway": gateway,
        "start": start,
        "end": end,
        "dns": dns,
        "proto": proto,
        "src": src,
        "dst": dst,
        "port": port,
        "target": target,
    }.items() if value is not None}
    return gns3_pfsense(action=action, project_id=project_id,
                        project_name=project_name, node=node, **kwargs)


def _capture_spec_data(value: Optional[str | dict]) -> tuple[Optional[dict], Optional[dict]]:
    """Lee una spec explícita o la ruta de GNS3_LAB_SPEC sin validar el lab entero."""
    if isinstance(value, dict):
        return value, None
    if value is None:
        route = os.environ.get("GNS3_LAB_SPEC")
        if not route or not route.strip():
            return None, {"error": "GNS3_LAB_SPEC no está definida",
                          "hint": "define GNS3_LAB_SPEC"}
    elif isinstance(value, str) and value.strip():
        route = value
    else:
        return None, {"error": "spec debe ser una ruta YAML o un dict"}
    try:
        return _labspec_module().leer(str(Path(route).expanduser())), None
    except Exception as exc:
        return None, {"error": _lab_redact(str(exc) or type(exc).__name__)}


def _capture_webui_fallback(reason: Any) -> dict:
    detail = _lab_redact(str(reason) or "WebUI no disponible")
    return {"ok": False, "action": "webui", "error": detail,
            "reason": detail, "fallback": "consola"}


_CAPTURE_ERROR_FIELDS = {"error", "reason", "detail", "message", "stderr", "warnings"}
_CAPTURE_SECRET_FIELDS = {"user", "username", "password", "passwd", "secret",
                          "token", "authorization"}


def _capture_redact_result(value: Any, field: Optional[str] = None) -> Any:
    """Redacta errores y credenciales sin alterar rutas ni otros datos de captura."""
    if field in _CAPTURE_SECRET_FIELDS:
        return "[redactado]" if value not in (None, "") else value
    if field in _CAPTURE_ERROR_FIELDS:
        return _lab_redact_any(value)
    if isinstance(value, dict):
        return {key: _capture_redact_result(item, key) for key, item in value.items()}
    if isinstance(value, list):
        return [_capture_redact_result(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_capture_redact_result(item) for item in value)
    return value


@mcp.tool
def gns3_capturas(action: str = "phases", project: Optional[str] = None,
                  spec: Optional[str | dict | list[dict]] = None,
                  node: Optional[str] = None, outdir: Optional[str] = None,
                  phase: Optional[str] = None) -> dict:
    """Capturas de fase y WebUI como evidencia: Úsala para leer fases, capturar HMP,
    fotografiar la WebUI en modo lectura o escribir `indice.md`; no configura el lab.
    **Mixta**: phases lee; console/webui/index escriben imágenes o el índice en `outdir`.

    ``spec`` admite un dict, una ruta YAML o, para index, una lista de entradas. Si se
    omite en phases, se usa ``GNS3_LAB_SPEC``. La WebUI toma ``PFSENSE_HOST``,
    ``PFSENSE_USER`` y ``PFSENSE_PASSWORD`` del entorno; si no está disponible devuelve
    ``reason`` y ``fallback='consola'``. La consola usa el monitor HMP, nunca VNC.
    """
    action = str(action).lower()
    valid = ["phases", "console", "webui", "index"]
    if action not in valid:
        result = _unknown_action(action, valid)
        result["hint"] = "usa gns3_capturas(action='phases|console|webui|index')"
        return result

    if action == "phases":
        try:
            captures = _capture_module("captures.py")
        except Exception as exc:
            return _lab_error(action, exc)
        data, error = _capture_spec_data(spec)
        if error:
            return {"ok": False, "action": action, **_lab_redact_any(error)}
        try:
            phases = captures.phases_from_spec(data)
        except Exception as exc:
            return _lab_error(action, exc)
        return {"ok": True, "action": action, "phases": _capture_redact_result(phases)}

    if action == "console":
        missing = [name for name, value in (("node", node), ("phase", phase),
                                            ("outdir", outdir)) if not value]
        if missing:
            return _lab_error(action, "console exige " + ", ".join(missing))
        try:
            captures = _capture_module("captures.py")
        except Exception as exc:
            return _lab_error(action, exc)
        try:
            client = _client()
            proj = client.resolve_project(project)
            target = client.find_node(proj["project_id"], node)
        except SystemExit as exc:
            return _lab_error(action, exc)
        except (ConnectionError, RuntimeError, OSError) as exc:
            return _lab_error(action, exc)
        if target.get("node_type") != "qemu":
            return _lab_error(action, f"{target.get('name') or node} no es un nodo QEMU")
        disk = (target.get("properties") or {}).get("hda_disk_image")
        try:
            monitor = core.QemuMonitor.for_node(node_id=target["node_id"], disk=disk)
        except (RuntimeError, OSError) as exc:
            return _lab_error(action, exc, node=target.get("name") or node)
        try:
            result = captures.capture_phase(monitor, phase, outdir, node=node)
        except Exception as exc:
            return _lab_error(action, exc, node=target.get("name") or node)
        finally:
            try:
                monitor.close()
            except OSError:
                pass
        if not isinstance(result, dict):
            result = {"data": result}
        return {**_capture_redact_result(result), "action": action}

    if action == "webui":
        if not outdir:
            return _lab_error(action, "webui exige outdir")
        try:
            webui = _capture_module("webui_capture.py")
        except Exception as exc:
            return _capture_webui_fallback(exc)
        if not os.environ.get("PFSENSE_PASSWORD"):
            return _capture_webui_fallback("falta la variable de entorno PFSENSE_PASSWORD")
        try:
            client = webui.WebUICapture.from_env(outdir)
            available, reason = client.available()
            if not available:
                return _capture_webui_fallback(reason)
            result = client.capture()
        except Exception as exc:
            return _capture_webui_fallback(exc)
        if not isinstance(result, dict):
            result = {"data": result}
        else:
            result = dict(result)
            if result.get("ok") is False:
                result.setdefault("fallback", "consola")
        return {**_capture_redact_result(result), "action": action}

    if not outdir:
        return _lab_error(action, "index exige outdir")
    try:
        captures = _capture_module("captures.py")
    except Exception as exc:
        return _lab_error(action, exc)
    entries = None
    if isinstance(spec, list):
        entries = spec
    elif isinstance(spec, dict) and isinstance(spec.get("entries"), list):
        entries = spec["entries"]
    elif spec is not None:
        return _lab_error(action, "spec para index debe ser una lista de entradas")
    if entries is None:
        path = Path(outdir).expanduser() / "indice.md"
        if path.is_file():
            return {"ok": True, "action": action, "path": str(path), "existing": True}
        return _lab_error(action, "index exige spec=[...] o un indice.md existente en outdir")
    try:
        path = captures.write_index(entries, outdir)
    except Exception as exc:
        return _lab_error(action, exc)
    return {"ok": True, "action": action, "path": str(path)}


@mcp.tool
def gns3_verify(component: str, project: Optional[str] = None,
                project_id: Optional[str] = None,
                project_name: Optional[str] = None,
                node: Optional[str] = None) -> dict:
    """Úsala para comprobar si qemu, pf o vpcs está listo antes de dar el laboratorio por bueno.
    **Lectura**: no abre proyectos, no arranca nodos y no escribe en pfSense.

    Devuelve ``{component, project, ok, checks, problems, warnings}``. Para ``qemu`` comprueba estado,
    ``adapter_type``, el puerto HMP en ``/proc`` y ``info status``; para ``pf`` deduce
    interfaces sin SSH, lee ``/conf/config.xml`` y valida secciones, reglas, NAT y DHCP;
    para ``vpcs`` abre la consola telnet y exige ``show ip`` con IP y gateway coherentes.
    """
    needle = project_id or project_name or project
    try:
        client = _client()
        return core.verify_component(client, needle, component, node=node)
    except (ConnectionError, RuntimeError) as e:
        return {"component": component, "project": needle or "", "ok": False,
                "checks": [], "problems": [str(e)], "warnings": []}


def _lab_actual_for_action(labspec, topology: Optional[str | dict],
                           project: Optional[str], desired_project: Optional[str] = None,
                           missing_ok: bool = False) -> tuple[Optional[dict], Optional[dict]]:
    if topology is not None:
        raw, error = _lab_topology_from_input(topology)
        if error:
            return None, error
        return _lab_topology_to_spec(labspec, raw, project)
    project_name = project or desired_project
    if not project_name:
        return None, {"error": "indica topology o project"}
    raw, error = _resource_project_topology_data(project_name, for_lab=True)
    if error:
        if missing_ok and error.get("code") == "project_not_found":
            return {}, None
        return None, error
    return _lab_topology_to_spec(labspec, raw, project_name)


def _gns3_lab_action(labspec, action: str, spec: Optional[str | dict],
                    topology: Optional[str | dict], project: Optional[str],
                    out: Optional[str], yes: bool, server: Optional[str]) -> dict:
    if action == "apply" and server is not None:
        return _lab_error(
            action,
            "gns3_lab apply solo opera en el servidor del MCP; "
            "usa gns3lab lab apply --server para otro",
        )
    if action == "export":
        if topology is None:
            if not project:
                return _lab_error(action, "export exige topology o project")
            raw, error = _resource_project_topology_data(project, for_lab=True)
            if error:
                return _lab_action_error(action, error)
        else:
            raw, error = _lab_topology_from_input(topology)
            if error:
                return _lab_action_error(action, error)
        project_name = _lab_project_name(raw, project)
        if not project_name:
            return _lab_error(action, "export exige project o una topología con project")
        exported, error = _lab_export(labspec, raw, project_name)
        if error:
            return _lab_action_error(action, error)
        result = {"ok": True, "action": action, "spec": exported}
        if out:
            path = Path(out).expanduser()
            if path.suffix.lower() == ".json":
                text = json.dumps(exported, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
            else:
                yaml = getattr(labspec, "yaml", None)
                if yaml is None:
                    return _lab_error(action, "labspec no puede escribir YAML")
                text = yaml.safe_dump(exported, sort_keys=False, allow_unicode=True)
            path.write_text(text, encoding="utf-8")
            result["path"] = str(path)
        return result

    desired, error = _lab_spec_from_input(labspec, spec)
    if error:
        return _lab_action_error(action, error)

    if action == "validate":
        return {"ok": True, "action": action, "spec": desired}

    if action == "plan":
        actual = {}
        if topology is not None:
            actual, error = _lab_actual_for_action(labspec, topology, project,
                                                   desired["project"])
            if error:
                return _lab_action_error(action, error)
        commands, error = _lab_plan(labspec, desired, actual, server)
        if error:
            return _lab_action_error(action, error)
        readable = _lab_readable_plan(labspec, commands, server)
        return {"ok": True, "action": action, "plan": readable, "argv": commands}

    if action == "diff":
        actual, error = _lab_actual_for_action(labspec, topology, project,
                                               desired["project"], missing_ok=True)
        if error:
            return _lab_action_error(action, error)
        differ = getattr(labspec, "diff", None)
        if not callable(differ):
            return _lab_error(action, "scripts/labspec.py no proporciona diff; falta integrar dclcore")
        difference = differ(desired, actual)
        if not isinstance(difference, dict):
            return _lab_error(action, "labspec.diff no devolvió un dict")
        commands, error = _lab_plan(labspec, desired, actual, server)
        if error:
            return _lab_action_error(action, error)
        readable = _lab_readable_plan(labspec, commands, server)
        return {**difference, "ok": True, "action": action, "plan": readable}

    if action == "apply":
        if yes is not True:
            actual = {}
            if topology is not None:
                actual, error = _lab_actual_for_action(labspec, topology, project,
                                                       desired["project"])
                if error:
                    return _lab_action_error(action, error)
            commands, error = _lab_plan(labspec, desired, actual, server)
            if error:
                return _lab_action_error(action, error)
            readable = _lab_readable_plan(labspec, commands, server)
            return _lab_error(
                action,
                "apply escribe en GNS3: repite con yes=True (no se ha ejecutado nada)",
                plan=readable, argv=commands, exit_code=2)
        actual, error = _lab_actual_for_action(labspec, topology, project,
                                               desired["project"], missing_ok=True)
        if error:
            return _lab_action_error(action, error)
        commands, error = _lab_plan(labspec, desired, actual, server)
        if error:
            return _lab_action_error(action, error)
        readable = _lab_readable_plan(labspec, commands, server)
        apply_function = getattr(labspec, "aplicar_deseado", None)
        if callable(apply_function):
            exit_code, output = _lab_capture_call(
                labspec, apply_function, desired, actual, server, True)
        else:
            apply_function = getattr(labspec, "aplicar", None)
            if not callable(apply_function):
                return _lab_error(action, "scripts/labspec.py no proporciona aplicar_deseado")
            exit_code, output = _lab_capture_call(
                labspec, apply_function, desired, server, True)
        result = {"ok": exit_code == 0, "action": action, "exit_code": exit_code,
                  "output": output, "plan": readable, "argv": commands}
        if exit_code != 0:
            last_line = next((line for line in reversed(output.splitlines()) if line.strip()), "")
            result["error"] = last_line or f"apply terminó con exit {exit_code}"
        return result

    verifier = getattr(labspec, "verificar", None)
    if not callable(verifier):
        return _lab_error(action, "scripts/labspec.py no proporciona verificar")
    exit_code, output = _lab_capture_call(labspec, verifier, desired, server)
    result = {"ok": exit_code == 0, "action": action, "exit_code": exit_code,
              "output": output}
    if exit_code != 0:
        last_line = next((line for line in reversed(output.splitlines()) if line.strip()), "")
        result["error"] = last_line or f"verify terminó con exit {exit_code}"
    return result


@mcp.tool
def gns3_lab(action: str, spec: Optional[str | dict] = None,
             topology: Optional[str | dict] = None, project: Optional[str] = None,
             out: Optional[str] = None, yes: bool = False,
             server: Optional[str] = None) -> dict:
    """Úsala para operar una spec declarativa sin duplicar labspec. **Mixta**: lee o escribe según action.

    Acciones: validate, plan, diff, apply, export y verify. ``spec`` admite YAML o dict y,
    si se omite, usa ``GNS3_LAB_SPEC``. ``topology`` admite JSON o dict. ``apply`` exige
    ``yes=True``; sin él devuelve el plan y el código 2 sin escribir. No acepta ``server``:
    para otro servidor usa ``gns3lab lab apply --server``. export puede guardar el spec en
    ``out`` (YAML, o JSON si la extensión es .json).
    """
    normalized_action = str(action).lower()
    valid = ["validate", "plan", "diff", "apply", "export", "verify"]
    if normalized_action not in valid:
        return {"ok": False, "action": normalized_action,
                **_unknown_action(normalized_action, valid)}
    try:
        labspec = _labspec_module()
        return _gns3_lab_action(labspec, normalized_action, spec, topology,
                                project, out, yes, server)
    except Exception as exc:
        return _lab_error(normalized_action, str(exc) or type(exc).__name__)


@mcp.tool
def gns3_templates(kind: Optional[str] = None) -> Any:
    """Listado compacto de plantillas (qemu, docker, vpcs, iou, dynamips...). Úsala para
    ver qué puedes instanciar; para crear, editar o borrar usa `gns3_template`.
    **Lectura** (`GET /v2/templates`); `kind` filtra por `template_type`."""
    tpls = _api("GET", "/v2/templates")
    if not isinstance(tpls, list):
        return tpls
    out = []
    for t in tpls:
        if kind and t.get("template_type") != kind:
            continue
        out.append({
            "name": t.get("name"),
            "template_id": t.get("template_id"),
            "type": t.get("template_type"),
            "image": t.get("hda_disk_image") or t.get("image") or t.get("cdrom_image") or "",
            "adapters": t.get("adapters"),
            "ram": t.get("ram"),
        })
    return out


@mcp.tool
def gns3_template(
    action: str = "list",
    name: Optional[str] = None,
    template_id: Optional[str] = None,
    from_node: Optional[str] = None,
    node_type: Optional[str] = None,
    properties: Optional[dict] = None,
    console: Optional[int] = None,
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
    x: int = 0,
    y: int = 0,
    new_name: Optional[str] = None,
    filename: Optional[str] = None,
    content: Optional[str] = None,
    confirm: bool = False,
) -> Any:
    """Plantillas (action=list|create|update|delete|apply|duplicate|base-config): Úsala
    para crear, editar, duplicar o instanciar una plantilla; para un listado compacto
    usa `gns3_templates`. **Mixta**: list y base-config sin `content` leen;
    create/update/delete/apply/duplicate y base-config con `content` (confirm=True) escriben.

    list   — nombre, tipo y template_id de cada plantilla.
    create — desde un nodo existente (`from_node`, nombre o id, copia `node_type` y
             `properties`) o desde cero (`node_type` + `properties`). `name` es el nombre
             de la plantilla. Con `console` (puerto VNC) se fija **en la plantilla** y se
             verifica releyéndola: el `PUT` sobre un nodo ignora `console` y devuelve 200.
    update — por `name` o `template_id`; aplica `properties` (claves planas de la
             plantilla) y/o `console`, y verifica los valores releyendo la plantilla.
    delete — por `name` o `template_id`; devuelve `{"deleted": bool}`.
    apply  — instancia la plantilla (`name` o `template_id`) en un proyecto, en (`x`, `y`);
             delega en `gns3_node_edit(action="create", template=...)`.
    duplicate — duplica la plantilla; `new_name` nombra la copia.
    base-config — sin `filename`, lista las configuraciones base disponibles. Con
              `template_id`/`name` y `filename`, lee la configuración; con `content`
              la sobrescribe y exige `confirm=True`.
    """
    action = action.lower()
    client = _client()

    if action == "list":
        tpls = _api("GET", "/v2/templates")
        if not isinstance(tpls, list):
            return tpls
        return [{"name": t.get("name"), "type": t.get("template_type"),
                 "template_id": t.get("template_id")} for t in tpls]

    if action == "create":
        props: dict = {}
        if from_node:
            proj, err = _pid_or_error(client, project_id, project_name)
            if err:
                return err
            try:
                src = client.find_node(proj["project_id"], from_node)
                src = client.node_detail(proj["project_id"], src["node_id"])
            except SystemExit as e:
                return {"error": str(e)}
            node_type = src.get("node_type")
            props = dict(src.get("properties") or {})
            name = name or f"{src['name']}-tpl"
        else:
            if not (node_type and properties):
                return {"error": "create exige from_node, o node_type + properties"}
            props = dict(properties)
            name = name or f"{node_type}-{int(time.time()) % 10000}"
        # 2.2.61 rechaza `properties` anidado y los *_md5sum (los calcula el servidor):
        # el cuerpo de la plantilla va plano, y `console` sólo se puede fijar con un PUT.
        body: dict = {"name": name, "template_type": node_type, "compute_id": "local"}
        body.update({k: v for k, v in props.items() if not k.endswith("_md5sum")})
        for attempt in (1, 2):
            st, res = client.post("/v2/templates", body, timeout=120)
            if st in (200, 201):
                break
            bad = _unexpected_keys(res)
            if attempt == 1 and bad:
                for k in bad:
                    body.pop(k, None)
                continue
            return _err_msg(st, res, "crear plantilla")
        res = res if isinstance(res, dict) else {}
        tid = res.get("template_id")
        out = {"created": True, "name": res.get("name", name), "template_id": tid,
               "type": res.get("template_type", node_type), "console": res.get("console")}
        if console is not None and tid:
            # en el POST no se acepta; el PUT sobre la plantilla sí (sobre el nodo, no)
            st2, put_res = client.put(f"/v2/templates/{tid}", {"console": int(console)},
                                      timeout=60)
            st3, got = client.get(f"/v2/templates/{tid}")
            real = got.get("console") if isinstance(got, dict) else None
            out["console"] = real
            out["console_verified"] = real == int(console)
            if not out["console_verified"]:
                detail = (_err_msg(st2, put_res, "fijar console")["error"] if st2 >= 400
                          else _err_msg(st3, got, "releer plantilla")["error"])
                out["detail"] = (f"la plantilla no conserva console={console} "
                                 f"(quedó {real}): {detail}")
        return out

    if action == "update":
        tpl, err = _resolve_template(client, template_id, name)
        if err:
            return err
        body: dict = {k: v for k, v in (properties or {}).items() if not k.endswith("_md5sum")}
        if console is not None:
            body["console"] = int(console)
        if not body:
            return {"error": "update sin cambios: pasa properties o console"}
        st, res = client.template_update(tpl["template_id"], body)
        if st not in (200, 201):
            return _err_msg(st, res, "actualizar plantilla")
        st2, got = client.template_get(tpl["template_id"])
        if st2 != 200 or not isinstance(got, dict):
            return {"updated": True, "name": tpl.get("name"),
                    "template_id": tpl["template_id"], "applied": body,
                    "detail": _err_msg(st2, got, "releer plantilla")["error"]}
        return {"updated": True, "name": got.get("name", tpl.get("name")),
                "template_id": tpl["template_id"], "applied": body,
                "verified": {k: got.get(k) for k in body}}

    if action == "delete":
        tpl, err = _resolve_template(client, template_id, name)
        if err:
            return err
        try:
            st, res = client.template_delete(tpl["template_id"])
        except ConnectionError as e:
            return {"error": str(e)}
        ok = st in (200, 204)
        out = {"deleted": ok, "name": tpl.get("name"), "template_id": tpl["template_id"]}
        if not ok:
            out.update(_err_msg(st, res, "borrar plantilla"))
        return out

    if action == "apply":
        tpl, err = _resolve_template(client, template_id, name)
        if err:
            return err
        res = gns3_node_edit(action="create", project_id=project_id,
                             project_name=project_name, template=tpl["template_id"],
                             x=x, y=y)
        if isinstance(res, dict) and res.get("error"):
            return res
        return {"template": tpl.get("name"), "template_id": tpl["template_id"], "node": res}

    if action == "duplicate":
        tpl, err = _resolve_template(client, template_id, name)
        if err:
            return err
        try:
            st, res = client.template_duplicate(tpl["template_id"], new_name)
        except ConnectionError as e:
            return {"error": str(e)}
        return res if st in (200, 201) else _err_msg(st, res, "duplicar plantilla")

    if action == "base-config":
        if filename is None:
            try:
                st, res = client.template_base_configs()
            except ConnectionError as e:
                return {"error": str(e)}
            return res if st == 200 else _err_msg(st, res, "listar configuraciones base")
        if content is not None and not confirm:
            return {"error": "sobrescribir una configuración base exige confirm=True"}
        tpl, err = _resolve_template(client, template_id, name)
        if err:
            return err
        try:
            got = client.template_base_config(tpl["template_id"], filename, content)
        except ConnectionError as e:
            return {"error": str(e)}
        if content is None:
            if isinstance(got, dict) and got.get("error"):
                return got
            return {"template": tpl.get("name"), "filename": filename, "content": got}
        st, res = got
        if st not in (200, 201):
            return _err_msg(st, res, "escribir configuración base")
        return {"updated": True, "template": tpl.get("name"), "filename": filename}

    return _unknown_action(action, ["list", "create", "update", "delete", "apply",
                                    "duplicate", "base-config"])


@mcp.tool
def gns3_nodes(
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
    action: str = "list",
    node: Optional[str] = None,
    template: Optional[str] = None,
    x: int = 0,
    y: int = 0,
    symbol: Optional[str] = None,
) -> Any:
    """Nodos: action=list|add|start|stop|reload|suspend|delete. Úsala para listar o añadir
    nodos y para acciones masivas por patrón; para un solo nodo con estado verificado usa
    `gns3_node_action` y para propiedades o discos `gns3_node_edit`.
    **Mixta**: list lee; add/start/stop/reload/suspend/delete escriben.
    `node` acepta nombre, patrón (*, Router*, R[12]) o node_id; `template` es nombre o
    template_id. En add, `symbol` sobrescribe el símbolo de la plantilla."""
    pid, _ = _resolve_project(project_id, project_name)
    if not pid:
        return _project_missing(project_id, project_name)
    err = _ensure_open(pid)
    if err:
        return {"error": "no se pudo abrir el proyecto", "detail": err}
    action = action.lower()

    if action == "add":
        if not template:
            return {"error": "template es obligatorio para add"}
        res = _api("GET", "/v2/templates")
        if not isinstance(res, list):
            if isinstance(res, dict):
                status = re.search(r"HTTP\s+(\d{3})", str(res.get("error", "")))
                if status:
                    return _api_error(int(status.group(1)),
                                      {"message": res.get("detail") or res.get("error")},
                                      "listar plantillas")
                return {"error": "listar plantillas falló", **res}
            return {"error": "listar plantillas falló: respuesta no válida",
                    "detail": res}
        tpls = res
        tpl = next((t for t in tpls if t.get("template_id") == template), None) or next(
            (t for t in tpls if str(t.get("name", "")).lower() == template.lower()), None)
        if not tpl:
            return {"error": f"plantilla no encontrada: {template}",
                    "available": [t.get("name") for t in tpls]}
        if symbol is not None:
            symbols = _api("GET", "/v2/symbols")
            if not isinstance(symbols, list):
                return {"error": "listar símbolos falló", "detail": symbols}
            problema = core.symbol_error(symbols, symbol)
            if problema:
                return problema
        res = _api("POST", f"/v2/projects/{pid}/templates/{tpl['template_id']}", {"x": x, "y": y})
        if not isinstance(res, dict):
            return res
        if res.get("error"):
            return res
        if symbol is not None:
            updated = _api("PUT", f"/v2/projects/{pid}/nodes/{res['node_id']}",
                           {"symbol": symbol})
            if isinstance(updated, dict) and updated.get("error"):
                return updated
            res = updated if isinstance(updated, dict) else {**res, "symbol": symbol}
        out = _node_summary(res)
        out["symbol"] = res.get("symbol")
        return out

    nodes = _nodes(pid)
    if not nodes:
        return {"error": "el proyecto no está abierto o no tiene nodos", "project_id": pid}

    if action == "list":
        return [_node_summary(n) for n in nodes]

    targets = _match_nodes(nodes, node)
    if not targets:
        return {"error": f"sin coincidencias para {node!r}", "available": [n["name"] for n in nodes]}

    results = []
    client = _client()
    for t in targets:
        nid = t["node_id"]
        try:
            if action in ("start", "stop", "reload", "suspend"):
                st, res = client.node_action(pid, nid, action)
                request_ok = st in (200, 201)
            elif action == "delete":
                st, res = client.delete(f"/v2/projects/{pid}/nodes/{nid}", timeout=180)
                request_ok = st in (200, 204)
            else:
                return _unknown_action(action, ["list", "add", "start", "stop", "reload",
                                                "suspend", "delete"])
            if action == "delete":
                # releer el nodo tras borrarlo siempre da 404 y ensuciaría `detail`
                state = {}
            else:
                time.sleep(0.8)
                state = client.node_detail(pid, nid)
        except ConnectionError as e:
            return {"error": str(e), "results": results}
        except RuntimeError as e:
            state = {"error": str(e)}
        if not request_ok:
            detail = _err_msg(st, res, f"{action} de {t['name']}")["error"]
        else:
            detail = state.get("error") if isinstance(state, dict) else None
        results.append({
            "name": t["name"],
            "request_ok": request_ok,
            "status": state.get("status") if isinstance(state, dict) else None,
            "detail": detail,
        })
    return results


@mcp.tool
def gns3_nodes_bulk(
    action: str,
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
    confirm: bool = False,
) -> Any:
    """Acción masiva sobre todos los nodos: action=start|stop|suspend|reload. Úsala para
    arrancar o parar la topología entera; para un nodo concreto usa `gns3_node_action`.
    **Escritura**: exige `confirm=True` porque cambia el estado de todo el proyecto.

    Cambia el estado de toda la topología y exige `confirm=True`.
    """
    action = action.lower()
    if action not in ("start", "stop", "suspend", "reload"):
        return _unknown_action(action, ["start", "stop", "suspend", "reload"],
                               what="acción masiva")
    if not confirm:
        return {"error": f"acción masiva {action} exige confirm=True"}
    client = _client()
    proj, err = _pid_or_error(client, project_id, project_name)
    if err:
        return err
    try:
        st, res = client.nodes_action(proj["project_id"], action)
    except ConnectionError as e:
        return {"error": str(e)}
    if st not in (200, 201, 204):
        return _api_error(st, res, f"acción masiva {action}")
    return res if res is not None else {"ok": True}


@mcp.tool
def gns3_links(
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
    action: str = "list",
    link_id: Optional[str] = None,
    node_a: Optional[str] = None,
    node_b: Optional[str] = None,
    adapter_a: int = 0,
    port_a: int = 0,
    adapter_b: int = 0,
    port_b: int = 0,
    filters: Optional[dict] = None,
) -> Any:
    """Enlaces: action=list|add|update|delete|filters. Úsala para filtros de calidad y CRUD
    directo; para add/delete con validación de puertos usa `gns3_link_edit`.
    **Mixta**: list y filters leen; add/update/delete escriben sin confirmación.

    add    — exige node_a y node_b (adaptadores/puertos por defecto 0).
    update — exige link_id y `filters` (p. ej. {"latency": 50, "packet_loss": 5,
             "corrupt": 0, "frequency_drop": 0, "jitter": 0}).
    """
    pid, _ = _resolve_project(project_id, project_name)
    if not pid:
        return _project_missing(project_id, project_name)
    err = _ensure_open(pid)
    if err:
        return {"error": "no se pudo abrir el proyecto", "detail": err}
    action = action.lower()

    if action == "list":
        client = _client()
        try:
            links = client.json_list_or_die(f"/v2/projects/{pid}/links", "enlaces")
        except (ConnectionError, RuntimeError) as e:
            return {"error": str(e)}
        nodes = {n["node_id"]: n["name"] for n in _nodes(pid)}
        out = []
        for l in links:
            ends = []
            for e in l.get("nodes", []):
                ends.append({
                    "node": nodes.get(e.get("node_id"), e.get("node_id")),
                    "adapter": e.get("adapter_number"),
                    "port": e.get("port_number"),
                })
            out.append({"link_id": l.get("link_id"), "ends": ends, "capturing": l.get("capturing"),
                        "filters": l.get("filters")})
        return out

    if action == "add":
        if not (node_a and node_b):
            return {"error": "node_a y node_b son obligatorios"}
        nodes = _nodes(pid)
        ma, mb = _match_nodes(nodes, node_a), _match_nodes(nodes, node_b)
        if not ma or not mb:
            return {"error": "nodo no encontrado", "available": [n["name"] for n in nodes]}
        body = {"nodes": [
            {"node_id": ma[0]["node_id"], "adapter_number": adapter_a, "port_number": port_a},
            {"node_id": mb[0]["node_id"], "adapter_number": adapter_b, "port_number": port_b},
        ]}
        link = _api("POST", f"/v2/projects/{pid}/links", body)
        return link if not isinstance(link, dict) or not link.get("error") else link

    if action == "update":
        if not link_id:
            return {"error": "update exige link_id"}
        if filters is None:
            return {"error": "update exige filters (latency, packet_loss, corrupt, "
                             "frequency_drop, jitter)"}
        try:
            st, res = _client().link_update(pid, link_id, {"filters": filters})
        except ConnectionError as e:
            return {"error": str(e)}
        if st not in (200, 201):
            return _err_msg(st, res, "actualizar enlace")
        out = {"updated": True, "link_id": link_id}
        out["filters"] = (res or {}).get("filters", filters) if isinstance(res, dict) else filters
        return out

    if action == "delete":
        if not link_id:
            return {"error": "link_id es obligatorio"}
        try:
            st, res = _client().link_delete(pid, link_id)
        except ConnectionError as e:
            return {"error": str(e)}
        out = {"deleted": st in (200, 204), "link_id": link_id}
        if not out["deleted"]:
            out.update(_err_msg(st, res, "borrar enlace"))
        return out

    if action == "filters":
        if not link_id:
            return {"error": "filters exige link_id"}
        try:
            st, res = _client().link_available_filters(pid, link_id)
        except ConnectionError as e:
            return {"error": str(e)}
        return res if st == 200 else _err_msg(st, res, "obtener filtros del enlace")

    return _unknown_action(action, ["list", "add", "update", "delete", "filters"])


@mcp.tool
def gns3_link_get(
    link_id: str,
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
) -> Any:
    """Detalle de UN enlace (extremos, filtros y captura): sólo lectura. Úsala cuando ya
    tienes el id y necesitas el objeto completo (p. ej. `capturing` o `capture_file_name`
    antes de `gns3_capture`); para el listado usa `gns3_links` y para modificarlo
    `gns3_link_edit`.

    link_id — id completo tal como lo devuelve `gns3_links` (no admite prefijo).
    El proyecto se resuelve por `project_id` o `project_name`; sin ninguno, el único abierto.
    """
    client = _client()
    proj, err = _pid_or_error(client, project_id, project_name)
    if err:
        return err
    pid = proj["project_id"]
    try:
        st, res = client.link_get(pid, link_id)
    except ConnectionError as e:
        return {"error": str(e)}
    return res if st == 200 else _err_msg(st, res, "detalle del enlace")


@mcp.tool
def gns3_link_edit(
    action: str = "add",
    node_a: Optional[str] = None,
    node_b: Optional[str] = None,
    adapter_a: int = 0,
    adapter_b: int = 0,
    port_a: int = 0,
    port_b: int = 0,
    link_id: Optional[str] = None,
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
) -> Any:
    """Enlaces con validación previa: action=add|delete|list. Úsala para crear o borrar
    enlaces comprobando los puertos; para `filters` de calidad usa `gns3_links`.
    **Mixta**: list lee; add/delete escriben.

    add     — node_a/node_b (nombre o id) y puertos `adapter_*`/`port_*` (0 por defecto).
              Antes de enviar comprueba el puerto contra los del nodo: un `ethernet_switch`
              tiene sus 8 puertos en el **adapter 0**, y un adapter mal puesto produciría
              `404 Port X/0 for SW1 not found`. La tool lo explica en vez de propagarlo.
    delete  — por `link_id` (admite prefijo único) o por node_a+node_b si el enlace es único.
    list    — enlaces con sus extremos (nodo, adapter, port).
    """
    action = action.lower()
    client = _client()
    proj, err = _pid_or_error(client, project_id, project_name)
    if err:
        return err
    pid = proj["project_id"]

    def ends_of(link: dict, names: dict) -> list[dict]:
        return [{"node": names.get(e.get("node_id"), e.get("node_id")),
                 "adapter": e.get("adapter_number"), "port": e.get("port_number")}
                for e in link.get("nodes", [])]

    if action == "list":
        try:
            links = client.json_list_or_die(f"/v2/projects/{pid}/links", "enlaces")
        except (ConnectionError, RuntimeError) as e:
            return {"error": str(e)}
        names = {n["node_id"]: n["name"] for n in client.nodes(pid)}
        return [{"link_id": l.get("link_id"), "ends": ends_of(l, names),
                 "capturing": l.get("capturing")} for l in links]

    if action == "add":
        if not (node_a and node_b):
            return {"error": "add exige node_a y node_b"}
        try:
            a = client.find_node(pid, node_a)
            b = client.find_node(pid, node_b)
        except SystemExit as e:
            return {"error": str(e)}
        for side, node, adapter, port in (("a", a, adapter_a, port_a),
                                          ("b", b, adapter_b, port_b)):
            bad = _endpoint_error(node, adapter, port, side)
            if bad:
                return bad
        try:
            links = client.json_list_or_die(f"/v2/projects/{pid}/links", "enlaces")
        except (ConnectionError, RuntimeError) as e:
            return {"error": str(e)}
        names = {n["node_id"]: n["name"] for n in client.nodes(pid)}
        for l in links:
            ep = {(e.get("node_id"), e.get("adapter_number"), e.get("port_number"))
                  for e in l.get("nodes", [])}
            if ((a["node_id"], adapter_a, port_a) in ep
                    and (b["node_id"], adapter_b, port_b) in ep):
                return {"error": f"ya existe un enlace {a['name']}:{adapter_a}/{port_a} "
                                 f"<-> {b['name']}:{adapter_b}/{port_b}",
                        "link_id": l.get("link_id")}
        for side, node, adapter, port in (("a", a, adapter_a, port_a),
                                          ("b", b, adapter_b, port_b)):
            for l in links:
                ep = {(e.get("node_id"), e.get("adapter_number"), e.get("port_number"))
                      for e in l.get("nodes", [])}
                if (node["node_id"], adapter, port) in ep:
                    return {"error": f"el puerto {node['name']}:{adapter}/{port} ya está usado "
                                     f"por el enlace {l.get('link_id')} ({ends_of(l, names)})",
                            "link_id": l.get("link_id")}
        body = {"nodes": [
            {"node_id": a["node_id"], "adapter_number": adapter_a, "port_number": port_a},
            {"node_id": b["node_id"], "adapter_number": adapter_b, "port_number": port_b},
        ]}
        st, res = client.post(f"/v2/projects/{pid}/links", body, timeout=60)
        if st not in (200, 201):
            out = _err_msg(st, res, "crear enlace")
            if "not found" in out["error"]:
                out["hint"] = ("el puerto no existe en el nodo; en un ethernet_switch todos los "
                               "puertos están en adapter 0 (port 0-7)")
            return out
        res = res if isinstance(res, dict) else {}
        return {"link_id": res.get("link_id"),
                "ends": [{"node": a["name"], "adapter": adapter_a, "port": port_a},
                         {"node": b["name"], "adapter": adapter_b, "port": port_b}]}

    if action == "delete":
        try:
            links = client.json_list_or_die(f"/v2/projects/{pid}/links", "enlaces")
        except (ConnectionError, RuntimeError) as e:
            return {"error": str(e)}
        target = None
        if link_id:
            hits = [l for l in links if l.get("link_id") == link_id] or [
                l for l in links if str(l.get("link_id", "")).startswith(link_id)]
            if len(hits) != 1:
                return {"error": f"enlace no encontrado o ambiguo: {link_id}",
                        "available": [l.get("link_id") for l in links]}
            target = hits[0]
        elif node_a and node_b:
            try:
                a = client.find_node(pid, node_a)
                b = client.find_node(pid, node_b)
            except SystemExit as e:
                return {"error": str(e)}
            hits = [l for l in links
                    if {a["node_id"], b["node_id"]} <= {e.get("node_id") for e in l.get("nodes", [])}]
            if len(hits) != 1:
                return {"error": f"hay {len(hits)} enlaces entre {a['name']} y {b['name']}; "
                                 f"indica link_id",
                        "available": [l.get("link_id") for l in hits]}
            target = hits[0]
        else:
            return {"error": "delete exige link_id o node_a+node_b"}
        st, res = client.delete(f"/v2/projects/{pid}/links/{target['link_id']}", timeout=60)
        ok = st in (200, 204)
        out = {"deleted": ok, "link_id": target["link_id"]}
        if not ok:
            out.update(_err_msg(st, res, "borrar enlace"))
        return out

    return _unknown_action(action, ["add", "delete", "list"])


@mcp.tool
def gns3_topology(project_id: Optional[str] = None, project_name: Optional[str] = None) -> dict:
    """Resumen legible de la topología, nodos y enlaces: Úsala para ver el lab completo en
    una llamada. **Lectura**: abre el proyecto si estaba cerrado, pero no cambia nodos ni
    enlaces."""
    pid, proj = _resolve_project(project_id, project_name)
    if not pid:
        return _project_missing(project_id, project_name)
    err = _ensure_open(pid)
    if err:
        return {"error": "no se pudo abrir el proyecto", "detail": err}
    nodes = _nodes(pid)
    links = _api("GET", f"/v2/projects/{pid}/links") or []
    names = {n["node_id"]: n["name"] for n in nodes}
    started = sum(1 for n in nodes if n.get("status") == "started")
    edges = []
    for l in links if isinstance(links, list) else []:
        ends = l.get("nodes", [])
        if len(ends) == 2:
            a = f"{names.get(ends[0]['node_id'], '?')}:{ends[0].get('adapter_number')}/{ends[0].get('port_number')}"
            b = f"{names.get(ends[1]['node_id'], '?')}:{ends[1].get('adapter_number')}/{ends[1].get('port_number')}"
            edges.append(f"{a} <-> {b}")
    return {
        "project": proj.get("name") if proj else pid,
        "status": proj.get("status") if proj else None,
        "nodes_total": len(nodes),
        "nodes_started": started,
        "nodes": [f"{n['name']} [{n.get('node_type')}] {n.get('status')} console={n.get('console')}" for n in nodes],
        "links_total": len(edges),
        "links": edges,
    }


@mcp.tool
def gns3_console(
    node: str,
    commands: list[str],
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
    settle: float = 1.5,
    timeout: float = 20.0,
    ready_timeout: float = 30.0,
) -> dict:
    """Alias compatible de `gns3_exec` para consola telnet: Úsala solo en guiones que ya
    esperan su forma; para trabajo nuevo usa `gns3_exec`. **Escritura en el invitado**:
    ejecuta en el nodo los comandos que le pases.

    Se conserva la firma antigua (`settle` = quietud exigida a la salida de cada comando,
    no un `sleep` fijo) y la forma `{node, host, port, commands, output}`, pero toda la
    lectura la hace `core.Console` vía `gns3_exec`: corta por prompt/quietud, responde a
    `--More--` y a `[y/n]`, y devuelve la salida limpia de cada comando. Para el detalle
    por comando usa `gns3_exec`.
    """
    res = gns3_exec(
        node=node,
        commands=commands,
        project_id=project_id,
        project_name=project_name,
        idle=settle,
        timeout=timeout,
        ready_timeout=ready_timeout,
    )
    results = res.get("results") or []
    output = "\n".join(r.get("output", "") for r in results if r.get("output"))
    salida = {
        "node": res.get("node"),
        "host": (res.get("console") or {}).get("host"),
        "port": (res.get("console") or {}).get("port"),
        "commands": commands,
        "output": output,
        "ready": res.get("ready"),
        "failed": res.get("failed") or [],
        "ok": res.get("ok", not res.get("failed")),
    }
    if isinstance(res, dict) and res.get("error"):
        return {**res, **salida, "ok": False}
    return salida


@mcp.tool
def gns3_console_control(
    node: Optional[str] = None,
    action: str = "reset",
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
    confirm: bool = False,
) -> Any:
    """Consola de un nodo: action=reset|reset-all|url. Úsala para arreglar el proxy de
    consola o pedir su URL; para comandos usa `gns3_exec` y para la pantalla
    `gns3_monitor`. **Mixta**: url lee; reset/reset-all exigen `confirm=True`.

    reset y reset-all reinician el proxy de consola (no el invitado) y exigen
    `confirm=True`; reset-all no exige `node`. url devuelve la URL WebSocket expuesta
    por el nodo sin abrir VNC.
    """
    action = action.lower()
    if action not in ("reset", "reset-all", "url"):
        return _unknown_action(action, ["reset", "reset-all", "url"])
    if action in ("reset", "reset-all") and not confirm:
        return {"error": f"{action} de la consola exige confirm=True"}
    if action != "reset-all" and not node:
        return {"error": f"action={action} exige node"}
    client = _client()
    proj, err = _pid_or_error(client, project_id, project_name)
    if err:
        return err
    if action == "reset-all":
        try:
            st, res = client.nodes_console_reset(proj["project_id"])
        except ConnectionError as e:
            return {"error": str(e)}
        if st not in (200, 201, 204):
            return _api_error(st, res, "resetear todas las consolas")
        return {"reset": True, "scope": "all", "project": proj["name"], "detail": res}
    try:
        target = client.find_node(proj["project_id"], node)
    except (SystemExit, ConnectionError, RuntimeError) as e:
        return {"error": str(e)}
    nid = target["node_id"]
    if action == "url":
        try:
            url = client.console_ws_url(proj["project_id"], nid)
        except (ConnectionError, RuntimeError) as e:
            return {"error": str(e)}
        if not url:
            return {"error": f"{target['name']} no expone URL de consola WebSocket"}
        return {"node": target["name"], "url": url}
    try:
        st, res = client.console_reset(proj["project_id"], nid)
    except ConnectionError as e:
        return {"error": str(e)}
    if st not in (200, 201, 204):
        return _err_msg(st, res, "resetear consola")
    return {"reset": True, "node": target["name"], "detail": res}


@mcp.tool
def gns3_capture(
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
    action: str = "start",
    link_id: Optional[str] = None,
    node_a: Optional[str] = None,
    node_b: Optional[str] = None,
    summary_lines: int = 40,
    file_name: Optional[str] = None,
) -> Any:
    """Captura de un enlace: action=start|stop|read. Úsala para el tráfico entre dos nodos;
    para un puerto concreto del compute usa `gns3_port_capture`.
    **Mixta**: read lee el pcap; start/stop escriben en el proyecto.

    start/stop/read exigen link_id o (node_a y node_b) para localizarlo. `file_name` fija
    el nombre del pcap en el proyecto (por defecto `capture-<link_id>.pcap`); `read` resume
    el pcap con tshark.
    """
    pid, _ = _resolve_project(project_id, project_name)
    if not pid:
        return _project_missing(project_id, project_name)
    err = _ensure_open(pid)
    if err:
        return {"error": "no se pudo abrir el proyecto", "detail": err}
    if not link_id:
        if not (node_a and node_b):
            return {"error": "indica link_id o node_a+node_b"}
        links = _api("GET", f"/v2/projects/{pid}/links") or []
        names = {n["node_id"]: n["name"] for n in _nodes(pid)}
        for l in links if isinstance(links, list) else []:
            endnames = [names.get(e["node_id"]) for e in l.get("nodes", [])]
            if {node_a.lower(), node_b.lower()} <= {str(x).lower() for x in endnames if x}:
                link_id = l["link_id"]
                break
        if not link_id:
            return {"error": "no se encontró el enlace entre esos nodos"}

    action = action.lower()
    client = _client()
    if action == "start":
        try:
            st, res = client.link_capture(pid, link_id, "start", file_name)
        except ConnectionError as e:
            return {"error": str(e)}
        out = {"started": st in (200, 201), "link_id": link_id,
               "file_name": file_name or f"capture-{link_id[:8]}.pcap", "detail": res}
        if st not in (200, 201):
            out.update(_err_msg(st, res, "iniciar captura"))
        return out
    if action == "stop":
        try:
            st, res = client.link_capture(pid, link_id, "stop")
        except ConnectionError as e:
            return {"error": str(e)}
        out = {"stopped": st in (200, 201), "link_id": link_id, "detail": res}
        if st not in (200, 201):
            out.update(_err_msg(st, res, "parar captura"))
        return out

    if action == "read":
        try:
            st, pcap = client.link_capture(pid, link_id, "pcap")
        except ConnectionError as e:
            return {"error": str(e)}
        if st != 200 or not isinstance(pcap, bytes):
            # 409 cuando la captura ya se paró: el fichero sigue en disco dentro del proyecto
            download_error = _err_msg(st, pcap, "leer pcap")
            try:
                proj = client.project_get(pid)
            except (ConnectionError, RuntimeError) as e:
                return {"error": "no se pudo descargar el pcap", "detail": download_error,
                        "project_error": str(e)}
            base = Path(proj.get("path", "")) if isinstance(proj, dict) else None
            # No atribuir un PCAP ajeno: solo un fichero de ESTE enlace.
            nombres = {f"capture-{link_id[:8]}.pcap", f"capture-{link_id}.pcap",
                       f"capture-{link_id[:8]}", file_name}
            try:
                st_links, links = client.get(f"/v2/projects/{pid}/links")
            except (ConnectionError, RuntimeError):
                st_links, links = 0, []
            if st_links == 200 and isinstance(links, list):
                for l in links:
                    if isinstance(l, dict) and l.get("link_id") == link_id:
                        cap = l.get("capture_file_name")
                        if cap:
                            nombres.add(Path(str(cap)).name)
                            nombres.add(str(cap))
                        break
            nombres = {n for n in nombres if n}
            cap_dir = base / "project-files" / "captures" if base and base.exists() else None
            cands = sorted(
                (p for p in cap_dir.glob("*.pcap")
                 if p.name in nombres or p.stem in nombres or link_id[:8] in p.stem),
                key=lambda p: p.stat().st_mtime, reverse=True,
            ) if cap_dir else []
            if not cands:
                return {"error": "no se pudo descargar el pcap y no hay fichero de este enlace "
                                 "en project-files/captures",
                        "detail": download_error}
            pcap = cands[0].read_bytes()
        out_dir = Path(os.path.expanduser("~/GNS3/captures"))
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"cap-{int(time.time())}-{link_id[:8]}.pcap"
        path.write_bytes(pcap)
        res = {"path": str(path), "bytes": len(pcap)}
        if subprocess.run(["bash", "-lc", "command -v tshark"], capture_output=True).returncode == 0:
            p = subprocess.run(
                ["tshark", "-r", str(path), "-c", str(summary_lines)],
                capture_output=True, text=True, timeout=60,
            )
            res["summary"] = p.stdout or p.stderr
        return res

    return _unknown_action(action, ["start", "stop", "read"])


@mcp.tool
def gns3_nio(
    node: str,
    adapter: int,
    port: int,
    action: str = "get",
    nio: Optional[dict] = None,
    emulator: Optional[str] = None,
    compute_id: str = "local",
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
) -> Any:
    """Úsala para leer el mapping cloud o rehacer el NIO de un puerto (action=get|set|delete).

    `get` en cloud devuelve el mapping fiel con `kind="cloud_mapping"`, no un NIO activo,
    y exige `adapter=0`. En otros emuladores devuelve 405 porque GNS3 2.2 no define
    `GET /nio`. `get` sólo acepta HTTP 200 como éxito.

    `set` recibe el schema del NIO en `nio` (p. ej. nio_udp) y hace PUT. Para cambiar los
    extremos UDP de un NIO existente, GNS3 exige borrarlo y crearlo de nuevo. `set` y
    `delete` conservan sus códigos de escritura.
    """
    action = action.lower()
    if action not in ("get", "set", "delete"):
        return _unknown_action(action, ["get", "set", "delete"], what="acción de NIO")
    if action == "set" and not isinstance(nio, dict):
        return {"error": "action=set exige nio (dict)"}
    if not isinstance(adapter, int) or not isinstance(port, int) or adapter < 0 or port < 0:
        return {"error": "adapter y port deben ser enteros no negativos"}
    client = _client()
    proj, err = _pid_or_error(client, project_id, project_name)
    if err:
        return err
    try:
        target = client.find_node(proj["project_id"], node)
    except (SystemExit, ConnectionError, RuntimeError) as e:
        return {"error": str(e)}
    cloud_get = action == "get" and (target.get("node_type") == "cloud" or emulator == "cloud")
    bad = None if cloud_get else _endpoint_error(target, adapter, port)
    if bad:
        return bad
    try:
        st, res = client.port_nio(
            proj["project_id"], target["node_id"], adapter, port,
            body=nio if action == "set" else None,
            emulator=emulator,
            delete=action == "delete",
            compute_id=compute_id,
        )
    except (ConnectionError, RuntimeError) as e:
        return {"error": str(e)}
    success = (200,) if action == "get" else (200, 201, 204)
    if st not in success:
        return _api_error(st, res, f"{action} NIO")
    if action == "delete":
        return {"deleted": True, "node": target["name"], "adapter": adapter, "port": port}
    if action == "set":
        return res if res is not None else {"updated": True}
    return res


@mcp.tool
def gns3_port_capture(
    node: str,
    adapter: int,
    port: int,
    action: str = "start",
    file_name: Optional[str] = None,
    emulator: Optional[str] = None,
    compute_id: str = "local",
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
) -> Any:
    """Captura de un puerto del compute: action=start|stop|pcap. Úsala para un puerto
    suelto; para el tráfico entre dos nodos usa `gns3_capture`.
    **Mixta**: pcap lee los bytes; start/stop escriben.

    `pcap` devuelve los bytes reales codificados en base64; no abre VNC ni modifica el nodo.
    """
    action = action.lower()
    actions = {"start": "start_capture", "stop": "stop_capture", "pcap": "pcap"}
    if action not in actions:
        return _unknown_action(action, ["start", "stop", "pcap"],
                               what="acción de captura")
    if not isinstance(adapter, int) or not isinstance(port, int) or adapter < 0 or port < 0:
        return {"error": "adapter y port deben ser enteros no negativos"}
    client = _client()
    proj, err = _pid_or_error(client, project_id, project_name)
    if err:
        return err
    try:
        target = client.find_node(proj["project_id"], node)
    except (SystemExit, ConnectionError, RuntimeError) as e:
        return {"error": str(e)}
    bad = _endpoint_error(target, adapter, port)
    if bad:
        return bad
    try:
        st, res = client.port_capture(
            proj["project_id"], target["node_id"], adapter, port, actions[action],
            file_name=file_name, emulator=emulator, compute_id=compute_id,
        )
    except (ConnectionError, RuntimeError) as e:
        return {"error": str(e)}
    if st not in (200, 201, 204):
        return _api_error(st, res, f"{action} captura de puerto")
    if action == "pcap":
        if not isinstance(res, bytes):
            return _api_error(st, res, "leer pcap de puerto")
        return {"node": target["name"], "adapter": adapter, "port": port,
                "bytes": len(res), "content_base64": base64.b64encode(res).decode("ascii")}
    if res is not None:
        return res
    return {"started": True} if action == "start" else {"stopped": True}


@mcp.tool
def gns3_snapshots(
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
    action: str = "list",
    name: Optional[str] = None,
    snapshot_id: Optional[str] = None,
    stop_nodes: bool = False,
) -> Any:
    """Snapshots del proyecto: action=list|create|restore|delete. Úsala para congelar o
    volver a un estado del lab. **Mixta**: list lee; create/restore/delete escriben.
    GNS3 exige el proyecto parado para crear o restaurar: con stop_nodes=True se paran los nodos,
    se hace la operación y se vuelven a arrancar los que estaban started."""
    pid, _ = _resolve_project(project_id, project_name)
    if not pid:
        return _project_missing(project_id, project_name)
    err = _ensure_open(pid)
    if err:
        return {"error": "no se pudo abrir el proyecto", "detail": err}
    action = action.lower()
    client = _client()

    restart: list[str] = []
    restart_failed: list[dict] = []
    stop_failed: list[dict] = []
    if stop_nodes and action in ("create", "restore"):
        for n in _nodes(pid):
            if n.get("status") == "started":
                nid = n["node_id"]
                restart.append(nid)
                try:
                    st, res = client.node_action(pid, nid, "stop")
                except ConnectionError as e:
                    stop_failed.append({"node_id": nid, "error": str(e)})
                    continue
                if st not in (200, 201):
                    stop_failed.append({"node_id": nid,
                                        "error": _err_msg(st, res, "parar nodo")["error"]})
        if restart:
            time.sleep(1)

    def restart_nodes() -> None:
        for nid in restart:
            try:
                st, res = client.node_action(pid, nid, "start")
            except ConnectionError as e:
                restart_failed.append({"node_id": nid, "error": str(e)})
                continue
            if st not in (200, 201):
                restart_failed.append({"node_id": nid,
                                       "error": _err_msg(st, res, "arrancar nodo")["error"]})

    def with_restart(out: dict) -> dict:
        if restart_failed:
            out["restart_failed"] = restart_failed
        return out

    if stop_failed:
        restart_nodes()
        return with_restart({"error": stop_failed[0]["error"], "stop_failed": stop_failed})

    if action == "list":
        try:
            snaps = client.json_list_or_die(f"/v2/projects/{pid}/snapshots", "snapshots")
        except (ConnectionError, RuntimeError) as e:
            return {"error": str(e)}
        return [{"name": s.get("name"), "snapshot_id": s.get("snapshot_id"), "created_at": s.get("created_at")}
                for s in snaps]
    if action == "create":
        try:
            st, res = client.snapshot_create(pid, name or f"snap-{int(time.time())}")
        except ConnectionError as e:
            out = {"error": str(e)}
        else:
            out = ((res if isinstance(res, dict) else {"detail": res})
                   if st in (200, 201) else _err_msg(st, res, "crear snapshot"))
        finally:
            restart_nodes()
        return with_restart(out)
    if action in ("restore", "delete"):
        if not snapshot_id:
            try:
                snaps = client.json_list_or_die(f"/v2/projects/{pid}/snapshots", "snapshots")
            except (ConnectionError, RuntimeError) as e:
                restart_nodes()
                return with_restart({"error": str(e)})
            match = next((s for s in snaps if str(s.get("name", "")).lower() == (name or "").lower()), None)
            if not match:
                restart_nodes()
                return with_restart({"error": "snapshot no encontrado",
                                     "available": [s.get("name") for s in snaps]})
            snapshot_id = match["snapshot_id"]
        try:
            if action == "restore":
                st, res = client.snapshot_restore(pid, snapshot_id)
            else:
                st, res = client.snapshot_delete(pid, snapshot_id)
        except ConnectionError as e:
            out = {"error": str(e)}
        else:
            if action == "delete":
                out = {"deleted": st in (200, 204), "snapshot_id": snapshot_id}
                if not out["deleted"]:
                    out.update(_err_msg(st, res, "borrar snapshot"))
            else:
                out = ((res if isinstance(res, dict) else {"detail": res})
                       if st in (200, 201) else _err_msg(st, res, "restaurar snapshot"))
        finally:
            restart_nodes()
        return with_restart(out)
    return _unknown_action(action, ["list", "create", "restore", "delete"])


@mcp.tool
def gns3_images(emulator: str = "qemu", compute_id: str = "local") -> Any:
    """Imágenes del compute para un emulador (qemu por defecto): Úsala para saber qué
    discos hay antes de crear un nodo; las plantillas ya creadas salen en
    `gns3_templates`. **Lectura**."""
    client = _client()
    emulator = emulator.removesuffix("/images")
    try:
        imgs = client.json_list_or_die(
            f"/v2/computes/{compute_id}/{emulator}/images", "imágenes")
    except (ConnectionError, RuntimeError) as e:
        return {"error": str(e)}
    return [{"filename": i.get("filename"), "size_mb": round(i.get("filesize", 0) / 1048576, 1), "md5": i.get("md5sum")}
            for i in imgs if not i.get("filename", "").endswith(".md5sum")]


@mcp.tool
def gns3_node_files(
    node: str,
    path: str,
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
    content: Optional[str] = None,
) -> Any:
    """Fichero dentro del directorio de un nodo (lee sin `content`, escribe con él): Úsala
    para `startup-config` o `network`; para ficheros del proyecto usa
    `gns3_project_files`. **Mixta**: lectura sin content, escritura con content."""
    pid, _ = _resolve_project(project_id, project_name)
    if not pid:
        return _project_missing(project_id, project_name)
    err = _ensure_open(pid)
    if err:
        return {"error": "no se pudo abrir el proyecto", "detail": err}
    targets = _match_nodes(_nodes(pid), node)
    if not targets:
        return {"error": f"nodo no encontrado: {node}"}
    nid = targets[0]["node_id"]
    if content is None:
        got = core.node_file_read(core.Client(_conf()["url"],
                                              (_conf()["user"], _conf()["password"])), pid, nid, path)
        return {"node": targets[0]["name"], "path": path,
                **({"error": got["error"]} if isinstance(got, dict) else {"content": got})}
    res = core.node_file_write(core.Client(_conf()["url"],
                                           (_conf()["user"], _conf()["password"])), pid, nid, path, content)
    return {"node": targets[0]["name"], "path": path, **res}


@mcp.tool
def gns3_server_paths() -> dict:
    """Rutas y binarios del servidor local (imágenes, proyectos, ubridge): Úsala cuando la
    API no encuentra una imagen o un binario. **Lectura**."""
    c = _conf()
    return {
        "conf": str(CONF),
        "url": c["url"],
        "images_path": c.get("images_path"),
        "projects_path": c.get("projects_path"),
        "appliances_path": c.get("appliances_path"),
        "configs_path": c.get("configs_path"),
        "ubridge_path": c.get("ubridge_path"),
        "ubridge_exists": os.path.exists(c.get("ubridge_path") or ""),
    }


# ══════════════════════════════════════════════════════════════════════════════
# Tools nuevas (núcleo compartido gns3core): consola robusta, monitor QEMU,
# edición de nodos, subida de imágenes, drawings y export/import.
# ══════════════════════════════════════════════════════════════════════════════
def _client():
    """Cliente del núcleo, con la misma conf que el resto de tools."""
    c = _conf()
    auth = (c["user"], c["password"]) if c.get("user") else None
    return core.Client(c["url"], auth)


def _pid_or_error(client, project_id, project_name):
    try:
        proj = client.resolve_project(project_id or project_name)
        client.ensure_open(proj["project_id"])
    except SystemExit as e:
        return None, {"error": str(e), "hint": _HINT_PROJECT}
    except (ConnectionError, RuntimeError) as e:
        return None, {"error": str(e), "hint": _HINT_CONF}
    return proj, None


@mcp.tool
def gns3_exec(
    node: str,
    commands: list[str],
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
    expect: Optional[str] = None,
    idle: float = 0.9,
    timeout: float = 20.0,
    answers: Optional[list[str]] = None,
    password: Optional[str] = None,
    wait_ready: bool = True,
    ready_timeout: float = 30.0,
) -> dict:
    """Ejecuta comandos en la consola telnet de un nodo, por prompt o por quietud. Úsala como
    vía normal de consola; si el nodo solo tiene pantalla gráfica usa `gns3_monitor`.
    **Escritura en el invitado**: no hay modo de solo lectura, elige comandos inocuos.

    Es la única vía de consola: `gns3_console` es un alias compatible que delega aquí.
    No espera un tiempo fijo, responde solo a `--More--` y a `[y/n]`, y devuelve la salida
    de cada comando por separado. Si el nodo tiene consola gráfica (VNC), lo dice y remite
    a `gns3_monitor` en vez de fallar sin explicación.

    `expect` es una regex que cierra la lectura (p. ej. `r"\\$ $"`); sin ella se corta
    cuando la salida lleva `idle` segundos quieta. `password` se usa si aparece un
    prompt de contraseña. `wait_ready` pulsa Enter y espera shell (útil tras arrancar).
    """
    client = _client()
    proj, err = _pid_or_error(client, project_id, project_name)
    if err:
        return {**err, "ok": False}
    try:
        node_obj = client.find_node(proj["project_id"], node)
    except SystemExit as e:
        return {"error": str(e), "ok": False}
    if node_obj.get("status") != "started":
        return {"error": f"{node_obj['name']} no está arrancado (status={node_obj.get('status')}) "
                         f"→ gns3_nodes(action='start', node=...)", "ok": False}
    error = core.interaction_error(node_obj, monitor=False)
    if error:
        return {"error": error, "console_type": node_obj.get("console_type"), "ok": False}
    try:
        con = core.console_for(client, proj["project_id"], node_obj)
    except core.ConsoleError as e:
        return {"error": str(e), "console_type": node_obj.get("console_type"), "ok": False}
    try:
        ready = con.wait_ready(timeout=ready_timeout) if wait_ready else {"ready": None, "prompt": None}
        if wait_ready and ready.get("ready") is False:
            return {
                "project": proj["name"],
                "node": node_obj["name"],
                "console": {"type": node_obj.get("console_type"),
                            "port": node_obj.get("console"),
                            "host": node_obj.get("console_host") or "127.0.0.1"},
                "prompt": ready.get("prompt"),
                "ready": False,
                "results": [],
                "failed": list(commands),
                "ok": False,
                "error": f"{node_obj['name']} no llegó a un prompt de consola; no se enviaron comandos",
            }
        results = con.run_many(list(commands), expect=expect, idle=idle, timeout=timeout,
                               answers=answers, password=password)
    except core.ConsoleError as e:
        return {"error": str(e), "node": node_obj["name"], "ok": False}
    finally:
        con.close()
    failed = [r["cmd"] for r in results if not r["ok"]]
    return {
        "project": proj["name"],
        "node": node_obj["name"],
        "console": {"type": node_obj.get("console_type"), "port": node_obj.get("console"),
                    "host": node_obj.get("console_host") or "127.0.0.1"},
        "prompt": ready.get("prompt"),
        "ready": ready.get("ready"),
        "results": results,
        "failed": failed,
        "ok": not failed,
    }


@mcp.tool
def gns3_monitor(
    node: str,
    action: str = "text",
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
    keys: Optional[list[str]] = None,
    text: Optional[str] = None,
    dest: Optional[str] = None,
    scale: int = 2,
    psm: int = 4,
    delay: float = 0.08,
    verify: Optional[bool] = None,
    settle: float = 0.3,
) -> dict:
    """Canal HMP del nodo QEMU, pantalla real y teclas sin VNC: Úsala para menús y pantallas
    gráficas; para consola telnet usa `gns3_exec`.
    **Mixta**: text/shot/status leen; type/key/cmd/reset escriben en el invitado.

    action:
      text   — screendump + OCR: devuelve el texto que hay en pantalla (lo más útil).
      shot   — solo screendump: PNG en `dest` o ~/GNS3/captures.
      type   — escribe `text` traduciendo cada carácter a `sendkey` (menús, login).
      key    — pulsa `keys` por nombre HMP (`ret`, `down`, `shift-2`, `f2`).
      status — `info status` (running/paused).
      cmd    — comando HMP crudo en `text` (p. ej. `system_reset`, `info network`).
      reset  — `system_reset`.

    Este es el sustituto del VNC: `screendump` no pierde teclas y `sendkey` no depende
    del foco de la ventana. El OCR lee a escala x2 con psm 4 (x1 confunde `w`/`u`).

    HMP no confirma cada `sendkey`: su eco es del comando, no de lo que hizo el guest.
    `key` verifica por defecto comparando la pantalla antes/después (`settle` segundos
    de espera) y reenvía una vez si no cambió; el campo `retried` lo indica. Pasa
    `verify=False` si la tecla es sensible a duplicados o quieres el camino rápido.
    `type` NO verifica salvo que pases `verify=True`: devuelve `unverified` con los
    caracteres que no cambiaron la pantalla, pero no los reenvía (repetir una letra
    puede duplicarla). Si un comando sale raro —dos líneas fusionadas, un `1` que
    llegó como `l`— reenvía `ret`/`type` y comprueba el resultado con `text`.
    """
    client = _client()
    proj, err = _pid_or_error(client, project_id, project_name)
    if err:
        return {**err, "ok": False}
    try:
        node_obj = client.find_node(proj["project_id"], node)
    except SystemExit as e:
        return {"error": str(e), "ok": False}
    error = core.interaction_error(node_obj, monitor=True, exec_command="gns3_exec")
    if error:
        return {"error": error, "node": node_obj["name"], "ok": False}
    disk = (node_obj.get("properties") or {}).get("hda_disk_image")
    try:
        mon = core.QemuMonitor.for_node(node_id=node_obj["node_id"], disk=disk)
    except RuntimeError as e:
        return {"error": str(e), "node": node_obj["name"],
                "status": node_obj.get("status"), "ok": False}
    try:
        action = action.lower()
        out: dict = {"node": node_obj["name"], "monitor_port": mon.port, "action": action}
        if action == "text":
            out.update(core.screen_text(mon, psm=psm, scale=scale))
        elif action == "shot":
            out.update(mon.screendump(dest=dest, scale=scale))
        elif action == "type":
            if text is None:
                return {"error": "action=type exige text", "ok": False}
            out.update(mon.type_text(text, delay=delay, verify=bool(verify),
                                     settle=settle))
            out["after"] = core.screen_text(mon, psm=psm, scale=scale).get("ocr", "")[-800:]
        elif action == "key":
            if not keys:
                return {"error": "action=key exige keys=['ret']", "ok": False}
            out.update(mon.sendkey(*keys, delay=delay,
                                   verify=True if verify is None else verify,
                                   settle=settle))
        elif action == "status":
            out.update(mon.run("info status"))
        elif action == "cmd":
            if not text:
                return {"error": "action=cmd exige text", "ok": False}
            out.update(mon.run(text))
        elif action == "reset":
            out.update(mon.run("system_reset"))
        else:
            error = _unknown_action(action, ["text", "shot", "type", "key", "status",
                                             "cmd", "reset"])
            return {**error, "ok": False}
        out["ok"] = not bool(out.get("error"))
        return out
    finally:
        mon.close()


@mcp.tool
def gns3_node_edit(
    action: str = "update",
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
    node: Optional[str] = None,
    template: Optional[str] = None,
    name: Optional[str] = None,
    node_type: Optional[str] = None,
    x: int = 0,
    y: int = 0,
    properties: Optional[dict] = None,
    ports_mapping: Optional[list[dict]] = None,
    symbol: Optional[str] = None,
    disk_image: Optional[str] = None,
    new_disk: Optional[str] = None,
    build_from: Optional[str] = None,
    size: Optional[int] = None,
    proposals: bool = False,
    confirm: bool = False,
) -> Any:
    """Crear, modificar, duplicar o borrar nodos, y operar sus discos: Úsala para propiedades,
    discos y plantillas; para arrancar o parar usa `gns3_node_action`.
    **Escritura**: cada action cambia el proyecto; disk-resize exige `confirm=True`.

    action:
      create      — con `template` (nombre/id) o sin él: `node_type` + `properties`
                    (p. ej. qemu con hda_disk_image apuntando a un qcow2 ya instalado).
                    Si `name` va vacío, `node` se usa como nombre del nodo.
      update      — aplica `properties`, `ports_mapping`, `symbol` y/o `name` al nodo;
                    devuelve el nombre resultante.
      delete      — borra el nodo.
      duplicate   — clona el nodo existente (nuevo node_id + disco enlazado).
      clone_disk  — copia `disk_image` (o el del nodo) a `new_disk` en images/QEMU y
                    repunta el nodo para no compartir disco entre nodos.
      switch      — atajo: `ports_mapping` como lista de dicts {name,type,vlan};
                    añade `port_number` (índice) a las entradas que no lo traigan.
      disk-resize — amplía el disco del nodo QEMU a `size` MiB; exige `confirm=True`.
      links       — enlaces conectados al nodo.
      idlepc      — valor idlepc automático; con `proposals=True`, las propuestas.
    """
    action = action.lower()
    if action == "disk-resize":
        if not confirm:
            return {"error": "disk-resize exige confirm=True"}
        if size is None or size <= 0:
            return {"error": "disk-resize exige size entero positivo (MiB)"}
    client = _client()
    proj, err = _pid_or_error(client, project_id, project_name)
    if err:
        return err
    pid = proj["project_id"]

    if action == "create":
        create_name = name or node       # `node` es alias de `name` cuando falta
        chosen_symbol = symbol
        if template:
            tpls = _mcp_templates(client)
            tpl = next((t for t in tpls
                        if t.get("template_id") == template
                        or str(t.get("name", "")).lower() == template.lower()), None)
            if not tpl:
                return {"error": f"plantilla no encontrada: {template}",
                        "available": [t.get("name") for t in tpls]}
        else:
            if not (node_type and properties):
                return {"error": "create sin plantilla exige node_type y properties"}
            body = {"name": create_name or f"{node_type}-{int(time.time())%10000}",
                    "node_type": node_type, "compute_id": "local", "x": x, "y": y,
                    "properties": properties}
        if chosen_symbol is not None:
            problema = core.symbol_error(client.symbols(), chosen_symbol)
            if problema:
                return problema
        if template:
            st, res = client.post(f"/v2/projects/{pid}/templates/{tpl['template_id']}",
                                  {"x": x, "y": y, "compute_id": "local"})
        else:
            st, res = client.node_create(pid, body, symbol=symbol)
        if st not in (200, 201):
            msg = res.get("message") if isinstance(res, dict) else res
            return {"error": f"no se pudo crear: [{st}] {msg}"}
        cambios: dict = {}
        if (template and create_name and isinstance(res, dict)
                and res.get("name") != create_name):
            cambios["name"] = create_name
        if template and chosen_symbol is not None:
            cambios["symbol"] = chosen_symbol
        if cambios:
            st2, res2 = client.put(f"/v2/projects/{pid}/nodes/{res['node_id']}", cambios)
            if st2 not in (200, 201):
                msg = res2.get("message") if isinstance(res2, dict) else res2
                return {"error": f"nodo {res['node_id']} creado, pero no se pudo "
                                 f"configurar: [{st2}] {msg}"}
            if isinstance(res2, dict):
                res = res2
            else:
                res.update(cambios)
        out = core.node_summary(res)
        out["symbol"] = res.get("symbol")
        return out

    if not node:
        return {"error": f"action={action} exige node"}
    try:
        target = client.find_node(pid, node)
    except SystemExit as e:
        return {"error": str(e)}
    nid = target["node_id"]

    if action == "delete":
        st, res = client.delete(f"/v2/projects/{pid}/nodes/{nid}", timeout=120)
        return {"deleted": st in (200, 204), "node": target["name"], "status": st}

    if action == "duplicate":
        st, res = client.post(f"/v2/projects/{pid}/nodes/{nid}/duplicate",
                              {"x": x, "y": y, "name": name}, timeout=180)
        if st not in (200, 201):
            msg = res.get("message") if isinstance(res, dict) else res
            return {"error": f"duplicate falló: [{st}] {msg}"}
        return core.node_summary(res)

    if action == "disk-resize":
        try:
            st, res = client.node_resize_disk(pid, nid, int(size))
        except ConnectionError as e:
            return {"error": str(e)}
        if st not in (200, 201, 204):
            return _err_msg(st, res, "redimensionar disco")
        return {"resized": True, "node": target["name"], "size_mb": size, "detail": res}

    if action == "links":
        try:
            links = client.node_links(pid, nid)
        except ConnectionError as e:
            return {"error": str(e)}
        links, list_error = _verified_list(client, f"/v2/projects/{pid}/nodes/{nid}/links",
                                           links, "listar enlaces del nodo")
        return list_error if list_error else links

    if action == "idlepc":
        try:
            st, res = client.node_idlepc(pid, nid, proposals)
        except ConnectionError as e:
            return {"error": str(e)}
        if st != 200:
            return _err_msg(st, res, "obtener idlepc")
        return {"node": target["name"], "proposals": proposals, "idlepc": res}

    if action in ("update", "switch"):
        NODE_LEVEL = {"name", "console", "console_type", "x", "y", "z", "symbol", "locked"}
        body: dict = {}
        props = dict(properties or {})
        # claves de nodo que no son propiedades: si viajan en `properties` la API
        # responde 200 y no cambia nada (pasa con `console`)
        for k in list(props):
            if k in NODE_LEVEL:
                body[k] = props.pop(k)
        if props:
            body["properties"] = props
        if ports_mapping is not None:
            if action == "switch":
                ports_mapping = [
                    dict(p, port_number=i) if "port_number" not in p else p
                    for i, p in enumerate(ports_mapping)
                ]
            body.setdefault("properties", {})["ports_mapping"] = ports_mapping
        if symbol:
            body["symbol"] = symbol
        if name:
            body["name"] = name
        if not body:
            return {"error": "update sin cambios: pasa properties, ports_mapping, symbol o name"}
        st, res = client.put(f"/v2/projects/{pid}/nodes/{nid}", body, timeout=120)
        if st not in (200, 201):
            msg = res.get("message") if isinstance(res, dict) else res
            return {"error": f"update falló: [{st}] {msg}"}
        resultado = res or {}
        return {"updated": True, "node": resultado.get("name", target["name"]),
                "properties": resultado.get("properties", {})}

    if action == "clone_disk":
        src_name = disk_image or (target.get("properties") or {}).get("hda_disk_image")
        if not src_name:
            return {"error": "el nodo no tiene hda_disk_image; pasa disk_image"}
        images_dir = Path(os.path.expanduser("~/GNS3/images/QEMU"))
        src = images_dir / os.path.basename(src_name)
        if not src.exists():
            return {"error": f"no existe el disco origen {src}"}
        dst_name = new_disk or f"{src.stem}-{time.strftime('%H%M%S')}.qcow2"
        dst = images_dir / dst_name
        if dst.exists():
            return {"error": f"ya existe {dst}; elige otro new_disk"}
        qemu_img = shutil.which("qemu-img")
        if qemu_img:
            r = subprocess.run([qemu_img, "convert", "-O", "qcow2", str(src), str(dst)],
                               capture_output=True, text=True)
            if r.returncode != 0:
                return {"error": f"qemu-img convert falló: {r.stderr.strip()[:300]}"}
            modo = "qemu-img convert"
        else:
            shutil.copy2(src, dst)          # copia completa, más lenta pero segura
            modo = "cp"
        st, res = client.put(f"/v2/projects/{pid}/nodes/{nid}",
                             {"properties": {"hda_disk_image": dst_name,
                                             "hda_disk_image_md5sum": "",
                                             "linked_clone": False}}, timeout=120)
        return {"copied": str(dst), "size_mb": round(dst.stat().st_size / 2**20, 1),
                "method": modo, "node": target["name"],
                "repointed": st in (200, 201), "disk": dst_name}

    return _unknown_action(action, ["create", "update", "switch", "delete", "duplicate",
                                    "clone_disk", "disk-resize", "links", "idlepc"])


@mcp.tool
def gns3_upload(path: str, name: Optional[str] = None, compress: bool = True,
                emulator: str = "qemu") -> dict:
    """Sube un disco o imagen (qcow2, iso) al compute local del servidor GNS3: Úsala para
    portar un disco ya instalado; no toca nodos ni proyectos. **Escritura** en el compute.

    Con `compress` un qcow2 pasa por `qemu-img convert -c` (2,3 GB → ~500 MB) antes de
    subir; es lo que hace viable portar un pfSense ya instalado por red. Verifica al
    final que el nombre aparece en la lista de imágenes del compute.
    """
    src = Path(path).expanduser()
    if not src.is_file():
        return {"error": f"no existe {src}"}
    target_name = name or src.name
    payload = src
    tmp = None
    if compress and src.suffix.lower() == ".qcow2":
        qemu_img = shutil.which("qemu-img")
        if qemu_img:
            fd, tmp_name = tempfile.mkstemp(prefix="upload-", suffix=".qcow2")
            os.close(fd)                    # qemu-img trabaja sobre la ruta, no el descriptor
            tmp = Path(tmp_name)
            r = subprocess.run([qemu_img, "convert", "-c", "-O", "qcow2", str(src), str(tmp)],
                               capture_output=True, text=True)
            if r.returncode == 0:
                payload = tmp
    client = _client()
    data = payload.read_bytes()
    try:
        st, res = client.compute_write_file("local", emulator, target_name, data)
    except ConnectionError as e:
        return {"error": str(e)}
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)
    if st not in (200, 201, 204):
        msg = res.get("message") if isinstance(res, dict) else res
        return {"error": f"subida falló: [{st}] {msg}"}
    listed = [i.get("filename") for i in client.qemu_images()] if emulator == "qemu" else []
    return {"uploaded": target_name, "from": str(src), "bytes_sent": len(data),
            "compressed": payload != src, "verified_in_server": target_name in listed,
            "images": listed if not listed or target_name in listed else listed[:30]}


def _note_svg(text: Optional[str], width: int, height: int, color: str) -> str:
    """SVG de la nota del canvas (2.2.61 rechaza width/height como campos aparte)."""
    esc = (text or "").replace("&", "&amp;").replace("<", "&lt;")
    return (
        f'<svg width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
        f'xmlns="http://www.w3.org/2000/svg">'
        f'<rect width="{width}" height="{height}" fill="none" stroke="{color}" '
        f'stroke-width="2" rx="6"/>'
        f'<text x="8" y="{min(22, height-8)}" font-size="14" fill="{color}">'
        f'{esc}</text></svg>'
    )


@mcp.tool
def gns3_drawings(
    action: str = "list",
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
    x: Optional[int] = None,
    y: Optional[int] = None,
    text: Optional[str] = None,
    width: int = 220,
    height: int = 60,
    color: Optional[str] = None,
    rotation: int = 0,
    drawing_id: Optional[str] = None,
) -> Any:
    """Anotaciones del canvas: action=list|text|rect|update|clear|delete. Úsala para dejar el
    direccionamiento del enunciado escrito en el proyecto.
    **Mixta**: list/text leen; rect/update/clear/delete escriben.

    Sirve para dejar el direccionamiento del enunciado escrito en el proyecto (el
    profesor lo ve al corregir) sin añadir nodos que ocupan consola.

    update — por `drawing_id`: mueve (`x`, `y`) y/o reescribe `text` y `color`. Conserva
             el tamaño y el texto que ya tenía la nota si no se pasan.
    """
    client = _client()
    proj, err = _pid_or_error(client, project_id, project_name)
    if err:
        return err
    pid = proj["project_id"]
    action = action.lower()

    if action == "list":
        try:
            res = client.json_list_or_die(f"/v2/projects/{pid}/drawings", "drawings")
        except (ConnectionError, RuntimeError) as e:
            return {"error": str(e)}
        return res

    if action == "clear":
        try:
            res = client.json_list_or_die(f"/v2/projects/{pid}/drawings", "drawings")
        except (ConnectionError, RuntimeError) as e:
            return {"error": str(e)}
        borrados = 0
        for d in res:
            try:
                s2, _ = client.drawing_delete(pid, d["drawing_id"])
            except ConnectionError as e:
                return {"error": str(e), "deleted": borrados, "of": len(res)}
            borrados += 1 if s2 in (200, 204) else 0
        return {"deleted": borrados, "of": len(res)}

    if action == "delete":
        if not drawing_id:
            return {"error": "action=delete exige drawing_id"}
        try:
            st, res = client.drawing_delete(pid, drawing_id)
        except ConnectionError as e:
            return {"error": str(e)}
        out = {"deleted": st in (200, 204), "drawing_id": drawing_id}
        if not out["deleted"]:
            out.update(_err_msg(st, res, "borrar drawing"))
        return out

    if action == "update":
        if not drawing_id:
            return {"error": "action=update exige drawing_id"}
        try:
            st, cur = client.get(f"/v2/projects/{pid}/drawings/{drawing_id}")
        except ConnectionError as e:
            return {"error": str(e)}
        if st != 200 or not isinstance(cur, dict):
            return {"error": f"drawing no encontrado: {drawing_id}", "detail": cur}
        body: dict = {}
        if x is not None:
            body["x"] = x
        if y is not None:
            body["y"] = y
        if text is not None or color is not None:
            svg = str(cur.get("svg") or "")
            mw = re.search(r'width="(\d+)"', svg)
            mh = re.search(r'height="(\d+)"', svg)
            mt = re.search(r"<text[^>]*>(.*?)</text>", svg, re.S)
            mc = re.search(r'stroke="([^"]+)"', svg)
            old_text = html.unescape(mt.group(1)) if mt else ""
            new_text = text if text is not None else old_text
            body["svg"] = _note_svg(new_text,
                                    int(mw.group(1)) if mw else width,
                                    int(mh.group(1)) if mh else height,
                                    color or (mc.group(1) if mc else "#ffffff"))
        if not body:
            return {"error": "update sin cambios: pasa x, y, text o color"}
        try:
            st, res = client.drawing_update(pid, drawing_id, body)
        except ConnectionError as e:
            return {"error": str(e)}
        if st not in (200, 201):
            return _err_msg(st, res, "actualizar drawing")
        got = res if isinstance(res, dict) else {}
        return {"updated": True, "drawing_id": drawing_id,
                "x": got.get("x", body.get("x")), "y": got.get("y", body.get("y")),
                "text": new_text if "svg" in body else None, "drawing": res}

    if action in ("text", "rect"):
        if action == "text" and text is None:
            return {"error": "action=text exige text"}
        body = {
            "x": x if x is not None else 0, "y": y if y is not None else 0, "z": 0,
            "rotation": rotation,          # 2.2.61 rechaza width/height aquí
            "svg": _note_svg(text, width, height, color or "#ffffff"),
        }
        try:
            st, res = client.drawing_create(pid, body)
        except ConnectionError as e:
            return {"error": str(e)}
        if st not in (200, 201):
            return _err_msg(st, res, "crear drawing")
        return {"created": True, "drawing_id": (res or {}).get("drawing_id"), "text": text}

    return _unknown_action(action, ["list", "text", "rect", "update", "clear", "delete"])


@mcp.tool
def gns3_drawing_get(
    drawing_id: str,
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
) -> Any:
    """Detalle de UN dibujo (posición, rotación y SVG): sólo lectura. Úsala cuando ya tienes
    el id y necesitas el SVG completo, p. ej. para calcular tamaño o color antes de
    actualizarlo; para el listado o el update usa `gns3_drawings`.

    drawing_id — id completo tal como lo devuelve `gns3_drawings` (no admite prefijo).
    El proyecto se resuelve por `project_id` o `project_name`; sin ninguno, el único abierto.
    """
    client = _client()
    proj, err = _pid_or_error(client, project_id, project_name)
    if err:
        return err
    pid = proj["project_id"]
    try:
        st, res = client.drawing_get(pid, drawing_id)
    except ConnectionError as e:
        return {"error": str(e)}
    return res if st == 200 else _err_msg(st, res, "detalle del dibujo")


@mcp.tool
def gns3_project_io(
    action: str = "export",
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
    path: Optional[str] = None,
    name: Optional[str] = None,
    open_after: bool = True,
) -> Any:
    """Export/import/duplicate/load de un proyecto (.gns3p): Úsala para mover o clonar un lab
    completo; para un nodo o un fichero suelto hay tools específicas.
    **Mixta**: export lee; import/duplicate/load escriben en el servidor.

    export    — descarga a `path` o ~/GNS3/exports/<nombre>-<fecha>.gns3p (para el examen:
                un proyecto esqueleto que se restaura en el servidor del aula).
    import    — sube un .gns3p; con `name` lo renombra y `open_after` lo abre.
    duplicate — duplica el proyecto mediante la API con `name` nuevo.
    load      — carga un proyecto desde una ruta del servidor (`path`).
    """
    action = action.lower()
    client = _client()
    if action == "load":
        if not path:
            return {"error": "action=load exige path"}
        try:
            st, res = client.project_load(path)
        except ConnectionError as e:
            return {"error": str(e)}
        return res if st in (200, 201) else _err_msg(st, res, "cargar proyecto")
    if action == "import":
        # import crea un proyecto nuevo: no exige un proyecto previo.
        if not path:
            return {"error": "action=import exige path"}
        src = Path(path).expanduser()
        if not src.is_file():
            return {"error": f"no existe {src}"}
        body = src.read_bytes()
        new_name = name
        nuevo = str(uuid.uuid4())
        st, res = client.req("POST", f"/v2/projects/{nuevo}/import", data=body,
                             ctype="application/gns3project", timeout=600)
        if st not in (200, 201):
            msg = res.get("message") if isinstance(res, dict) else res
            return {"error": f"import falló: [{st}] {msg}"}
        imported_name = res.get("name") if isinstance(res, dict) else None
        if new_name:
            client.put(f"/v2/projects/{nuevo}", {"name": new_name})
        opened = False
        if open_after:
            s2, _ = client.post(f"/v2/projects/{nuevo}/open", timeout=300)
            opened = s2 in (200, 201)
        return {"project_id": nuevo, "name": new_name or imported_name,
                "kb": round(len(body) / 1024), "opened": opened,
                "nodes": len(client.nodes(nuevo)) if opened else None}
    proj, err = _pid_or_error(client, project_id, project_name)
    if err:
        return err
    pid = proj["project_id"]

    def _export_bytes(stop_nodes: bool = True):
        """Exporta el proyecto, parando los nodos si hace falta.

        GNS3 devuelve 409 «Project must be stopped in order to export it» con nodos
        arrancados; se paran, se exporta y se vuelven a arrancar los que estaban.
        """
        estaban: list[str] = []
        restart_failed: list[str] = []
        try:
            if stop_nodes:
                for n in client.nodes(pid):
                    if n.get("status") != "started":
                        continue
                    nid = n["node_id"]
                    try:
                        st_stop, _ = client.post(
                            f"/v2/projects/{pid}/nodes/{nid}/stop", timeout=180)
                        parado = st_stop in (200, 201, 204)
                    except (ConnectionError, RuntimeError):
                        parado = False
                    # Solo se rearranca lo que de verdad se paró.
                    if parado:
                        estaban.append(nid)
                if estaban:
                    time.sleep(1)
            st, body = client.get(f"/v2/projects/{pid}/export", raw=True, timeout=300)
        finally:
            # Rearranque por nodo, aislado: un fallo no impide rearrancar los demás.
            for nid in estaban:
                try:
                    st_start, _ = client.post(
                        f"/v2/projects/{pid}/nodes/{nid}/start", timeout=180)
                    if st_start not in (200, 201, 204):
                        restart_failed.append(nid)
                except (ConnectionError, RuntimeError):
                    restart_failed.append(nid)
        if st != 200 or not isinstance(body, bytes) or not body.startswith(b"PK"):
            raise RuntimeError(f"export falló: [{st}] {body[:200]!r}")
        if restart_failed:
            raise RuntimeError(
                "export ok pero no se pudo rearrancar: " + ", ".join(restart_failed))
        return body

    if action == "export":
        if not path:
            out_dir = Path(os.path.expanduser("~/GNS3/exports"))
            out_dir.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^\w.-]+", "-", proj["name"])
            path = str(out_dir / f"{safe}-{time.strftime('%Y%m%d-%H%M')}.gns3p")
        dest = Path(path).expanduser()
        dest.parent.mkdir(parents=True, exist_ok=True)
        body = _export_bytes()
        dest.write_bytes(body)
        return {"path": str(dest), "kb": round(len(body) / 1024), "project": proj["name"]}

    if action == "duplicate":
        try:
            st, res = client.project_duplicate(pid, name)
        except ConnectionError as e:
            return {"error": str(e)}
        return res if st in (200, 201) else _err_msg(st, res, "duplicar proyecto")

    return _unknown_action(action, ["export", "import", "duplicate", "load"])


@mcp.tool
def gns3_project_stats(
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
) -> Any:
    """Estadísticas reales de un proyecto (nodos, enlaces y recursos): Úsala para un recuento
    antes de entregar; el detalle nodo a nodo está en `gns3_topology`. **Lectura**."""
    pid, _ = _resolve_project(project_id, project_name)
    if not pid:
        return _project_missing(project_id, project_name)
    try:
        st, res = _client().project_stats(pid)
    except ConnectionError as e:
        return {"error": str(e)}
    return res if st == 200 else _err_msg(st, res, "obtener estadísticas del proyecto")


@mcp.tool
def gns3_project_files(
    action: str,
    path: str,
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
    content: Optional[str] = None,
) -> Any:
    """Ficheros del proyecto: action=get|put sobre `path`. Úsala para ficheros del proyecto;
    para el directorio de un nodo usa `gns3_node_files`.
    **Mixta**: get lee; put escribe `content` en crudo.

    get devuelve el contenido; put escribe `content` en crudo dentro del proyecto.
    """
    action = action.lower()
    if action not in ("get", "put"):
        return _unknown_action(action, ["get", "put"])
    if not path:
        return {"error": "path es obligatorio"}
    if action == "put" and content is None:
        return {"error": "action=put exige content"}
    client = _client()
    proj, err = _pid_or_error(client, project_id, project_name)
    if err:
        return err
    pid = proj["project_id"]
    try:
        if action == "get":
            got = client.project_file_read(pid, path)
            if isinstance(got, dict) and got.get("error"):
                return {"path": path, **got}
            return {"project": proj["name"], "path": path, "content": got}
        st, res = client.project_file_write(pid, path, content)
    except ConnectionError as e:
        return {"error": str(e)}
    if st not in (200, 201, 204):
        return _err_msg(st, res, "escribir fichero del proyecto")
    return {"written": True, "project": proj["name"], "path": path, "detail": res}


@mcp.tool
def gns3_project_file_list(
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
    prefix: Optional[str] = None,
    compute_id: str = "local",
) -> Any:
    """Lista los ficheros del proyecto sin adivinar rutas: Úsala antes de
    `gns3_project_files`, que lee o escribe una ruta concreta. **Lectura**.

    Devuelve `path`, `type`, `size` (si el servidor lo incluye) y `md5sum`; `prefix`
    filtra por prefijo de ruta.
    """
    client = _client()
    proj, err = _pid_or_error(client, project_id, project_name)
    if err:
        return err
    try:
        return client.project_file_list(proj["project_id"], compute_id=compute_id,
                                        prefix=prefix)
    except ConnectionError as e:
        return {"error": str(e)}


def _pat_match(value: Any, pattern: Optional[str]) -> bool:
    """Coincidencia por glob si el patrón lo parece, por subcadena si no."""
    if not pattern:
        return True
    val, pat = str(value or "").lower(), pattern.lower()
    if any(ch in pat for ch in "*?["):
        return fnmatch.fnmatch(val, pat)
    return pat in val


@mcp.tool
def gns3_compute(
    cid: str = "local",
    action: str = "info",
    body: Optional[dict] = None,
    emulator: Optional[str] = None,
    operation: Optional[str] = None,
    confirm: bool = False,
) -> Any:
    """Computes: action=info|list|add|update|delete|ports|idlepc|call. Úsala para gestionar
    computes y sus llamadas; para CPU/RAM usa `gns3_statistics`.
    **Mixta**: info/list/ports/idlepc leen; add/update/delete y call con `body` escriben
    (update, delete y call con body exigen `confirm=True`).

    info es el comportamiento original. add/update reciben `body`; update y delete
    exigen `confirm=True`. call invoca `/computes/{cid}/{emulator}/{operation}`;
    si lleva `body` (POST) también exige confirmación.
    """
    action = action.lower()
    valid = ["info", "list", "add", "update", "delete", "ports", "idlepc", "call"]
    if action not in valid:
        return _unknown_action(action, valid)
    if action in ("update", "delete") and not confirm:
        return {"error": f"{action} de compute exige confirm=True"}
    if action in ("add", "update") and not isinstance(body, dict):
        return {"error": f"{action} exige body (dict)"}
    if action == "call":
        if not (emulator and operation):
            return {"error": "call exige emulator y operation"}
        if body is not None and not confirm:
            return {"error": "call con body exige confirm=True"}
    client = _client()
    try:
        if action == "list":
            return client.json_list_or_die("/v2/computes", "computes")
        if action == "info":
            info = client.compute(cid)
            if info:
                return info
            st, body = client.get(f"/v2/computes/{cid}")
            if st != 200:
                return _err_msg(st, body, "obtener compute")
            return {"error": f"compute no encontrado: {cid}"}
        if action == "add":
            st, res = client.compute_create(body)
            what = "crear compute"
        elif action == "update":
            st, res = client.compute_update(cid, body)
            what = "actualizar compute"
        elif action == "delete":
            st, res = client.compute_delete(cid)
            return {"deleted": st in (200, 204), "compute_id": cid,
                    **({} if st in (200, 204) else _err_msg(st, res, "borrar compute"))}
        elif action == "ports":
            st, res = client.compute_ports(cid)
            what = "obtener puertos del compute"
        elif action == "idlepc":
            st, res = client.compute_auto_idlepc(cid)
            what = "calcular idlepc del compute"
        else:
            st, res = client.compute_action(cid, emulator, operation, body)
            what = f"invocar {emulator}/{operation}"
    except (ConnectionError, RuntimeError) as e:
        return {"error": str(e)}
    ok = st in (200, 201, 204)
    return (res if res is not None else {"ok": True}) if ok else _err_msg(st, res, what)


@mcp.tool
def gns3_compute_endpoint(
    compute_id: str = "local",
    emulator: str = "qemu",
    action: str = "binaries",
) -> Any:
    """Resuelve la URL directa de una acción del compute sin descargarla: Úsala para
    obtener el endpoint de un compute remoto; para invocar la ruta usa `gns3_compute`.
    **Lectura** (no llama a la URL resuelta; el handler es experimental y puede cambiar).
    """
    if not compute_id or not emulator or not action:
        return {"error": "compute_id, emulator y action son obligatorios"}
    client = _client()
    try:
        st, res = client.compute_endpoint(compute_id, emulator, action)
    except ConnectionError as e:
        return {"error": str(e)}
    if st != 200:
        return _api_error(st, res, "resolver endpoint del compute")
    url = res.get("endpoint") if isinstance(res, dict) else None
    if not url:
        return {"error": "la API no devolvió endpoint", "detail": res}
    return {"compute_id": compute_id, "emulator": emulator, "action": action,
            "endpoint": url}


@mcp.tool
def gns3_compute_download(
    compute_id: str = "local",
    emulator: str = "qemu",
    action: str = "binaries",
    out: str = "",
    force: bool = False,
) -> Any:
    """Baja un pcap o una imagen del compute por su URL directa: Úsala cuando el proxy
    de `gns3_compute` devuelve 500 con cuerpo binario; para sólo resolver la URL usa
    `gns3_compute_endpoint`. **Lectura** del compute y **escritura** en `out`
    (no sobrescribe sin `force=True`).
    """
    if not compute_id or not emulator or not action:
        return {"error": "compute_id, emulator y action son obligatorios"}
    if not out:
        return {"error": "out es obligatorio (fichero de destino)"}
    client = _client()
    try:
        return client.compute_download(compute_id, emulator, action, out, force=force)
    except (core.ComputeDownloadError, OSError, ValueError) as e:
        return {"error": str(e), "compute_id": compute_id}


@mcp.tool
def gns3_statistics() -> Any:
    """Estadísticas de uso de cada compute (CPU, disco, RAM y swap): Úsala para ver carga
    antes de arrancar nodos; versión y computes conectados están en `gns3_status`.
    **Lectura**."""
    client = _client()
    try:
        stats = client.statistics()
    except ConnectionError as e:
        return {"error": str(e)}
    stats, list_error = _verified_list(client, "/v2/statistics", stats, "listar estadísticas")
    return list_error if list_error else stats


@mcp.tool
def gns3_symbols(
    pattern: Optional[str] = None,
    action: str = "list",
    symbol_id: Optional[str] = None,
    path: Optional[str] = None,
    content: Optional[str] = None,
    confirm: bool = False,
) -> Any:
    """Símbolos: action=list|dimensions|raw|default|upload. Úsala para los iconos del canvas;
    para imágenes de disco usa `gns3_images`. **Mixta**: list/dimensions/raw/default leen;
    upload escribe y sobrescribir exige `confirm=True`.

    list acepta `pattern` (glob o subcadena). dimensions/raw/upload exigen `symbol_id`.
    upload lee `path` o codifica `content`; al sobrescribir exige `confirm=True`.
    """
    action = action.lower()
    if action not in ("list", "dimensions", "raw", "default", "upload"):
        return _unknown_action(action, ["list", "dimensions", "raw", "default", "upload"])
    client = _client()
    try:
        if action == "list":
            syms = client.json_list_or_die("/v2/symbols", "símbolos")
            return [
                {"filename": sym.get("filename"), "symbol_id": sym.get("symbol_id"),
                 "theme": sym.get("theme"), "builtin": sym.get("builtin")}
                for sym in syms
                if _pat_match(sym.get("filename"), pattern) or _pat_match(sym.get("symbol_id"), pattern)
            ]
        if action == "default":
            st, res = client.default_symbols()
            return res if st == 200 else _err_msg(st, res, "obtener símbolos por defecto")
        if not symbol_id:
            return {"error": f"{action} exige symbol_id"}
        if action == "dimensions":
            st, res = client.symbol_dimensions(symbol_id)
            return res if st == 200 else _err_msg(st, res, "obtener dimensiones del símbolo")
        if action == "raw":
            st, raw = client.symbol_raw(symbol_id)
            if st != 200 or not isinstance(raw, bytes):
                return _err_msg(st, raw, "obtener símbolo crudo")
            try:
                return {"symbol_id": symbol_id, "content": raw.decode("utf-8"), "bytes": len(raw)}
            except UnicodeDecodeError:
                return {"symbol_id": symbol_id, "content_base64": base64.b64encode(raw).decode("ascii"),
                        "bytes": len(raw)}
        if path and content is not None:
            return {"error": "upload acepta path o content, no ambos"}
        if not path and content is None:
            return {"error": "upload exige path o content"}
        if not confirm:
            return {"error": "subir un símbolo exige confirm=True"}
        if path:
            src = Path(path).expanduser()
            if not src.is_file():
                return {"error": f"no existe {src}"}
            data = src.read_bytes()
        else:
            data = content.encode("utf-8")
        st, res = client.symbol_raw_upload(symbol_id, data)
    except (ConnectionError, OSError, RuntimeError) as e:
        return {"error": str(e)}
    if st not in (200, 201, 204):
        return _err_msg(st, res, "subir símbolo")
    return {"uploaded": True, "symbol_id": symbol_id, "bytes": len(data), "detail": res}


@mcp.tool
def gns3_appliances(pattern: Optional[str] = None) -> Any:
    """Catálogo de appliances, filtrable por nombre, fabricante o categoría: Úsala para
    elegir qué appliance instalar; lo ya instalado sale en `gns3_templates`.
    **Lectura** (`GET /v2/appliances`); sin `pattern` devuelve todas y recorta cada
    descripción a 300 caracteres."""
    client = _client()
    try:
        apps = client.json_list_or_die("/v2/appliances", "appliances")
    except (ConnectionError, RuntimeError) as e:
        return {"error": str(e)}
    out = []
    for a in apps:
        if not any(_pat_match(a.get(k), pattern)
                   for k in ("name", "product_name", "vendor_name", "category")):
            continue
        out.append({
            "name": a.get("name"),
            "product_name": a.get("product_name"),
            "category": a.get("category"),
            "vendor_name": a.get("vendor_name"),
            "status": a.get("status"),
            "symbol": a.get("symbol"),
            "description": str(a.get("description") or "")[:300],
        })
    return out


@mcp.tool
def gns3_node_action(
    node: str,
    action: str,
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
) -> Any:
    """Arranca, para, reinicia, suspende o reanuda **un** nodo: Úsala para un nodo y para
    comprobar su estado; para todos a la vez usa `gns3_nodes_bulk`.
    **Escritura**: cambia el estado del nodo (no exige confirm).

    action=start|stop|reload|suspend|resume|pause|unpause. `node` acepta nombre, patrón
    o node_id. Devuelve el estado real releído del nodo, no sólo el 200 del POST.
    Para una acción masiva usa `gns3_nodes_bulk`.
    """
    action = action.lower()
    if action not in ("start", "stop", "reload", "suspend", "resume", "pause", "unpause"):
        return _unknown_action(action, ["start", "stop", "reload", "suspend", "resume",
                                        "pause", "unpause"], what="acción de nodo")
    client = _client()
    proj, err = _pid_or_error(client, project_id, project_name)
    if err:
        return err
    try:
        target = client.find_node(proj["project_id"], node)
    except (SystemExit, ConnectionError, RuntimeError) as e:
        return {"error": str(e)}
    try:
        st, res = client.node_action(proj["project_id"], target["node_id"], action)
    except ConnectionError as e:
        return {"error": str(e)}
    if st not in (200, 201):
        return _err_msg(st, res, f"{action} de {target['name']}")
    time.sleep(0.8)
    try:
        detail = client.node_detail(proj["project_id"], target["node_id"])
    except (ConnectionError, RuntimeError) as e:
        return {"node": target["name"], "action": action, "request_ok": True,
                "status": None, "error": str(e)}
    return {"node": target["name"], "node_id": target["node_id"], "action": action,
            "request_ok": True, "status": detail.get("status")}


@mcp.tool
def gns3_command_line(
    node: str,
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
) -> Any:
    """Línea de comandos con la que arranca el nodo (QEMU/dynamips/IOU): Úsala para depurar
    un arranque que no llega a consola. **Lectura**.

    Es `command_line` del detalle del nodo: dice qué binario y qué flags usa, útil para
    depurar un arranque que no llega a consola.
    """
    client = _client()
    proj, err = _pid_or_error(client, project_id, project_name)
    if err:
        return err
    try:
        target = client.find_node(proj["project_id"], node)
    except (SystemExit, ConnectionError, RuntimeError) as e:
        return {"error": str(e)}
    try:
        line = client.node_command_line(proj["project_id"], target["node_id"])
    except (ConnectionError, RuntimeError) as e:
        return {"error": str(e)}
    out: dict = {"node": target["name"], "node_id": target["node_id"], "command_line": line}
    if not line:
        out["detail"] = ("el nodo no expone command_line (sólo qemu, dynamips e iou lo "
                         "tienen; docker, vpcs y los switches no)")
    return out


@mcp.tool
def gns3_gns3vm(
    action: str = "show",
    engine: Optional[str] = None,
    body: Optional[dict] = None,
) -> Any:
    """GNS3 VM: action=show|set|engines|vms. Úsala para la VM remota que ejecuta los nodos;
    para el servidor local usa `gns3_server`. **Mixta**: show/engines/vms leen; set escribe.

    set aplica `body`; vms lista las máquinas virtuales de `engine`.
    """
    action = action.lower()
    if action not in ("show", "set", "engines", "vms"):
        return _unknown_action(action, ["show", "set", "engines", "vms"])
    if action == "set" and not isinstance(body, dict):
        return {"error": "set exige body (dict)"}
    if action == "vms" and not engine:
        return {"error": "vms exige engine"}
    client = _client()
    try:
        if action == "show":
            st, res = client.gns3vm()
            what = "obtener GNS3 VM"
        elif action == "set":
            st, res = client.gns3vm_update(body)
            what = "actualizar GNS3 VM"
        elif action == "engines":
            st, res = client.gns3vm_engines()
            what = "listar motores de GNS3 VM"
        else:
            st, res = client.gns3vm_vms(engine)
            what = "listar máquinas virtuales"
    except ConnectionError as e:
        return {"error": str(e)}
    ok = st in (200, 201, 204)
    return (res if res is not None else {"ok": True}) if ok else _err_msg(st, res, what)


@mcp.tool
def gns3_events_url(project_id: Optional[str] = None, project_name: Optional[str] = None) -> Any:
    """URL del stream WebSocket de notificaciones, global o de un proyecto: Úsala para
    suscribirte tú mismo; para eventos ya decodificados usa `gns3_events`.
    **Lectura**: la URL no lleva credenciales.

    La URL no lleva credenciales. Para suscribirse manualmente, usa
    `websockets.connect(url, additional_headers={"Authorization": "Basic <base64 usuario:contraseña>"})`
    y decodifica cada mensaje como JSON. `gns3_events(action="listen")` hace ambas cosas
    con la configuración local y un timeout estricto.
    """
    pid = None
    if project_id or project_name:
        pid, _ = _resolve_project(project_id, project_name)
        if not pid:
            return _project_missing(project_id, project_name)
    return {"url": _client().notifications_ws_url(pid), "note": "Suscríbete con websockets.connect; "
            "cada mensaje es JSON. Para autenticación HTTP Basic usa additional_headers con "
            "Authorization: Basic <base64 usuario:contraseña>, sin poner secretos en la URL."}


async def _listen_notifications(url: str, seconds: float, auth: tuple[str, str]) -> dict:
    """Escucha eventos reales hasta que vence exactamente el plazo solicitado."""
    token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode("ascii")
    headers = {"Authorization": f"Basic {token}"}
    events: list[Any] = []
    timed_out = False
    error = None
    try:
        async with asyncio.timeout(seconds):
            async with websockets.connect(
                url, additional_headers=headers,
                open_timeout=seconds, close_timeout=seconds,
            ) as ws:
                while True:
                    message = await ws.recv()
                    if isinstance(message, bytes):
                        message = message.decode(errors="replace")
                    try:
                        events.append(json.loads(message))
                    except json.JSONDecodeError:
                        events.append(message)
    except TimeoutError:
        timed_out = True
    except (OSError, websockets.exceptions.WebSocketException) as e:
        error = str(e)
    out = {"url": url, "seconds": seconds, "events": events, "timed_out": timed_out}
    if error:
        out["error"] = error
    return out


@mcp.tool
def gns3_events(action: str = "url", seconds: float = 5) -> Any:
    """Notificaciones WebSocket: action=url|listen. Úsala para ver eventos en vivo sin montar
    el WebSocket; para el histórico REST usa `gns3_notifications`. **Lectura**.

    listen devuelve los eventos JSON recibidos y termina como máximo en `seconds`.
    Usa la autenticación de la configuración local sin exponerla en la URL ni en la salida.
    """
    action = action.lower()
    if action not in ("url", "listen"):
        return _unknown_action(action, ["url", "listen"])
    if action == "url":
        return gns3_events_url()
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return {"error": "seconds debe ser un número positivo"}
    if not 0 < seconds < float("inf"):
        return {"error": "seconds debe ser un número positivo"}
    info = gns3_events_url()
    if not isinstance(info, dict) or info.get("error"):
        return info
    c = _conf()
    auth = (c.get("user", ""), c.get("password", ""))
    return asyncio.run(_listen_notifications(info["url"], seconds, auth))


@mcp.tool
def gns3_notifications(
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
) -> Any:
    """Notificaciones del servidor o de un proyecto concreto: Úsala para el histórico por
    REST; el stream en vivo está en `gns3_events`. **Lectura**."""
    pid = None
    if project_id or project_name:
        pid, _ = _resolve_project(project_id, project_name)
        if not pid:
            return _project_missing(project_id, project_name)
    try:
        st, res = _client().notifications(pid)
    except ConnectionError as e:
        return {"error": str(e)}
    return res if st == 200 else _err_msg(st, res, "obtener notificaciones")


@mcp.tool
def gns3_iou_license(
    action: str = "get",
    body: Optional[dict] = None,
    confirm: bool = False,
) -> Any:
    """Licencia IOU: action=get|set. Úsala solo si el servidor pide licencia IOU.
    **Mixta**: get lee; set exige `body` y `confirm=True`."""
    action = action.lower()
    if action not in ("get", "set"):
        return _unknown_action(action, ["get", "set"])
    if action == "set":
        if not isinstance(body, dict):
            return {"error": "set exige body (dict)"}
        if not confirm:
            return {"error": "actualizar la licencia IOU exige confirm=True"}
    client = _client()
    try:
        st, res = client.iou_license() if action == "get" else client.iou_license_update(body)
    except ConnectionError as e:
        return {"error": str(e)}
    what = "obtener licencia IOU" if action == "get" else "actualizar licencia IOU"
    ok = st in (200, 201, 204)
    return (res if res is not None else {"ok": True}) if ok else _err_msg(st, res, what)


@mcp.tool
def gns3_server(action: str = "version", confirm: bool = False) -> Any:
    """Servidor: action=version|shutdown|reload|debug. Úsala para la versión o para reiniciar
    el servidor; para su estado completo usa `gns3_status`.
    **Mixta**: version lee; shutdown/reload/debug exigen `confirm=True`.

    shutdown, reload y debug exigen `confirm=True` porque cambian el estado del servidor.
    """
    action = action.lower()
    if action not in ("version", "shutdown", "reload", "debug"):
        return _unknown_action(action, ["version", "shutdown", "reload", "debug"])
    if action != "version" and not confirm:
        return {"error": f"{action} del servidor exige confirm=True"}
    client = _client()
    try:
        if action == "version":
            return client.version()
        methods = {"shutdown": client.server_shutdown, "reload": client.server_reload,
                   "debug": client.server_debug}
        st, res = methods[action]()
    except (ConnectionError, RuntimeError) as e:
        return {"error": str(e)}
    ok = st in (200, 201, 204)
    return (res if res is not None else {"ok": True}) if ok else _err_msg(st, res, action)


@mcp.tool
def gns3_emulator(
    action: str = "qemu-capabilities",
    port: Optional[int] = None,
    body: Optional[dict] = None,
    compute_id: str = "local",
    confirm: bool = False,
) -> Any:
    """Emuladores y red local. Úsala para binarios, capacidades, interfaces o imágenes del
    servidor; para compute usa `gns3_compute`.
    action=qemu-binaries|qemu-capabilities|docker-images|interfaces|ports|udp|
    img-binaries|img-config|virtualbox-vms|vmware-vms|vmware-vmnet.
    **Mixta**: todas leen salvo udp, img-config y vmware-vmnet, que escriben
    (img-config y vmware-vmnet exigen `confirm=True`).

    udp reserva un puerto UDP y exige `port`. img-config crea una imagen qemu-img
    con `body` o la actualiza sin `body`; vmware-vmnet crea una interfaz. img-config
    y vmware-vmnet exigen `confirm=True`.
    """
    methods = {
        "qemu-binaries": "qemu_binaries", "qemu-capabilities": "qemu_capabilities",
        "docker-images": "docker_images", "interfaces": "network_interfaces",
        "ports": "network_ports", "img-binaries": "qemu_img_binaries",
        "virtualbox-vms": "virtualbox_vms", "vmware-vms": "vmware_vms",
    }
    action = action.lower()
    valid = list(methods) + ["udp", "img-config", "vmware-vmnet"]
    if action not in valid:
        return _unknown_action(action, valid)
    if action == "udp" and (port is None or not 1 <= port <= 65535):
        return {"error": "udp exige port entre 1 y 65535"}
    if body is not None and not isinstance(body, dict):
        return {"error": "body debe ser un dict"}
    if action == "img-config" and not confirm:
        return {"error": "img-config exige confirm=True"}
    if action == "vmware-vmnet" and not confirm:
        return {"error": "vmware-vmnet exige confirm=True"}
    client = _client()
    try:
        if action == "udp":
            st, res = client.udp_port(port)
        elif action == "img-config":
            st, res = client.qemu_img_config(body)
        elif action == "vmware-vmnet":
            st, res = client.vmware_vmnet(body)
        elif action == "qemu-binaries":
            st, res = client.qemu_binaries(compute_id=compute_id)
        else:
            st, res = getattr(client, methods[action])()
    except ConnectionError as e:
        return {"error": str(e)}
    ok = st in (200, 201, 204)
    return (res if res is not None else {"ok": True}) if ok else _api_error(st, res, action)


# ══════════════════════════════════════════════════════════════════════════════
# Batch e informe: una llamada MCP para varias lecturas y evidencia reproducible.
# ══════════════════════════════════════════════════════════════════════════════
_tool_registry: Optional[dict[str, Any]] = None
_tool_params: dict[Any, dict] = {}


def _scan_tool_functions() -> dict[str, Any]:
    """Funciones Python registradas como tools, sin pasar por el transporte MCP."""
    tools: dict[str, Any] = {}
    for name, fn in list(globals().items()):
        meta = getattr(fn, "__fastmcp__", None)
        if callable(fn) and getattr(meta, "type", None) == "tool":
            tools[getattr(meta, "name", None) or name] = fn
    return tools


def _registered_tool_functions() -> dict[str, Any]:
    """Registro calculado una vez: las tools no cambian después del import."""
    global _tool_registry
    if _tool_registry is None:
        _tool_registry = _scan_tool_functions()
    return _tool_registry


def _tool_parameters(fn: Any) -> dict:
    """Firma de una tool memoizada por función (no cambia en caliente)."""
    params = _tool_params.get(fn)
    if params is None:
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        _tool_params[fn] = params
    return params


def _accepts_tool_arg(params: dict, name: str) -> bool:
    return name in params or any(param.kind == inspect.Parameter.VAR_KEYWORD
                                 for param in params.values())


# Operaciones mutadoras que en el batch exigen "confirm": true, igual que sus equivalentes
# individuales. `None` bloquea todas las acciones de la tool. La confirmación vive en la
# operación del batch, no en `args`.
_BATCH_BLOCKED: dict[str, Optional[set[str]]] = {
    # servidor y compute
    "gns3_server": None,
    "gns3_compute": {"add", "update", "delete", "call"},
    "gns3_gns3vm": {"set"},
    "gns3_emulator": {"udp", "img-config", "vmware-vmnet"},
    "gns3_iou_license": {"set"},
    # proyectos
    "gns3_projects": {"create", "open", "close", "update", "delete"},
    "gns3_project_io": {"import", "duplicate", "load", "delete"},
    "gns3_project_files": {"put"},
    "gns3_node_files": None,  # sin acción propia; se bloquea aparte por `content`
    # nodos
    "gns3_nodes": {"add", "start", "stop", "reload", "suspend", "delete"},
    "gns3_nodes_bulk": None,
    "gns3_node_action": {"start", "stop", "reload", "suspend", "resume", "pause", "unpause"},
    "gns3_node_edit": {"create", "update", "switch", "delete", "duplicate", "clone_disk",
                       "disk-resize"},
    "gns3_template": {"create", "update", "delete", "apply", "duplicate", "base-config"},
    "gns3_upload": None,
    # enlaces y NIO
    "gns3_links": {"add", "update", "delete"},
    "gns3_link_edit": {"add", "delete"},
    "gns3_nio": {"set", "delete"},
    # capturas y snapshots
    "gns3_capture": {"start", "stop"},
    "gns3_port_capture": {"start", "stop"},
    "gns3_snapshots": {"create", "restore", "delete"},
    # consola / monitor
    "gns3_console_control": {"reset", "reset-all"},
    "gns3_monitor": {"type", "key", "cmd", "reset"},
    # canvas
    "gns3_drawings": {"text", "rect", "update", "clear", "delete"},
    # símbolos
    "gns3_symbols": {"upload"},
    # lab
    "gns3_lab": {"apply"},
}

# gns3_node_files no tiene `action`; escribe si lleva `content`.
# gns3_template base-config solo escribe si lleva `content`; sin él lee.


def _batch_block_reason(tool: str, args: dict) -> Optional[str]:
    """Capa de seguridad del batch: la confirmación vive en la operación, no en args."""
    action = str(args.get("action", "")).lower()
    blocked = False
    if tool in _BATCH_BLOCKED:
        allowed = _BATCH_BLOCKED[tool]
        if tool == "gns3_lab":
            # apply sin yes=True no escribe; solo bloquea la aplicación real.
            blocked = action == "apply" and args.get("yes") is True
        elif tool == "gns3_template" and action == "base-config":
            # base-config sin content lee; con content sobrescribe.
            blocked = args.get("content") is not None
        elif tool == "gns3_compute" and action == "call":
            # call con body escribe (POST); sin body solo consulta.
            blocked = args.get("body") is not None
        elif tool == "gns3_node_files":
            blocked = args.get("content") is not None
        else:
            blocked = allowed is None or action in allowed
    if not blocked:
        return None
    suffix = f" (action={action})" if action else ""
    return f"{tool}{suffix} es destructiva y requiere confirm=True en la operación"


def _batch_global_error(message: str, started: float) -> dict:
    wall_ms = int((time.perf_counter() - started) * 1000)
    return {"ok": False, "error": message, "total_ms": wall_ms, "wall_ms": wall_ms,
            "parallel": False, "cache_hits": 0, "results": []}


def _batch_is_read_only(tool: Any, args: Any) -> bool:
    """Clasifica lecturas sin paralelizar acciones que puedan cambiar estado."""
    if not isinstance(tool, str) or not isinstance(args, dict):
        return False
    if tool.startswith(("gns3_status", "gns3_topology", "gns3_templates",
                        "gns3_appliances", "gns3_statistics")):
        return True
    action = str(args.get("action", "")).lower()
    if tool == "gns3_projects":
        return action in ("", "list", "info")
    if tool == "gns3_symbols":
        return action in ("", "list", "dimensions", "raw", "default")
    if tool == "gns3_compute":
        return action in ("", "info", "list", "ports") or (
            action == "call" and args.get("body") is None)
    if tool == "gns3_pfsense":
        return action in ("", "status", "config", "detect")
    return False


def _batch_execute(index: int, operation: Any, registered: dict[str, Any],
                   project_name: Optional[str], read_cache: Optional[dict] = None,
                   cache_guard: Optional[threading.Lock] = None,
                   key_guards: Optional[dict] = None) -> dict:
    """Valida y ejecuta una operación, manteniendo el contrato de errores aislados."""
    op_started = time.perf_counter()
    tool = operation.get("tool") if isinstance(operation, dict) else None
    item: dict = {"index": index, "tool": tool, "ok": False, "ms": 0}
    error = None
    result = None

    if not isinstance(operation, dict):
        error = "la operación debe ser un dict con tool y args"
    elif not isinstance(tool, str) or not tool.strip():
        error = "la operación exige tool como cadena no vacía"
    else:
        tool = tool.strip()
        item["tool"] = tool
        args = operation.get("args", {})
        if not isinstance(args, dict):
            error = "args debe ser un dict"
        else:
            fn = registered.get(tool)
            if tool == "gns3_batch":
                error = "gns3_batch no se puede anidar dentro de otro lote"
            elif fn is None:
                error = f"tool no registrada: {tool}"
            else:
                blocked = _batch_block_reason(tool, args)
                if blocked and operation.get("confirm") is not True:
                    error = blocked
                else:
                    call_args = dict(args)
                    params = _tool_parameters(fn)
                    if (project_name is not None and not call_args.get("project_id")
                            and not call_args.get("project_name")
                            and _accepts_tool_arg(params, "project_name")):
                        call_args["project_name"] = project_name
                    if (blocked and operation.get("confirm") is True
                            and _accepts_tool_arg(params, "confirm")):
                        call_args["confirm"] = True
                    def invoke():
                        nonlocal result, error
                        try:
                            result = fn(**call_args)
                        except Exception as e:
                            detail = str(e) or type(e).__name__
                            error = f"{type(e).__name__}: {detail}"
                        else:
                            if isinstance(result, dict) and result.get("error"):
                                error = result["error"]
                            elif isinstance(result, dict) and result.get("ok") is False:
                                error = f"la tool devolvió ok=False: {_literal(result)}"
                            else:
                                item["ok"] = True
                                item["result"] = result

                    cache_key = None
                    if read_cache is not None and _batch_is_read_only(tool, args):
                        cache_key = (tool, json.dumps(call_args, sort_keys=True,
                                                      ensure_ascii=False, default=str))
                        with cache_guard:
                            key_guard = key_guards.setdefault(cache_key, threading.Lock())
                        with key_guard:
                            with cache_guard:
                                cached = read_cache.get(cache_key)
                            if cached and time.monotonic() - cached[0] <= 2.0:
                                result = cached[1]
                                item["ok"] = True
                                item["result"] = result
                                item["cache_hit"] = True
                            else:
                                invoke()
                                if item["ok"]:
                                    with cache_guard:
                                        read_cache[cache_key] = (time.monotonic(), result)
                    else:
                        invoke()

    if error is not None:
        item["error"] = error
    item["ms"] = int((time.perf_counter() - op_started) * 1000)
    return item


@mcp.tool
def gns3_batch(operations: list[dict], stop_on_error: bool = False,
               project_name: Optional[str] = None) -> dict:
    """Ejecuta hasta 20 tools registradas en una llamada, con errores aislados. Úsala para
    agrupar lecturas y ahorrar llamadas MCP; no la uses para escrituras en cadena.
    **Mixta**: paraleliza solo lecturas; las destructivas exigen "confirm": true.

    Cada operación es `{"tool": "gns3_exec", "args": {...}}`. `project_name` se
    inyecta en las tools que lo admitan si la operación no fija proyecto. Las tools
    destructivas exigen `"confirm": true` en la operación; sin eso se bloquean antes
    de llamar a la función. Las lecturas contiguas se paralelizan y las consultas
    idénticas se reutilizan durante 2 s dentro del lote (`cache_hits`). Los efectos
    se ejecutan en orden secuencial. `stop_on_error=True` mantiene el lote secuencial
    para detenerse antes de adelantar operaciones a un fallo.
    """
    started = time.perf_counter()
    if not isinstance(operations, list):
        return _batch_global_error("operations debe ser una lista de dicts", started)
    if len(operations) > 20:
        return _batch_global_error(
            f"gns3_batch admite un máximo de 20 operaciones; recibidas {len(operations)}", started)

    registered = _registered_tool_functions()
    prepared = []
    for index, operation in enumerate(operations):
        tool = operation.get("tool") if isinstance(operation, dict) else None
        args = operation.get("args", {}) if isinstance(operation, dict) else {}
        prepared.append((index, operation, _batch_is_read_only(tool, args)))

    results: list[dict] = []
    parallel = False
    read_cache: dict = {}
    cache_guard = threading.Lock()
    key_guards: dict = {}
    offset = 0
    while offset < len(prepared):
        read_only = prepared[offset][2]
        end = offset + 1
        while end < len(prepared) and prepared[end][2] == read_only:
            end += 1
        group = prepared[offset:end]
        if read_only and not stop_on_error and len(group) > 1:
            parallel = True
            with ThreadPoolExecutor(max_workers=len(group)) as pool:
                futures = [pool.submit(_batch_execute, index, operation, registered,
                                       project_name, read_cache, cache_guard, key_guards)
                           for index, operation, _ in group]
                group_results = [future.result() for future in futures]
        else:
            group_results = []
            for index, operation, _ in group:
                item = _batch_execute(index, operation, registered, project_name,
                                      read_cache, cache_guard, key_guards)
                group_results.append(item)
                if stop_on_error and not item["ok"]:
                    break
        results.extend(group_results)
        if stop_on_error and any(not item["ok"] for item in group_results):
            break
        if not read_only:
            with cache_guard:
                read_cache.clear()
        offset = end

    wall_ms = int((time.perf_counter() - started) * 1000)
    cache_hits = sum(1 for item in results if item.get("cache_hit"))
    return {"ok": all(item["ok"] for item in results), "total_ms": wall_ms,
            "wall_ms": wall_ms, "parallel": parallel, "cache_hits": cache_hits,
            "results": results}


def _literal(value: Any) -> str:
    """Representación literal de un dato o error para el informe."""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        return str(value)


def _redact_informe(text: str) -> str:
    """Evita credenciales y rutas de usuarios en el Markdown generado."""
    try:
        conf = _conf()
    except Exception:
        conf = {}
    secrets = []
    for key in ("user", "password"):
        value = str(conf.get(key) or "")
        if value:
            secrets.append(value)
    # Secretos más largos primero: una contraseña que contiene el usuario no deja residuo.
    for value in sorted(set(secrets), key=len, reverse=True):
        text = text.replace(value, "[redactado]")
    text = re.sub(r"(?i)\b(?:https?|wss?)://[^/@\s]+@", lambda m: m.group(0).split("://", 1)[0] + "://", text)
    text = re.sub(r"(?i)\bBasic\s+[A-Za-z0-9+/=]{8,}", "Basic [redactado]", text)
    text = re.sub(r"(?i)/(?:home|users)/[^/\s]+", "~", text)
    text = re.sub(r"(?i)[a-z]:[\\/]users[\\/][^\\/\s]+", "~", text)
    text = re.sub(r"(?<!\w)/root(?=[\\/\s]|$)", "~", text)
    return text


def _md_cell(value: Any) -> str:
    return str(value if value is not None else "—").replace("|", "\\|").replace("\n", " ")


def _select_informe_project(project_name: Optional[str], projects: Any) -> tuple[Optional[dict], Optional[str]]:
    """Selecciona por nombre/id exacto, o el único proyecto abierto; nunca adivina."""
    if not isinstance(projects, list):
        return None, f"no se pudieron listar los proyectos: {_literal(projects)}"
    if project_name:
        by_id = [p for p in projects if isinstance(p, dict) and p.get("project_id") == project_name]
        if len(by_id) == 1:
            return by_id[0], None
        hits = [p for p in projects if isinstance(p, dict)
                and str(p.get("name", "")).casefold() == project_name.casefold()]
        if len(hits) == 1:
            return hits[0], None
        available = ", ".join(str(p.get("name") or p.get("project_id") or "?")
                              for p in projects if isinstance(p, dict)) or "(ninguno)"
        if len(hits) > 1:
            return None, f"'{project_name}' es ambiguo: hay {len(hits)} proyectos con ese nombre. Disponibles: {available}"
        return None, f"proyecto no encontrado: {project_name}. Disponibles: {available}"
    opened = [p for p in projects if isinstance(p, dict) and p.get("status") == "opened"]
    if len(opened) == 1:
        return opened[0], None
    if len(opened) > 1:
        names = ", ".join(str(p.get("name") or p.get("project_id") or "?") for p in opened)
        return None, f"hay {len(opened)} proyectos abiertos; indica project_name. Abiertos: {names}"
    return None, "no hay proyectos abiertos; indica project_name"


def _read_informe_topology(project: dict) -> dict:
    """Lee nodos y enlaces sin abrir el proyecto ni cambiar el estado del servidor."""
    pid = project.get("project_id")
    name = project.get("name") or pid
    topology: dict = {"nodes": None, "links": None, "nodes_error": None, "links_error": None}
    try:
        nodes = _api("GET", f"/v2/projects/{pid}/nodes")
    except Exception as e:
        nodes = {"error": f"{type(e).__name__}: {e}"}
    if isinstance(nodes, list):
        topology["nodes"] = nodes
    else:
        topology["nodes_error"] = f"no se pudieron leer los nodos de {name}: {_literal(nodes)}"
    try:
        links = _api("GET", f"/v2/projects/{pid}/links")
    except Exception as e:
        links = {"error": f"{type(e).__name__}: {e}"}
    if isinstance(links, list):
        topology["links"] = links
    else:
        topology["links_error"] = f"no se pudieron leer los enlaces de {name}: {_literal(links)}"
    return topology


def _informe_doctor(status: Any, project: Optional[dict], selection_error: Optional[str],
                    topology: dict) -> tuple[list[str], list[str]]:
    """Comprobaciones de doctor realizables con lectura de API y estado local."""
    findings: list[str] = []
    pending: list[str] = [
        "Conectividad extremo a extremo: ping y porcentaje de pérdida de paquetes.",
        "Rutas, VLAN y NAT efectivos dentro de los nodos.",
        "Salida de comandos y prompts de consola: el informe no ejecuta comandos en los nodos.",
        "Capturas OCR/HMP y pcaps, si forman parte de la verificación del laboratorio.",
    ]

    if not isinstance(status, dict):
        findings.append(f"no se pudo leer el estado del servidor: {_literal(status)}")
    elif not status.get("running"):
        findings.append(f"servidor no disponible: {_literal(status.get('detail', status.get('error', 'sin detalle')))}")
    else:
        if not status.get("version"):
            findings.append("versión del servidor no disponible")
        computes = status.get("computes")
        if isinstance(computes, list):
            for compute in computes:
                if isinstance(compute, dict) and not compute.get("connected"):
                    findings.append(f"compute {compute.get('name') or compute.get('id') or '?'} desconectado")
            if not computes:
                pending.append("No se listaron computes; no se pudo comprobar su conexión.")
        else:
            findings.append(f"no se pudieron leer los computes: {_literal(computes)}")
            pending.append("Comprobar los computes cuando la API devuelva una lista válida.")
        if status.get("error"):
            findings.append(f"error al leer computes: {_literal(status['error'])}")

    if selection_error:
        findings.append(selection_error)
        pending.append(f"Seleccionar y leer la topología del proyecto: {selection_error}")
    elif project and project.get("status") != "opened":
        findings.append(f"proyecto {project.get('name') or project.get('project_id')} cerrado")

    nodes = topology.get("nodes")
    if not isinstance(nodes, list):
        detail = topology.get("nodes_error") or "topología no disponible"
        findings.append(detail)
        pending.append(f"Comprobar estados, discos, NAT y monitor HMP de los nodos: {detail}")
    else:
        stopped = [str(n.get("name") or n.get("node_id") or "?") for n in nodes
                   if isinstance(n, dict) and n.get("status") != "started"]
        if stopped:
            findings.append("nodos no arrancados: " + ", ".join(stopped))
            pending.append("Arrancar y verificar los nodos detenidos: " + ", ".join(stopped))
        if not any(isinstance(n, dict) and n.get("node_type") == "nat" for n in nodes):
            findings.append("sin nodo NAT: la WAN se quedará sin IP")

        disks: dict[str, list[str]] = {}
        for node in nodes:
            if not isinstance(node, dict):
                continue
            name = str(node.get("name") or node.get("node_id") or "?")
            props = node.get("properties") or {}
            disk = props.get("hda_disk_image") if isinstance(props, dict) else None
            if disk:
                disks.setdefault(str(disk), []).append(name)
            warning = core.pfsense_console_warning(
                node, (project or {}).get("name") or (project or {}).get("project_id") or "")
            if warning:
                findings.append(f"AVISO: {warning}")
            if node.get("node_type") == "qemu" and node.get("status") == "started":
                try:
                    monitor = core.find_monitor_port(node.get("node_id"), disk)
                except Exception as e:
                    findings.append(f"{name}: no se pudo comprobar el monitor HMP: {type(e).__name__}: {e}")
                else:
                    if not monitor:
                        findings.append(f"{name}: sin monitor HMP visible")
        for disk, owners in disks.items():
            if len(owners) > 1:
                findings.append(f"disco compartido {disk} entre {', '.join(owners)}")
        if disks:
            try:
                images = _api("GET", "/v2/computes/local/qemu/images")
            except Exception as e:
                images = {"error": f"{type(e).__name__}: {e}"}
            if not isinstance(images, list):
                detail = f"no se pudieron listar las imágenes QEMU: {_literal(images)}"
                findings.append(detail)
                pending.append(f"Comprobar las imágenes de disco: {detail}")
            else:
                available = {str(img.get("filename")) for img in images if isinstance(img, dict)}
                for disk in disks:
                    if disk not in available:
                        findings.append(f"imagen ausente en el servidor: {disk}")

    if topology.get("links_error"):
        findings.append(topology["links_error"])
        pending.append(f"Comprobar los enlaces: {topology['links_error']}")

    if not shutil.which("tesseract"):
        findings.append("sin tesseract: gns3lab shot no puede dar texto")
    try:
        import PIL  # noqa: F401
    except ImportError:
        findings.append("sin Pillow: el screendump queda en PPM")
    try:
        proc = subprocess.run(["systemctl", "is-active", "libvirtd"],
                              capture_output=True, text=True, timeout=5)
        libvirtd = proc.stdout.strip()
    except (OSError, subprocess.SubprocessError) as e:
        pending.append(f"No se pudo comprobar libvirtd: {type(e).__name__}: {e}")
    else:
        if libvirtd != "active":
            findings.append("libvirtd parado: los nodos NAT no arrancan")

    return list(dict.fromkeys(findings)), list(dict.fromkeys(pending))


@mcp.tool
def gns3_informe(project_name: Optional[str] = None, dest: Optional[str] = None) -> dict:
    """Genera un Markdown con estado, topología, hallazgos y pendientes: Úsala para cerrar
    una revisión con evidencia. **Lectura** del lab: solo escribe el fichero local `dest`.

    No abre proyectos, no ejecuta comandos en nodos y no incluye credenciales ni rutas
    de usuarios. Si un dato no se puede leer, el informe recoge el error literal.
    """
    try:
        status = gns3_status()
    except Exception as e:
        status = {"error": f"gns3_status falló: {type(e).__name__}: {e}"}
    try:
        projects = gns3_projects(action="list")
    except Exception as e:
        projects = {"error": f"gns3_projects falló: {type(e).__name__}: {e}"}

    project, selection_error = _select_informe_project(project_name, projects)
    topology = _read_informe_topology(project) if project else {
        "nodes": None, "links": None, "nodes_error": selection_error, "links_error": None,
    }
    findings, pending = _informe_doctor(status, project, selection_error, topology)

    lines = [f"# Informe GNS3 — {time.strftime('%Y-%m-%d %H:%M:%S')}", "", "## Servidor"]
    if isinstance(status, dict):
        lines.append(f"- Estado: {'respondiendo' if status.get('running') else 'no responde'}")
        lines.append(f"- Versión: {_md_cell(status.get('version') or 'no disponible')}")
        if status.get("url"):
            lines.append(f"- URL: {_md_cell(status['url'])}")
        if not status.get("running"):
            lines.append(f"- Error literal: {_literal(status.get('detail', status.get('error', 'sin detalle')))}")
        if status.get("error"):
            lines.append(f"- Error de computes: {_literal(status['error'])}")
        computes = status.get("computes")
        if isinstance(computes, list):
            if computes:
                lines.append("- Computes:")
                for compute in computes:
                    if isinstance(compute, dict):
                        lines.append(f"  - {_md_cell(compute.get('name') or compute.get('id') or '?')}: "
                                     f"{'conectado' if compute.get('connected') else 'desconectado'}")
            else:
                lines.append("- Computes: no se listaron.")
        else:
            lines.append(f"- Computes: error literal: {_literal(computes)}")
    else:
        lines.append(f"- Error literal: {_literal(status)}")

    lines.extend(["", "## Proyectos"])
    if isinstance(projects, list):
        if projects:
            lines.extend(["| Proyecto | ID | Estado |", "|---|---|---|"])
            for proj in projects:
                if isinstance(proj, dict):
                    lines.append(f"| {_md_cell(proj.get('name'))} | {_md_cell(proj.get('project_id'))} | "
                                 f"{_md_cell(proj.get('status'))} |")
        else:
            lines.append("- No hay proyectos.")
    else:
        lines.append(f"- Error literal: {_literal(projects)}")

    lines.extend(["", "## Topología"])
    if selection_error:
        lines.append(f"- Error literal: {selection_error}")
    elif project:
        lines.append(f"- Proyecto: {_md_cell(project.get('name'))} "
                     f"({_md_cell(project.get('status'))})")
        nodes = topology.get("nodes")
        if isinstance(nodes, list):
            lines.append(f"- Nodos: {len(nodes)}; arrancados: "
                         f"{sum(1 for n in nodes if isinstance(n, dict) and n.get('status') == 'started')}")
            if nodes:
                lines.extend(["", "| Nodo | Tipo | Estado | Consola |", "|---|---|---|---|"])
                for node in nodes:
                    if isinstance(node, dict):
                        console = node.get("console")
                        if console is not None and node.get("console_type"):
                            console = f"{console} ({node.get('console_type')})"
                        lines.append(f"| {_md_cell(node.get('name'))} | {_md_cell(node.get('node_type'))} | "
                                     f"{_md_cell(node.get('status'))} | {_md_cell(console)} |")
        else:
            lines.append(f"- Error literal: {topology.get('nodes_error')}")
        links = topology.get("links")
        if isinstance(links, list):
            lines.append(f"- Enlaces: {len(links)}")
            names = {n.get("node_id"): n.get("name") for n in (nodes or []) if isinstance(n, dict)}
            for link in links:
                if not isinstance(link, dict):
                    continue
                ends = []
                for end in link.get("nodes", []):
                    if isinstance(end, dict):
                        ends.append(f"{names.get(end.get('node_id'), end.get('node_id'))}:"
                                    f"{end.get('adapter_number')}/{end.get('port_number')}")
                lines.append(f"  - {' <-> '.join(ends) if ends else _md_cell(link.get('link_id'))}")
        else:
            lines.append(f"- Error literal: {topology.get('links_error')}")

    lines.extend(["", "## Hallazgos de doctor"])
    if findings:
        lines.extend(f"- {finding}" for finding in findings)
    else:
        lines.append("- Sin hallazgos en las comprobaciones automáticas realizadas.")
    lines.extend(["", "## Pendiente de verificar"])
    lines.extend(f"- {item}" for item in pending)
    lines.extend(["", "Este informe no ha ejecutado comandos en los nodos ni operaciones destructivas."])

    content = _redact_informe("\n".join(lines).rstrip() + "\n")
    data = content.encode("utf-8")
    path = Path(dest).expanduser() if dest else Path.home() / "GNS3" / "informes" / f"informe-{time.strftime('%Y%m%d')}.md"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    except OSError as e:
        return {"error": f"no se pudo escribir el informe: {type(e).__name__}: {e}"}
    return {"path": str(path), "bytes": len(data), "content": content}


# ══════════════════════════════════════════════════════════════════════════════
# Resources y prompts: contexto del lab sin llamadas extra.
# ══════════════════════════════════════════════════════════════════════════════
def _resource_json(data: Any) -> str:
    """JSON legible para MCP; las resources nunca imprimen."""
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)


def _resource_project(project: str) -> tuple[Optional[dict], Optional[dict]]:
    """Resuelve por id exacto o nombre exacto, sin elegir entre duplicados."""
    projs = _projects()
    if not isinstance(projs, list):
        detail = projs.get("error", "respuesta no válida") if isinstance(projs, dict) else "respuesta no válida"
        return None, {"error": f"no se pudieron listar los proyectos: {detail}"}
    available = sorted(str(p.get("name") or p.get("project_id") or "") for p in projs)
    by_id = [p for p in projs if p.get("project_id") == project]
    if len(by_id) == 1:
        return by_id[0], None
    hits = [p for p in projs if str(p.get("name", "")).casefold() == project.casefold()]
    if len(hits) == 1:
        return hits[0], None
    names = ", ".join(available) or "(ninguno)"
    if not hits:
        error = f"proyecto no encontrado: {project}. Nombres disponibles: {names}"
        code = "project_not_found"
    else:
        error = f"'{project}' es ambiguo: hay {len(hits)} proyectos con ese nombre. Nombres disponibles: {names}"
        code = "project_ambiguous"
    return None, {"error": error, "code": code, "available_projects": available}


@mcp.resource("gns3://status", mime_type="application/json")
def gns3_resource_status() -> str:
    """Versión, computes y estado actual del servidor GNS3."""
    return _resource_json(gns3_status())


@mcp.resource("gns3://projects", mime_type="application/json")
def gns3_resource_projects() -> str:
    """Proyectos del servidor con id, nombre y estado."""
    projs = gns3_projects(action="list")
    if isinstance(projs, list):
        projs = [{"project_id": p.get("project_id"), "name": p.get("name"),
                  "status": p.get("status")} for p in projs]
    return _resource_json(projs)


@mcp.resource("gns3://templates", mime_type="application/json")
def gns3_resource_templates() -> str:
    """Plantillas del servidor con id, tipo y nombre."""
    tpls = gns3_templates()
    if isinstance(tpls, list):
        tpls = [{"template_id": t.get("template_id"), "type": t.get("type"),
                 "name": t.get("name")} for t in tpls]
    return _resource_json(tpls)


def _resource_project_topology_data(project: str, for_lab: bool = False) -> tuple[Optional[dict], Optional[dict]]:
    """Resumen de nodos y enlaces; ``for_lab`` añade los campos que consume labspec.export."""
    proj, err = _resource_project(project)
    if err:
        return None, err
    pid = proj["project_id"]
    nodes = _api("GET", f"/v2/projects/{pid}/nodes")
    if not isinstance(nodes, list):
        return None, {"error": f"no se pudieron leer los nodos de {proj.get('name')}",
                      "detail": nodes}
    links = _api("GET", f"/v2/projects/{pid}/links")
    if not isinstance(links, list):
        return None, {"error": f"no se pudieron leer los enlaces de {proj.get('name')}",
                      "detail": links}
    names = {n.get("node_id"): n.get("name") for n in nodes}
    node_summaries = []
    for node in nodes:
        summary = {"name": node.get("name"), "type": node.get("node_type"),
                   "status": node.get("status"), "console": node.get("console")}
        if for_lab:
            summary["node_type"] = node.get("node_type")
            properties = node.get("properties") or {}
            if isinstance(properties, dict) and properties.get("adapter_type") is not None:
                summary["properties"] = {"adapter_type": properties.get("adapter_type")}
        node_summaries.append(summary)
    return {
        "project": {"project_id": pid, "name": proj.get("name"), "status": proj.get("status")},
        "nodes": node_summaries,
        "links": [{"link_id": link.get("link_id"),
                   "ends": [{"node": names.get(end.get("node_id"), end.get("node_id")),
                             "adapter": end.get("adapter_number"),
                             "port": end.get("port_number")} for end in link.get("nodes", [])]}
                  for link in links],
    }, None


@mcp.resource("gns3://project/{project}/topology", mime_type="application/json")
def gns3_resource_project_topology(project: str) -> str:
    """Nodos y enlaces de un proyecto, sin abrirlo ni modificar su estado."""
    data, error = _resource_project_topology_data(project)
    return _resource_json(error or data)


@mcp.resource("gns3://lab/desired", mime_type="application/json")
def gns3_resource_lab_desired() -> str:
    """Spec validada y normalizada de la ruta declarada en GNS3_LAB_SPEC."""
    try:
        labspec = _labspec_module()
        desired, error = _lab_desired_spec(labspec)
        return _resource_json(error or desired)
    except Exception as exc:
        return _resource_json(_lab_resource_error(exc))


@mcp.resource("gns3://lab/actual", mime_type="application/json")
def gns3_resource_lab_actual() -> str:
    """Topología resumida del proyecto declarado por GNS3_LAB_SPEC; sólo lectura."""
    try:
        labspec = _labspec_module()
        desired, error = _lab_desired_spec(labspec)
        if error:
            return _resource_json(error)
        topology, error = _resource_project_topology_data(desired["project"], for_lab=True)
        return _resource_json(error or topology)
    except Exception as exc:
        return _resource_json(_lab_resource_error(exc))


@mcp.resource("gns3://lab/diff", mime_type="application/json")
def gns3_resource_lab_diff() -> str:
    """Diferencia deseado/real y plan legible de labspec, sin escribir en GNS3."""
    try:
        labspec = _labspec_module()
        desired, error = _lab_desired_spec(labspec)
        if error:
            return _resource_json(error)
        actual, error = _lab_actual_for_action(labspec, None, desired["project"],
                                               missing_ok=True)
        if error:
            return _resource_json(error)
        differ = getattr(labspec, "diff", None)
        if not callable(differ):
            return _resource_json({"error": "scripts/labspec.py no proporciona diff; falta integrar dclcore"})
        difference = differ(desired, actual)
        if not isinstance(difference, dict):
            return _resource_json({"error": "labspec.diff no devolvió un dict"})
        commands, error = _lab_plan(labspec, desired, actual, None)
        if error:
            return _resource_json(error)
        readable = _lab_readable_plan(labspec, commands, None)
        return _resource_json({**difference, "plan": readable})
    except Exception as exc:
        return _resource_json(_lab_resource_error(exc))


@mcp.prompt(name="gns3-diagnostico", description="Guion para diagnosticar un lab GNS3 sin VNC.")
def gns3_diagnostico(proyecto: str) -> str:
    return f"""Diagnostica el proyecto GNS3 «{proyecto}» sin usar VNC y sin inventar resultados.

1. Ejecuta `gns3lab doctor` y revisa versión, computes, proyecto y hallazgos reales.
2. Lee `gns3://status` y `gns3://projects`. Confirma que «{proyecto}» existe y está abierto.
   Si el nombre es ambiguo, pide el project_id; no elijas un proyecto a ciegas.
3. Lee `gns3://project/<proyecto>/topology`, sustituyendo <proyecto> por el nombre o id
   codificado como URI. Compara la topologia (nodos, estados, consolas y enlaces) con el
   diagnóstico; no descarte un nodo por no aparecer en `status`.
4. Para cada nodo relevante:
   - Consola telnet: usa `gns3_exec` con `project_name` y comandos de solo lectura adecuados
     al sistema (por ejemplo, estado de interfaces, rutas y vecinos). Fija `expect` cuando
     conozcas el prompt; si no, deja que corte por quietud (`idle`), no por sleeps fijos.
   - Pantalla gráfica/QEMU: usa `gns3_monitor(action="text", scale=2, psm=4)` para leer la
     pantalla por OCR; para menús, emplea `action="key"` (`ret`, no `enter`) o `action="type"`; pide `shot` sólo si hace
     falta conservar una captura. El VNC es el último recurso.
5. Verifica conectividad de extremo a extremo con ping desde los clientes hacia su gateway
   y los destinos requeridos. Exige una salida real; un 200 de la API no basta. Comprueba
   porcentaje de pérdida, rutas, VLAN y NAT cuando formen parte del escenario.
6. Resume servidor, proyecto, nodos comprobados, evidencia observada, fallos literales y
   siguiente acción concreta. No incluyas credenciales."""


@mcp.prompt(name="gns3-examen", description="Guion para montar, verificar y portar el lab del examen.")
def gns3_examen(servidor: str = "clase") -> str:
    return f"""Monta y entrega el lab del examen en el servidor «{servidor}».

1. Consulta `~/GNS3/CHULETA.md` como referencia local del escenario. No copies ni reproduzcas
   sus credenciales en prompts, recursos, notas, logs ni respuestas.
2. Comprueba el servidor con `gns3lab --server {servidor} servers` y `doctor`. Lee resources
   de proyectos y plantillas si el MCP está conectado a ese servidor; no supongas que el
   servidor por defecto del MCP coincide con «{servidor}».
3. Abre y arranca el proyecto con `gns3lab --server {servidor} up <proyecto>`; confirma el
   estado real de cada nodo. Informa de cualquier cambio de estado fuera de la sesión.
4. Asigna interfaces según el enunciado y la topología. En pfSense con em0/em1 usa adaptadores
   e1000; incluye `port_number` en todos los `ports_mapping`. En ethernet_switch todos los
   puertos están en adapter 0. Valida cada enlace antes de crearlo.
5. Configura VLANs y direccionamiento por consola telnet (`gns3_exec`), respetando puertos
   access/trunk del switch y las interfaces del router. Lee primero la pantalla; en QEMU usa
   `gns3_monitor(action="text", scale=2, psm=4)` y teclas HMP (`ret`, `shift-<tecla>`), no VNC.
6. Procedimiento para verificar el laboratorio: `gns3lab --server {servidor} doctor <proyecto>`,
   estados, rutas, VLAN, NAT y ping entre clientes, gateway y destinos con 0% de pérdida. Pega
   la evidencia real; no des un resultado por bueno sin salida observada.
7. Instrucciones para portar el proyecto con `gns3lab --server {servidor} port --from local <proyecto>
   --name <nombre-destino> --start` cuando el origen sea local y el destino sea «{servidor}».
   Confirma antes el destino para no sobrescribir; el port puede parar y rearrancar nodos del
   origen. Repite doctor, topología y ping en el destino antes de darlo por terminado.
8. Entrega un resumen con proyecto origen/destino, interfaces, VLANs, pruebas y incidencias.
   No incluyas secretos ni rutas de otros usuarios."""


if __name__ == "__main__":
    mcp.run()
