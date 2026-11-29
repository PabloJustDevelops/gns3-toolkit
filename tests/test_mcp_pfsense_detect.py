"""`gns3_pfsense action=detect` sin --node: casar por nombre o por disco.

Los labs de examen llaman PF1/PFS2 a sus cortafuegos, pero el disco se llama
pfSense-*.qcow2. El MCP debe encontrarlos igual que ya hace la CLI.
"""
from __future__ import annotations

import pytest

import gns3_mcp_server as server


@pytest.fixture
def proyecto(fake_api, monkeypatch):
    monkeypatch.setattr(server, "_conf", lambda: {
        "url": fake_api.url, "user": "u", "password": "p"})
    fake_api.set_projects([{"project_id": "pid-1", "name": "lab", "status": "opened"}])
    return fake_api


def _nodo(nombre: str, disco: str | None = None, adapter: str | None = "e1000") -> dict:
    return {"node_id": f"n-{nombre}", "name": nombre,
            "properties": {"adapter_type": adapter, "hda_disk_image": disco}}


@pytest.mark.parametrize("disco", [
    "pfSense-2.6.0.qcow2", "PFSENSE-2.7.qcow2", "Mi-PfSeNsE.qcow2",
])
def test_detect_sin_node_casa_por_disco_ignorando_mayusculas(proyecto, disco):
    proyecto.set_nodes("pid-1", [_nodo("SW1", adapter=None), _nodo("PF1", disco)])

    resultado = server.gns3_pfsense(action="detect")

    assert resultado == {
        "wan": "em0", "lan": "em1", "adapter_type": "e1000",
        "node": "PF1", "matched_by": "hda_disk_image",
    }


def test_detect_con_varios_discos_elige_primero_por_nombre_y_lo_dice(proyecto):
    # El orden de la API trae PF2 antes; la elección no debe depender de él.
    proyecto.set_nodes("pid-1", [
        _nodo("PF2", "PFSENSE-2.6.qcow2", "virtio-net-pci"),
        _nodo("PF1", "pfSense-2.7.qcow2", "e1000"),
    ])

    resultado = server.gns3_pfsense(action="detect")

    assert resultado == {
        "wan": "em0", "lan": "em1", "adapter_type": "e1000",
        "node": "PF1", "matched_by": "hda_disk_image",
        "note": "varios nodos con disco pfSense (PF1, PF2); "
                "se elige PF1 por orden de nombre",
    }


def test_detect_sin_nombre_ni_disco_devuelve_error_con_disponibles(proyecto):
    proyecto.set_nodes("pid-1", [_nodo("R1"), _nodo("SW1", adapter=None)])

    resultado = server.gns3_pfsense(action="detect")

    assert resultado == {"error": "no se encontró el nodo pfSense",
                         "available": ["R1", "SW1"]}


def test_detect_casa_por_nombre_antes_que_por_disco(proyecto):
    proyecto.set_nodes("pid-1", [
        _nodo("PF1", "pfSense-2.6.qcow2"),
        _nodo("pfsense", "otro.qcow2", "virtio-net-pci"),
    ])

    resultado = server.gns3_pfsense(action="detect")

    assert resultado == {"wan": "vtnet0", "lan": "vtnet1",
                         "adapter_type": "virtio-net-pci"}


def test_detect_con_varios_por_nombre_sigue_pidiendo_node(proyecto):
    proyecto.set_nodes("pid-1", [_nodo("pfsense1"), _nodo("PFSENSE-2")])

    resultado = server.gns3_pfsense(action="detect")

    assert resultado == {"error": "hay varios nodos pfSense; indica node",
                         "candidates": ["pfsense1", "PFSENSE-2"]}


def test_detect_con_node_explicito_no_hace_fallback(proyecto):
    proyecto.set_nodes("pid-1", [_nodo("PF1", "pfSense-2.6.qcow2")])

    resultado = server.gns3_pfsense(action="detect", node="NOEXISTE")

    assert resultado == {"error": "no se encontró el nodo pfSense",
                         "available": ["PF1"]}


def test_detect_sin_proyecto_devuelve_el_error_de_proyecto(fake_api, monkeypatch):
    monkeypatch.setattr(server, "_conf", lambda: {
        "url": fake_api.url, "user": "u", "password": "p"})
    fake_api.set_projects([])

    resultado = server.gns3_pfsense(action="detect")

    assert resultado["error"] == "proyecto no encontrado"
    assert "gns3_projects" in resultado["hint"]
