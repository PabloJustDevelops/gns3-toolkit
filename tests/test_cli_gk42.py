"""Regresiones gk42: prompt ausente y consejos de interacción coherentes."""
from __future__ import annotations

import importlib.util
import io
import json
import sys
from argparse import Namespace
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

CLI_PATH = Path(__file__).resolve().parents[1] / "cli" / "gns3lab"
LOADER = SourceFileLoader("gns3lab_gk42tests", str(CLI_PATH))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
assert SPEC is not None
cli = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = cli
LOADER.exec_module(cli)

pytestmark = pytest.mark.skipif(
    getattr(cli, "core", None) is None,
    reason="falta gns3core: la CLI no puede abrir la consola",
)

CONF = {
    "servers": {"local": {"url": "http://127.0.0.1:1", "auth": None}},
    "default_server": "local",
}
MENSAJE_CLOUD = (
    "el nodo no tiene monitor QEMU ni consola; para cloud usa la API "
    "(`nio get`, `link list`, properties) o la WebUI"
)


def _objetivo(monkeypatch, node):
    monkeypatch.setattr(
        cli, "_core_target",
        lambda *_args: (object(), {"project_id": "p1", "name": "lab"}, node),
    )


def test_exec_sin_prompt_no_envia_comandos_y_devuelve_uno(monkeypatch, capsys):
    llamadas = []

    class Consola:
        def wait_ready(self, timeout, expect=None):
            return {"prompt": None, "ready": False, "output": "sin shell"}

        def run_many(self, *_args, **_kwargs):
            llamadas.append("run_many")
            return []

        def close(self):
            llamadas.append("close")

    node = {"node_id": "n1", "name": "PF1", "node_type": "qemu",
            "console_type": "telnet", "status": "started"}
    _objetivo(monkeypatch, node)
    monkeypatch.setattr(cli.core, "console_for", lambda *_args: Consola())
    args = Namespace(server="local", node="PF1", commands=["uname -a"], project="lab",
                     ready_timeout=1, expect=None, idle=0, timeout=1, answers=[])

    rc = cli.cmd_exec(args, CONF)
    salida = capsys.readouterr()

    assert rc == 1
    assert llamadas == ["close"]
    assert "no se enviaron comandos" in salida.err
    assert "$ uname -a" not in salida.out


@pytest.mark.parametrize("handler,args", [
    ("cmd_shot", Namespace(server="local", project="lab", node="CLOUD1",
                           psm=4, scale=2, no_ocr=False)),
    ("cmd_key", Namespace(server="local", project="lab", node="CLOUD1",
                          keys=["ret"], delay=0, show=False)),
    ("cmd_type", Namespace(server="local", project="lab", node="CLOUD1",
                           text="x", delay=0, enter=False, psm=4, no_show=True)),
    ("cmd_mon", Namespace(server="local", project="lab", node="CLOUD1",
                          command=["info", "status"])),
    ("cmd_exec", Namespace(server="local", project="lab", node="CLOUD1",
                           commands=["show"], ready_timeout=1, expect=None,
                           idle=0, timeout=1, answers=[])),
    ("cmd_console", Namespace(server="local", project="lab", node="CLOUD1",
                              target=None, send=["show"], ready_timeout=1,
                              expect=None, idle=0, timeout=1)),
])
def test_cloud_no_recomienda_una_via_inexistente(handler, args, monkeypatch, capsys):
    node = {"node_id": "n1", "name": "CLOUD1", "node_type": "cloud",
            "console_type": "none", "status": "started"}
    _objetivo(monkeypatch, node)

    def consola_inexistente(*_args):
        raise cli.core.ConsoleError("no debe abrirse una consola inexistente")

    monkeypatch.setattr(cli.core, "console_for", consola_inexistente)
    try:
        rc = getattr(cli, handler)(args, CONF)
        mensaje = ""
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else 1
        mensaje = str(exc.code)
    salida = capsys.readouterr()
    texto = salida.err + mensaje

    assert rc == 1
    assert MENSAJE_CLOUD in texto
    assert "usa `gns3lab exec`" not in texto
    assert "gns3lab shot" not in texto
    assert "gns3lab type" not in texto
    assert "gns3lab key" not in texto


def _args_consola(**kwargs):
    base = dict(server="local", project="lab", node="PF1", target=None,
                send=["show"], ready_timeout=1, expect=None, idle=0, timeout=1)
    base.update(kwargs)
    return Namespace(**base)


def test_console_sin_prompt_no_envia_comandos_y_devuelve_uno(monkeypatch, capsys):
    llamadas = []

    class Consola:
        def wait_ready(self, timeout, expect=None):
            return {"prompt": None, "ready": False, "output": "sin shell"}

        def run(self, *_args, **_kwargs):
            llamadas.append("run")
            return {"output": "", "timed_out": False}

        def close(self):
            llamadas.append("close")

    node = {"node_id": "n1", "name": "PF1", "node_type": "qemu",
            "console_type": "telnet", "status": "started"}
    _objetivo(monkeypatch, node)
    monkeypatch.setattr(cli.core, "console_for", lambda *_args: Consola())

    rc = cli.cmd_console(_args_consola(), CONF)
    salida = capsys.readouterr()

    assert rc == 1
    assert llamadas == ["close"]
    assert "no se enviaron comandos" in salida.err
    assert salida.out == ""


@pytest.mark.parametrize("handler,args", [
    ("cmd_exec", Namespace(server="local", project="lab", node="PF1",
                           commands=["show"], ready_timeout=1, expect=None,
                           idle=0, timeout=1, answers=[])),
    ("cmd_console", _args_consola()),
])
def test_exec_y_console_cuentan_ok_y_eof(handler, args, monkeypatch, capsys):
    llamadas = []
    resultado = {"cmd": "show", "output": "", "timed_out": False,
                 "ok": False, "eof": True, "matched": False, "ms": 1}

    class Consola:
        def wait_ready(self, timeout, expect=None):
            return {"prompt": ">", "ready": True}

        def run_many(self, *_args, **_kwargs):
            llamadas.append("run_many")
            return [resultado]

        def run(self, *_args, **_kwargs):
            llamadas.append("run")
            return resultado

        def close(self):
            llamadas.append("close")

    node = {"node_id": "n1", "name": "PF1", "node_type": "qemu",
            "console_type": "telnet", "status": "started"}
    _objetivo(monkeypatch, node)
    monkeypatch.setattr(cli.core, "console_for", lambda *_args: Consola())

    rc = getattr(cli, handler)(args, CONF)
    salida = capsys.readouterr()

    assert rc == 1
    esperadas = ["run_many", "close"] if handler == "cmd_exec" else ["run", "close"]
    assert llamadas == esperadas
    assert "sin completar" in salida.err or "consola cerrada" in salida.err


def test_console_interactivo_timeout_devuelve_uno(monkeypatch, capsys):
    class Consola:
        def wait_ready(self, timeout, expect=None):
            return {"prompt": ">", "ready": True}

        def run(self, *_args, **_kwargs):
            return {"output": "", "timed_out": True, "ok": False,
                    "eof": False, "matched": False, "ms": 1}

        def close(self):
            pass

    node = {"node_id": "n1", "name": "PF1", "node_type": "qemu",
            "console_type": "telnet", "status": "started"}
    _objetivo(monkeypatch, node)
    monkeypatch.setattr(cli.core, "console_for", lambda *_args: Consola())
    monkeypatch.setattr(sys, "stdin", io.StringIO("show\n"))

    rc = cli.cmd_console(_args_consola(send=None), CONF)
    salida = capsys.readouterr()

    assert rc == 1
    assert "timeout" in salida.err


@pytest.mark.parametrize("vivas,esperado", [({"arriba"}, 1), ({"arriba", "abajo"}, 0)])
def test_servers_devuelve_fallo_si_hay_alguno_caido(vivas, esperado, monkeypatch, capsys):
    class Servidor:
        def __init__(self, name, _conf):
            self.name = name
            self.url = f"http://{name}.invalid"
            self.auth = None

        def alive(self):
            return self.name in vivas

        def get(self, _path):
            return 200, {"version": "2.2.61"}

        def projects(self):
            return []

    monkeypatch.setattr(cli, "Server", Servidor)
    conf = {"servers": {name: {} for name in ("arriba", "abajo")}}

    rc = cli.cmd_servers(Namespace(), conf)
    salida = capsys.readouterr()

    assert rc == esperado
    if esperado:
        assert "[NO ] abajo" in salida.out
    else:
        assert "[NO ]" not in salida.out


@pytest.mark.parametrize("accion,capturing,estado_http,esperado", [
    ("start", True, 200, 0),
    ("start", False, 200, 1),
    ("stop", False, 200, 0),
    ("stop", True, 200, 1),
    ("start", None, 500, 1),
    ("stop", None, 500, 1),
])
def test_capture_valida_el_estado_releido(
    accion, capturing, estado_http, esperado, monkeypatch, capsys
):
    class Cliente:
        def links(self, _pid):
            return [{"link_id": "l1", "capturing": False}]

        def link_capture(self, _pid, _lid, _action):
            return 200, {}

        def get(self, _path):
            return estado_http, {"capturing": capturing}

    monkeypatch.setattr(cli, "_core_project", lambda *_args: (Cliente(), {"project_id": "p1"}))
    args = Namespace(server="local", project="lab", link="l1", action=accion)

    rc = cli.cmd_capture(args, CONF)
    salida = capsys.readouterr()

    assert rc == esperado
    if esperado:
        assert "captura" in salida.err
    else:
        assert "captura" in salida.out


def test_mon_devuelve_uno_si_hmp_reporta_error(monkeypatch, capsys):
    class Monitor:
        port = 5000

        def run(self, _cmd):
            return {"cmd": "sendkey no-existe", "output": "Error: clave desconocida",
                    "error": "clave desconocida"}

        def close(self):
            pass

    monkeypatch.setattr(cli, "_monitor", lambda *_args: Monitor())
    args = Namespace(server="local", project="lab", node="PF1",
                     command=["sendkey", "no-existe"])

    rc = cli.cmd_mon(args, CONF)
    salida = capsys.readouterr()

    assert rc == 1
    assert json.loads(salida.out)["error"] == "clave desconocida"
