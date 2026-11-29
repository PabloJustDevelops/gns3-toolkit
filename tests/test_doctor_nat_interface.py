"""Issue #50: `gns3lab doctor` debe mirar la interfaz NAT, no libvirtd.

El nodo NAT es un Cloud sobre `default_nat_interface`; con la interfaz presente
el nodo arranca aunque `libvirtd` esté parado. La ausencia de la interfaz sí es
un problema, con remedio.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace

import pytest

import gns3core as core

CLI_PATH = Path(__file__).resolve().parents[1] / "cli" / "gns3lab"
LOADER = SourceFileLoader("gns3lab_natinterface_tests", str(CLI_PATH))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
assert SPEC is not None
cli = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = cli
LOADER.exec_module(cli)


class ServidorDoctorFalso:
    name = "prueba"
    url = "http://127.0.0.1:1"

    def alive(self):
        return True

    def get(self, path):
        if path == "/v2/version":
            return 200, {"version": "2.2.61"}
        if path == "/v2/computes":
            return 200, [{"name": "local", "connected": True}]
        raise AssertionError(path)

    def projects(self):
        return []

    def resolve(self, _needle):
        return {"project_id": "11111111-aaaa-bbbb-cccc-000000000001",
                "name": "lab-prueba", "status": "opened"}

    def nodes(self, _pid):
        return [
            {"node_id": "nodo-nat", "name": "NAT1", "node_type": "nat", "status": "started"},
            {"node_id": "nodo-pf", "name": "PF1", "node_type": "qemu", "status": "started",
             "console": 5900, "console_type": "telnet",
             "properties": {"hda_disk_image": "pfSense.qcow2"}},
        ]

    def qemu_images(self):
        return ["pfSense.qcow2"]


def _config(tmp_path, contenido="[Server]\ndefault_nat_interface = virbr0\n"):
    ruta = tmp_path / "gns3_server.conf"
    ruta.write_text(contenido, encoding="utf-8")
    return ruta


def _prepara_doctor(monkeypatch, tmp_path, *, presente=True, libvirtd="inactive"):
    monkeypatch.setattr(core, "GNS3_CONF", _config(tmp_path))
    nombres = ["lo", "virbr0"] if presente else ["lo"]
    monkeypatch.setattr(core.socket, "if_nameindex",
                        lambda: [(i, nombre) for i, nombre in enumerate(nombres, 1)])
    monkeypatch.setattr(cli, "Server", lambda *_a, **_k: ServidorDoctorFalso())
    monkeypatch.setattr(cli.shutil, "which", lambda _tool: "/usr/bin/herramienta")
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda *_a, **_k: SimpleNamespace(stdout=f"{libvirtd}\n"))
    monkeypatch.setattr(core, "find_monitor_port", lambda *_a, **_k: 5000)
    monkeypatch.setitem(sys.modules, "PIL", SimpleNamespace())


def _args(json_mode=True):
    return SimpleNamespace(server="prueba", project="lab-prueba", json=json_mode,
                           check_updates=False)


# ── helper del núcleo: configuración del servidor + interfaz real ───────────
def test_nat_interface_lee_default_nat_interface(tmp_path):
    conf = _config(tmp_path, "[Server]\ndefault_nat_interface = virbr7\n")

    assert core.nat_interface_status(conf, ["lo", "virbr7"]) == {
        "interface": "virbr7", "present": True,
    }


@pytest.mark.parametrize("contenido", [
    None,                              # sin fichero
    "[Server]\nport = 3080\n",         # sin la clave
    "esto no es un ini\n",             # fichero malformed
])
def test_nat_interface_cae_a_virbr0(tmp_path, contenido):
    conf = tmp_path / "gns3_server.conf"
    if contenido is not None:
        conf.write_text(contenido, encoding="utf-8")

    assert core.nat_interface_status(conf, ["lo"]) == {
        "interface": "virbr0", "present": False,
    }


def test_nat_interface_consultas_interfaces_del_equipo(monkeypatch, tmp_path):
    conf = _config(tmp_path, "[Server]\ndefault_nat_interface = virbr9\n")
    monkeypatch.setattr(core.socket, "if_nameindex",
                        lambda: [(1, "lo"), (2, "virbr9")])

    assert core.nat_interface_status(conf) == {
        "interface": "virbr9", "present": True,
    }


# ── doctor: el estado de libvirtd ya no decide el código de salida ──────────
def test_doctor_no_falla_con_libvirtd_inactivo_si_la_interfaz_existe(
        monkeypatch, capsys, tmp_path):
    _prepara_doctor(monkeypatch, tmp_path, presente=True, libvirtd="inactive")

    rc = cli.cmd_doctor(_args(), {})

    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["ok"] is True
    assert payload["problems"] == []
    assert payload["nat_interface"] == {"interface": "virbr0", "present": True}
    assert payload["libvirtd"] == "inactive"
    assert any("libvirtd" in aviso and "informativo" in aviso
               for aviso in payload["warnings"])


def test_doctor_falla_si_falta_la_interfaz_nat(monkeypatch, capsys, tmp_path):
    _prepara_doctor(monkeypatch, tmp_path, presente=False, libvirtd="inactive")

    rc = cli.cmd_doctor(_args(), {})

    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["ok"] is False
    assert payload["nat_interface"] == {"interface": "virbr0", "present": False}
    assert any("virbr0" in p and "libvirt" in p for p in payload["problems"])
    assert all("no arrancan" not in p for p in payload["problems"] + payload["warnings"])


def test_doctor_texto_no_afirma_que_los_nat_no_arrancan(
        monkeypatch, capsys, tmp_path):
    _prepara_doctor(monkeypatch, tmp_path, presente=True, libvirtd="inactive")

    rc = cli.cmd_doctor(_args(json_mode=False), {})

    salida = capsys.readouterr().out
    assert rc == 0
    assert "virbr0" in salida and "presente" in salida
    assert "AVISO" in salida and "libvirtd" in salida
    assert "no arrancan" not in salida


def test_doctor_sin_aviso_de_libvirtd_cuando_esta_activo(
        monkeypatch, capsys, tmp_path):
    _prepara_doctor(monkeypatch, tmp_path, presente=True, libvirtd="active")

    rc = cli.cmd_doctor(_args(), {})

    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["problems"] == []
    assert payload["warnings"] == []
