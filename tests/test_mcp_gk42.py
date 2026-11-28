"""Regresiones gk42 en MCP: readiness, alias y errores HMP/Cloud."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import gns3core as core
import gns3_mcp_server as server

MENSAJE_CLOUD = (
    "el nodo no tiene monitor QEMU ni consola; para cloud usa la API "
    "(`nio get`, `link list`, properties) o la WebUI"
)


def _cliente(monkeypatch, node):
    proyecto = {"project_id": "p1", "name": "lab", "status": "opened"}
    cliente = SimpleNamespace(
        resolve_project=lambda _project: proyecto,
        ensure_open=lambda _pid: None,
        find_node=lambda _pid, _name: node,
    )
    monkeypatch.setattr(server, "_client", lambda: cliente)
    return proyecto


def _nodo(**kwargs):
    base = {"node_id": "n1", "name": "PF1", "node_type": "qemu",
            "console_type": "telnet", "console": 5001,
            "console_host": "127.0.0.1", "status": "started"}
    base.update(kwargs)
    return base


def test_helper_core_es_compartido_y_no_nombra_gns3_monitor():
    node = _nodo(name="CLOUD1", node_type="cloud", console_type="none")

    error = core.interaction_error(node, monitor=False)

    assert error is not None
    assert MENSAJE_CLOUD in error
    assert "gns3_monitor" not in error
    with pytest.raises(core.ConsoleError) as excinfo:
        core.console_for(SimpleNamespace(), "p1", node)
    assert MENSAJE_CLOUD in str(excinfo.value)
    assert "gns3_monitor" not in str(excinfo.value)


@pytest.mark.parametrize("node,monitor,fragmento", [
    (_nodo(), True, None),
    (_nodo(name="PC1", node_type="vpcs"), True, "usa `gns3lab exec`"),
    (_nodo(name="VM1", node_type="vmware", console_type="vnc"), True,
     "no tiene monitor QEMU"),
    (_nodo(), False, None),
    (_nodo(console_type=""), False, None),
    (_nodo(name="CLOUD1", node_type="cloud", console_type="none"), False, MENSAJE_CLOUD),
    (_nodo(console_type="vnc"), False, "gns3lab shot"),
    (_nodo(name="NAT1", node_type="nat", console_type="serial"), False, "no telnet"),
])
def test_helper_core_cubre_las_vias_disponibles(node, monitor, fragmento):
    error = core.interaction_error(node, monitor=monitor)

    if fragmento is None:
        assert error is None
    else:
        assert fragmento in error


def test_exec_nodo_parado_marca_ok_false(monkeypatch):
    _cliente(monkeypatch, _nodo(status="stopped"))

    resultado = server.gns3_exec(node="PF1", commands=["show"], project_name="lab")

    assert resultado["ok"] is False
    assert "no está arrancado" in resultado["error"]


def test_exec_sin_ready_no_envia_y_propaga_failed(monkeypatch):
    llamadas = []

    class Consola:
        def wait_ready(self, timeout):
            llamadas.append("wait_ready")
            return {"prompt": None, "ready": False, "output": "sin shell"}

        def run_many(self, *_args, **_kwargs):
            llamadas.append("run_many")
            return []

        def close(self):
            llamadas.append("close")

    _cliente(monkeypatch, _nodo())
    monkeypatch.setattr(server.core, "console_for", lambda *_args: Consola())

    resultado = server.gns3_exec(node="PF1", commands=["show"], project_name="lab")

    assert resultado["ready"] is False
    assert resultado["failed"] == ["show"]
    assert resultado["results"] == []
    assert resultado["ok"] is False
    assert llamadas == ["wait_ready", "close"]


def test_console_alias_conserva_ready_y_failed(monkeypatch):
    class Consola:
        def wait_ready(self, timeout):
            return {"prompt": None, "ready": False, "output": "sin shell"}

        def run_many(self, *_args, **_kwargs):
            raise AssertionError("no debe enviar comandos sin prompt")

        def close(self):
            pass

    _cliente(monkeypatch, _nodo())
    monkeypatch.setattr(server.core, "console_for", lambda *_args: Consola())

    resultado = server.gns3_console(node="PF1", commands=["show"], project_name="lab")

    assert resultado["ready"] is False
    assert resultado["failed"] == ["show"]
    assert resultado["ok"] is False
    assert resultado["commands"] == ["show"]


def test_console_alias_conserva_fallos_por_comando(monkeypatch):
    class Consola:
        def wait_ready(self, timeout):
            return {"prompt": ">", "ready": True}

        def run_many(self, *_args, **_kwargs):
            return [{"cmd": "show", "output": "", "timed_out": False,
                     "ok": False, "eof": True, "matched": False, "ms": 1}]

        def close(self):
            pass

    _cliente(monkeypatch, _nodo())
    monkeypatch.setattr(server.core, "console_for", lambda *_args: Consola())

    resultado = server.gns3_console(node="PF1", commands=["show"], project_name="lab")

    assert resultado["ready"] is True
    assert resultado["failed"] == ["show"]
    assert resultado["ok"] is False


def test_monitor_cloud_usa_el_helper_compartido(monkeypatch):
    node = _nodo(name="CLOUD1", node_type="cloud", console_type="none")
    _cliente(monkeypatch, node)

    resultado = server.gns3_monitor(node="CLOUD1", action="text", project_name="lab")

    assert resultado["ok"] is False
    assert MENSAJE_CLOUD in resultado["error"]
    assert "gns3_exec" not in resultado["error"]


def test_monitor_error_de_busqueda_marca_ok_false(monkeypatch):
    proyecto = {"project_id": "p1", "name": "lab", "status": "opened"}

    def no_existe(_pid, _node):
        raise SystemExit("nodo no encontrado")

    cliente = SimpleNamespace(
        resolve_project=lambda _project: proyecto,
        ensure_open=lambda _pid: None,
        find_node=no_existe,
    )
    monkeypatch.setattr(server, "_client", lambda: cliente)

    resultado = server.gns3_monitor(node="NO-EXISTE", action="text", project_name="lab")

    assert resultado["ok"] is False
    assert resultado["error"] == "nodo no encontrado"


@pytest.mark.parametrize("accion,respuesta", [
    ("cmd", {"cmd": "sendkey no-existe", "output": "Error: clave desconocida",
             "error": "clave desconocida"}),
    ("shot", {"error": "screendump no generó fichero"}),
])
def test_monitor_marca_ok_false_con_error(accion, respuesta, monkeypatch):
    class Monitor:
        port = 5000

        def run(self, _cmd):
            return respuesta

        def screendump(self, **_kwargs):
            return respuesta

        def close(self):
            pass

    _cliente(monkeypatch, _nodo())
    monkeypatch.setattr(server.core.QemuMonitor, "for_node", lambda **_kwargs: Monitor())

    resultado = server.gns3_monitor(
        node="PF1", action=accion, text="sendkey no-existe", project_name="lab")

    assert resultado["ok"] is False
    assert resultado["error"]
