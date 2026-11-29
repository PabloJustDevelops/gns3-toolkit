"""Regresiones de #49, #44 y #45 en `gns3_node_edit`."""
from __future__ import annotations

import json

import pytest

import gns3_mcp_server as server

PID = "11111111-aaaa-bbbb-cccc-000000000001"
NID = "22222222-aaaa-bbbb-cccc-000000000002"
TID = "33333333-aaaa-bbbb-cccc-000000000003"
NODE_PATH = f"/v2/projects/{PID}/nodes/{NID}"


def _body(request: dict) -> dict:
    return json.loads(request["body"] or b"{}")


def _node(name: str) -> dict:
    return {
        "node_id": NID,
        "project_id": PID,
        "name": name,
        "node_type": "ethernet_switch",
        "compute_id": "local",
        "status": "stopped",
        "console": None,
        "console_type": None,
        "ports": [],
        "properties": {},
    }


@pytest.fixture
def api(fake_api, monkeypatch):
    conf = {"url": fake_api.url, "user": "u", "password": "p", "host": "127.0.0.1",
            "port": "3080"}
    monkeypatch.setattr(server, "_conf", lambda: conf)
    project = {"project_id": PID, "name": "lab-prueba", "status": "opened"}
    fake_api.set_projects([project])
    fake_api.route("GET", f"/v2/projects/{PID}", 200, project)
    return fake_api


def test_switch_a_anade_port_number_solo_cuando_falta(api):
    api.set_nodes(PID, [_node("SW1")])
    respondido = _node("SW1")
    respondido["properties"]["ports_mapping"] = []
    api.route("PUT", NODE_PATH, 200, respondido)
    mapping = [
        {"name": "Ethernet1/1", "type": "ethernet", "vlan": 10},
        {"name": "Ethernet1/2", "type": "ethernet", "vlan": 20, "port_number": 3},
    ]
    original = [dict(p) for p in mapping]

    result = server.gns3_node_edit(action="switch", project_name="lab-prueba",
                                   node="SW1", ports_mapping=mapping)

    assert "error" not in result, result
    enviado = _body(api.last("PUT", NODE_PATH))["properties"]["ports_mapping"]
    assert enviado == [{**mapping[0], "port_number": 0}, mapping[1]]
    assert mapping == original


def test_create_acepta_node_como_alias_de_nombre(api):
    api.route("GET", "/v2/templates", 200, [
        {"template_id": TID, "name": "SW", "template_type": "ethernet_switch"},
    ])
    api.route("POST", f"/v2/projects/{PID}/templates/{TID}", 201, _node("Switch1"))
    api.route("PUT", NODE_PATH, 200, _node("SW1"))

    result = server.gns3_node_edit(action="create", project_name="lab-prueba",
                                   template="SW", node="SW1")

    assert result["name"] == "SW1"
    assert _body(api.last("PUT", NODE_PATH))["name"] == "SW1"


def test_update_devuelve_el_nombre_resultante(api):
    api.set_nodes(PID, [_node("Switch1")])
    api.route("PUT", NODE_PATH, 200, _node("SW1"))

    result = server.gns3_node_edit(action="update", project_name="lab-prueba",
                                   node="Switch1", name="SW1")

    assert result["updated"] is True
    assert result["node"] == "SW1"
