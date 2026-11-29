"""Regresiones del issue #42: watch, listados y compresión de upload."""
from __future__ import annotations

import importlib.util
import json
import socket
import subprocess
import sys
from argparse import Namespace
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace

import pytest

import gns3_mcp_server as server
from gns3core import Client

REPO = Path(__file__).resolve().parents[1]
LOADER = SourceFileLoader("gns3lab_issue42", str(REPO / "cli" / "gns3lab"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
assert SPEC is not None
cli = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = cli
LOADER.exec_module(cli)

PID = "11111111-aaaa-bbbb-cccc-000000000001"
NID = "22222222-aaaa-bbbb-cccc-000000000002"
DRAWINGS_PATH = f"/v2/projects/{PID}/drawings"
LINKS_PATH = f"/v2/projects/{PID}/nodes/{NID}/links"
FILES_PATH = f"/v2/computes/local/projects/{PID}/files"


@pytest.fixture
def api_listados(fake_api, monkeypatch):
    """Proyecto con dos nodos, como en `test_silent_errors`."""
    project = {"project_id": PID, "name": "lab-prueba", "status": "opened"}
    fake_api.set_projects([project])
    fake_api.route("GET", f"/v2/projects/{PID}", 200, project)
    fake_api.set_nodes(PID, [
        {"node_id": NID, "name": "PC1", "node_type": "vpcs",
         "ports": [{"adapter_number": 0, "port_number": 0}]},
    ])
    conf = {"url": fake_api.url, "user": "u", "password": "p",
            "host": "127.0.0.1", "port": "3080"}
    monkeypatch.setattr(server, "_conf", lambda: conf)
    return fake_api, {"servers": {"prueba": {"url": fake_api.url, "auth": None}},
                      "default_server": "prueba"}


def _gets(api, path):
    return [req for req in api.requests
            if req["method"] == "GET" and req["path"] == path]


# ─────────────────── 1. watch: cierre antes del fin de ventana ──────────────
def test_watch_cierre_inesperado_no_es_exito_y_dice_cuanto_falta(
    monkeypatch, capsys
):
    class FakeSock:
        def settimeout(self, _timeout):
            return None

        def close(self):
            return None

    class Reloj:
        ahora = 0.0

        def monotonic(self):
            return self.ahora

    reloj = Reloj()

    def _frame(_sock, _pending):
        reloj.ahora = 7.5           # cierre a mitad de una ventana de 30 s
        return None, b""

    class FakeCore:
        def notifications_ws_url(self, _pid):
            return "ws://127.0.0.1:3080/notifications"

    monkeypatch.setattr(cli, "Server", lambda *_a, **_k: SimpleNamespace(auth=None))
    monkeypatch.setattr(cli, "_core_client", lambda _s: FakeCore())
    monkeypatch.setattr(cli, "time", reloj)
    monkeypatch.setattr(cli, "_ws_open", lambda *_a, **_k: (FakeSock(), b""))
    monkeypatch.setattr(cli, "_ws_frame", _frame)
    args = Namespace(server="local", project=None, seconds=30,
                     json=True, global_json=False)

    rc = cli.cmd_watch(args, {})

    salida = capsys.readouterr()
    assert rc == 1
    assert salida.out == ""
    assert "faltaban 22.5 s" in salida.err
    estados = [json.loads(linea) for linea in salida.err.splitlines()
               if linea.startswith("{")]
    assert estados[-1]["ok"] is False
    assert estados[-1]["status"] == "closed_early"
    assert estados[-1]["seconds_left"] == 22.5


# ─────────────── 2. listados: 500 no es lista vacía ────────────────────────
VARIANTES = [
    ("drawings_strict", (PID,), DRAWINGS_PATH, [{"drawing_id": "d1"}],
     [{"drawing_id": "d1"}]),
    ("node_links_strict", (PID, NID), LINKS_PATH, [{"link_id": "l1"}],
     [{"link_id": "l1"}]),
    ("project_file_list_strict", (PID,), FILES_PATH,
     [{"path": "config.xml", "md5sum": "abc"}],
     [{"path": "config.xml", "type": "xml", "size": None, "md5sum": "abc"}]),
]


@pytest.mark.parametrize("metodo,args,path,payload,esperado", VARIANTES)
def test_variante_estricta_devuelve_la_lista_del_200(
    fake_api, metodo, args, path, payload, esperado
):
    fake_api.route("GET", path, 200, payload)

    assert getattr(Client(fake_api.url), metodo)(*args) == esperado
    assert len(_gets(fake_api, path)) == 1


@pytest.mark.parametrize("metodo,args,path,_payload,_esperado", VARIANTES)
def test_variante_estricta_propaga_el_500_con_mensaje_literal(
    fake_api, metodo, args, path, _payload, _esperado
):
    fake_api.route("GET", path, 500, {"message": "boom listado"})

    with pytest.raises(RuntimeError) as excinfo:
        getattr(Client(fake_api.url), metodo)(*args)

    texto = str(excinfo.value)
    assert "[500]" in texto
    assert "boom listado" in texto
    assert len(_gets(fake_api, path)) == 1


@pytest.mark.parametrize(
    "handler,args,path,extra",
    [
        ("cmd_draw", dict(text=["list"], set=[], color="#000", x=0, y=0),
         DRAWINGS_PATH, "notas"),
        ("cmd_node", dict(action="links", node="PC1", size=None, proposals=False),
         LINKS_PATH, "enlaces"),
        ("cmd_project", dict(action="ls", compute="local", prefix=None),
         FILES_PATH, "ficheros"),
    ],
)
def test_cli_no_pinta_vacio_ni_devuelve_0_ante_un_500(
    api_listados, capsys, handler, args, path, extra
):
    api, conf = api_listados
    api.route("GET", path, 500, {"message": f"boom {extra}"})
    params = dict(server="prueba", project=None, json=False)
    params.update(args)

    rc = getattr(cli, handler)(Namespace(**params), conf)

    salida = capsys.readouterr()
    assert rc == 1
    assert "[500]" in salida.err
    assert f"boom {extra}" in salida.err


@pytest.mark.parametrize(
    "tool,kwargs,path",
    [
        ("gns3_drawings", dict(action="list", project_name="lab-prueba"), DRAWINGS_PATH),
        ("gns3_node_edit", dict(action="links", project_name="lab-prueba", node="PC1"),
         LINKS_PATH),
        ("gns3_project_file_list", dict(project_name="lab-prueba"), FILES_PATH),
    ],
)
def test_mcp_propaga_ok_false_y_no_reintenta_ante_un_500(
    api_listados, tool, kwargs, path
):
    api, _ = api_listados
    api.route("GET", path, 500, {"message": "boom MCP"})

    res = getattr(server, tool)(**kwargs)

    assert res["ok"] is False
    assert "[500]" in res["error"]
    assert "boom MCP" in res["error"]
    assert len(_gets(api, path)) == 1


# ─────────────────── 3. upload: fallo de compresión ────────────────────────
class _UploadClient:
    def __init__(self, nombre):
        self.nombre = nombre
        self.subidos = []

    def compute_write_file(self, *_args):
        self.subidos.append(_args)
        return 200, {}

    def qemu_images(self):
        return [{"filename": self.nombre}]


def _qemu_falla(monkeypatch, comandos):
    def fake_run(cmd, **_kwargs):
        comandos.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "qemu-img: no espacio")

    monkeypatch.setattr(cli.shutil, "which", lambda _nombre: "/usr/bin/qemu-img")
    monkeypatch.setattr(cli.subprocess, "run", fake_run)


def test_upload_no_sube_el_original_si_la_compresion_falla(
    tmp_path, monkeypatch, capsys
):
    src = tmp_path / "disco.qcow2"
    src.write_bytes(b"original")
    comandos = []
    _qemu_falla(monkeypatch, comandos)
    cliente = _UploadClient("disco.qcow2")
    monkeypatch.setattr(cli, "Server", lambda *_a, **_k: object())
    monkeypatch.setattr(cli, "_core_client", lambda _s: cliente)
    args = Namespace(server="local", file=str(src), name=None, compress=True)

    rc = cli.cmd_upload(args, {})

    salida = capsys.readouterr()
    assert rc == 1
    assert "qemu-img: no espacio" in salida.err
    assert cliente.subidos == []
    assert len(comandos) == 1
    assert not Path(comandos[0][-1]).exists()   # temporal limpiado


def test_upload_con_no_compress_sube_el_original_sin_llamar_a_qemu(
    tmp_path, monkeypatch
):
    src = tmp_path / "disco.qcow2"
    src.write_bytes(b"original")
    comandos = []
    _qemu_falla(monkeypatch, comandos)
    cliente = _UploadClient("disco.qcow2")
    monkeypatch.setattr(cli, "Server", lambda *_a, **_k: object())
    monkeypatch.setattr(cli, "_core_client", lambda _s: cliente)
    args = Namespace(server="local", file=str(src), name=None, compress=False)

    rc = cli.cmd_upload(args, {})

    assert rc == 0
    assert comandos == []
    assert cliente.subidos[0][-1] == b"original"
