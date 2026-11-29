"""Regresión #48: pérdida intermitente de `sendkey` en el canal HMP."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import gns3_mcp_server as server
from gns3core import QemuMonitor

PPM_ROJO = b"P6\n32 32\n255\n" + bytes([255, 0, 0] * (32 * 32))
PPM_AZUL = b"P6\n32 32\n255\n" + bytes([0, 0, 255] * (32 * 32))


def _hmp_que_pierde(hmp_factory, tecla_perdida="sendkey ret"):
    """HMP que descarta la primera `tecla_perdida`: el guest no repinta."""
    srv = hmp_factory()
    estado = {"cambios": 0, "perdida": False}

    def on_command(cmd):
        if cmd.startswith("screendump "):
            ruta = Path(cmd.split(" ", 1)[1])
            ruta.write_bytes(PPM_AZUL if estado["cambios"] % 2 else PPM_ROJO)
            return ""
        if cmd.startswith("sendkey "):
            if cmd == tecla_perdida and not estado["perdida"]:
                estado["perdida"] = True        # tecla tragada, pantalla intacta
                return ""
            estado["cambios"] += 1
            return ""
        return f"Error: unknown command '{cmd}'"

    srv.on_command = on_command
    return srv


def test_sendkey_reenvia_una_vez_si_la_pantalla_no_cambia(hmp_factory):
    srv = _hmp_que_pierde(hmp_factory)
    with QemuMonitor(srv.port) as mon:
        res = mon.sendkey("ret", delay=0, verify=True, settle=0)

    assert srv.commands.count("sendkey ret") == 2
    assert res["sent"] == ["ret"]
    assert res["retried"] == ["ret"]


def test_sendkey_no_reenvia_si_la_pantalla_cambia(hmp_factory):
    srv = _hmp_que_pierde(hmp_factory, tecla_perdida="sendkey inexistente")
    with QemuMonitor(srv.port) as mon:
        res = mon.sendkey("ret", delay=0, verify=True, settle=0)

    assert srv.commands.count("sendkey ret") == 1
    assert res["retried"] == []


def test_sendkey_no_reenvia_si_la_captura_falla(hmp_factory, monkeypatch):
    srv = _hmp_que_pierde(hmp_factory)
    monkeypatch.setattr(QemuMonitor, "screendump",
                        lambda self, **_kw: {"error": "sin captura"})
    with QemuMonitor(srv.port) as mon:
        res = mon.sendkey("ret", delay=0, verify=True, settle=0)

    assert srv.commands.count("sendkey ret") == 1
    assert res["retried"] == []


def test_sendkey_no_reenvia_si_la_captura_no_se_puede_leer(hmp_factory, monkeypatch):
    srv = _hmp_que_pierde(hmp_factory)
    monkeypatch.setattr(QemuMonitor, "screendump",
                        lambda self, **_kw: {"path": "/no/existe.png"})
    with QemuMonitor(srv.port) as mon:
        res = mon.sendkey("ret", delay=0, verify=True, settle=0)

    assert srv.commands.count("sendkey ret") == 1
    assert res["retried"] == []


def test_type_text_verify_marca_caracter_sin_cambio(hmp_factory):
    srv = _hmp_que_pierde(hmp_factory, tecla_perdida="sendkey 1")
    with QemuMonitor(srv.port) as mon:
        res = mon.type_text("a1", delay=0, wake=False, verify=True, settle=0)

    assert res["unverified"] == ["1"]
    assert srv.commands.count("sendkey 1") == 1        # type no reenvía: duplicaría


def test_type_text_verify_sin_perdidas_no_marca_nada(hmp_factory):
    srv = _hmp_que_pierde(hmp_factory, tecla_perdida="sendkey inexistente")
    with QemuMonitor(srv.port) as mon:
        res = mon.type_text("ab", delay=0, wake=False, verify=True, settle=0)

    assert res["unverified"] == []
    teclas = [c for c in srv.commands if c.startswith("sendkey ")]
    assert teclas == ["sendkey a", "sendkey b"]


# ──────────────────────────── cableado del MCP ────────────────────────────
def _cliente(monkeypatch):
    proyecto = {"project_id": "p1", "name": "lab", "status": "opened"}
    cliente = SimpleNamespace(
        resolve_project=lambda _project: proyecto,
        ensure_open=lambda _pid: None,
        find_node=lambda _pid, _name: {
            "node_id": "n1", "name": "PF1", "node_type": "qemu",
            "console_type": "telnet", "status": "started",
        },
    )
    monkeypatch.setattr(server, "_client", lambda: cliente)


class MonitorEspia:
    port = 5000

    def __init__(self):
        self.kw = {}

    def sendkey(self, *keys, **kwargs):
        self.kw = {"keys": keys, **kwargs}
        return {"sent": list(keys)}

    def type_text(self, text, **kwargs):
        self.kw = {"text": text, **kwargs}
        return {"typed": text, "keys_sent": len(text), "unknown": []}

    def screendump(self, **_kwargs):
        return {"path": "/no/leido.png"}

    def close(self):
        pass


def _monitor_espia(monkeypatch):
    espia = MonitorEspia()
    _cliente(monkeypatch)
    monkeypatch.setattr(server.core.QemuMonitor, "for_node", lambda **_kw: espia)
    monkeypatch.setattr(server.core, "ocr", lambda *_a, **_k: "")
    return espia


def test_monitor_key_verifica_por_defecto(monkeypatch):
    espia = _monitor_espia(monkeypatch)

    resultado = server.gns3_monitor(
        node="PF1", action="key", keys=["ret"], project_name="lab")

    assert resultado["ok"] is True
    assert espia.kw["keys"] == ("ret",)
    assert espia.kw["verify"] is True
    assert espia.kw["settle"] == 0.3


def test_monitor_key_puede_deshabilitar_la_verificacion(monkeypatch):
    espia = _monitor_espia(monkeypatch)

    server.gns3_monitor(
        node="PF1", action="key", keys=["down"], project_name="lab",
        verify=False, settle=0)

    assert espia.kw["verify"] is False
    assert espia.kw["settle"] == 0


def test_monitor_type_no_verifica_si_no_se_pide(monkeypatch):
    espia = _monitor_espia(monkeypatch)

    server.gns3_monitor(
        node="PF1", action="type", text="abc", project_name="lab")

    assert espia.kw["verify"] is False


def test_monitor_type_verifica_cuando_se_pide(monkeypatch):
    espia = _monitor_espia(monkeypatch)

    server.gns3_monitor(
        node="PF1", action="type", text="abc", project_name="lab", verify=True)

    assert espia.kw["verify"] is True
