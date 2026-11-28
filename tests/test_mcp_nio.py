"""Contrato HTTP de `gns3_nio`: get, set (PUT) y delete."""
from __future__ import annotations

import json

import pytest

import gns3_mcp_server as server

PID = "11111111-aaaa-bbbb-cccc-000000000001"
NID = "22222222-aaaa-bbbb-cccc-000000000001"
PROJECT_PATH = f"/v2/projects/{PID}"
NODES_PATH = f"{PROJECT_PATH}/nodes"
NODE_PATH = f"{NODES_PATH}/{NID}"


@pytest.fixture
def api(fake_api, monkeypatch):
    conf = {"url": fake_api.url, "user": "u", "password": "p"}
    monkeypatch.setattr(server, "_conf", lambda: conf)
    project = {"project_id": PID, "name": "lab-prueba", "status": "opened"}
    fake_api.set_projects([project])
    fake_api.route("GET", PROJECT_PATH, 200, project)
    return fake_api


def _set_node(api, node_type="qemu", **extra):
    node = {"node_id": NID, "name": "NIO1", "node_type": node_type,
            "status": "stopped", "ports": [], **extra}
    api.set_nodes(PID, [node])
    return node


def test_get_cloud_devuelve_mapping_sin_pedir_get_nio(api):
    mapping = {"name": "eth0", "port_number": 0, "type": "udp", "lport": 10000,
               "rhost": "127.0.0.1", "rport": 20000, "interface": "virbr0"}
    node = _set_node(api, "cloud", properties={"ports_mapping": [mapping]})
    api.route("GET", NODE_PATH, 200, node)

    result = server.gns3_nio(node="NIO1", adapter=0, port=0, action="get", project_id=PID)

    assert result == {"kind": "cloud_mapping", **mapping}
    assert [r["path"] for r in api.requests] == [
        "/v2/projects", PROJECT_PATH, NODES_PATH, NODE_PATH,
    ]


def test_get_cloud_adapter_1_devuelve_400_con_ports_reales(api):
    node = _set_node(api, "cloud", ports=[{"adapter_number": 0, "port_number": 0}],
                     properties={"ports_mapping": [
                         {"name": "eth0", "port_number": 0, "type": "ethernet",
                          "interface": "virbr0"},
                     ]})
    api.route("GET", NODE_PATH, 200, node)

    result = server.gns3_nio(node="NIO1", adapter=1, port=0, action="get", project_id=PID)

    assert result == {"error": "get NIO falló: [400] el nodo cloud sólo tiene el adapter 0",
                      "status": 400}
    assert [r["path"] for r in api.requests] == [
        "/v2/projects", PROJECT_PATH, NODES_PATH, NODE_PATH,
    ]


def test_set_usa_put_y_manda_el_nio(api):
    node = _set_node(api)
    api.route("GET", NODE_PATH, 200, node)
    path = f"/v2/computes/local/projects/{PID}/qemu/nodes/{NID}/adapters/0/ports/0/nio"
    body = {"type": "nio_udp", "filters": []}
    api.route("PUT", path, 200, body)

    result = server.gns3_nio(node="NIO1", adapter=0, port=0, action="set", nio=body,
                             project_id=PID)

    assert result == body
    assert json.loads(api.last("PUT", path)["body"]) == body
    assert not any(r["method"] == "GET" and r["path"] == path for r in api.requests)


def test_delete_usa_delete(api):
    node = _set_node(api)
    api.route("GET", NODE_PATH, 200, node)
    path = f"/v2/computes/local/projects/{PID}/qemu/nodes/{NID}/adapters/0/ports/0/nio"
    api.route("DELETE", path, 204, None)

    result = server.gns3_nio(node="NIO1", adapter=0, port=0, action="delete", project_id=PID)

    assert result == {"deleted": True, "node": "NIO1", "adapter": 0, "port": 0}
    assert api.last("DELETE", path)["body"] == b""


def test_get_solo_acepta_200_como_la_cli(api, monkeypatch):
    _set_node(api)

    for status in (201, 204):
        monkeypatch.setattr(
            server.core.Client, "port_nio",
            lambda *_args, _status=status, **_kwargs: (_status, "no debería ser éxito"),
        )

        result = server.gns3_nio(node="NIO1", adapter=0, port=0, action="get", project_id=PID)

        assert result == {"error": f"get NIO falló: [{status}] no debería ser éxito",
                          "status": status}
