"""Pruebas con mensajes simulados: no salen mensajes de WhatsApp ni se llama a Claude."""
import json
import time
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

import app as A

HUESPED, STAFF1, STAFF2 = "5217771112233", "5215500000001", "5215500000002"


def salida(**k):
    base = dict(respuesta="Hola", opciones=[], espacios=[], fotos="", tipo_aviso="ninguno", urgente=False, motivo="", nombre="", espacio_huesped="", hospedado=False)
    return base | k


class Resp:
    def __init__(self, code=200, datos=None):
        self.status_code, self.datos, self.text = code, datos or {}, ""

    def json(self):
        return self.datos

    def raise_for_status(self):
        if self.status_code >= 400:
            raise A.httpx.HTTPError("error")


@pytest.fixture
def m(tmp_path, monkeypatch):
    env = NS(enviados=[], claude=[], pedidos=[], config=[], numero="+52 1 777 569 4983", url="", plantilla="APPROVED", acepta=True)

    def d360(metodo, ruta, **kw):
        if ruta == "/messages":
            if not env.acepta:
                return Resp(400)
            env.enviados.append(kw["json"])
            return Resp(200, {"messages": [{"id": f"wamid.{len(env.enviados)}"}]})
        if ruta == "/health_status":
            return Resp(200, {"display_phone_number": env.numero})
        if metodo == "GET" and ruta == "/v1/configs/webhook":
            return Resp(200, {"url": env.url})
        if metodo == "GET":
            return Resp(200, {"waba_templates": [{"name": A.PLANTILLA, "status": env.plantilla}] if env.plantilla else []})
        env.config.append((ruta, kw["json"]))
        return Resp(201)

    def create(**kw):
        env.pedidos.append(kw)
        r = env.claude.pop(0)
        if isinstance(r, Exception):
            raise r
        if isinstance(r, NS):
            return r
        return NS(stop_reason="end_turn", content=[NS(type="text", text=json.dumps(r))])

    monkeypatch.setenv("SIN_TAREAS", "1")
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://makaua.example")
    monkeypatch.setattr(A, "d360", d360)
    monkeypatch.setattr(A, "client", NS(messages=NS(create=create)))
    for k, v in dict(DATA_DIR=tmp_path, D360_KEY="x", WEBHOOK_SECRET="s", ESPERA=0, STAFF=[STAFF1, STAFF2], TODOS=True, PILOTO=set(), PAUSA=7200).items():
        monkeypatch.setattr(A, k, v)
    A.ESTADO.update(webhook="sin registrar", plantilla="", plantilla_ts=0.0)
    A.ULTIMO.clear()
    env.http = TestClient(A.app)
    env.n = 0

    def llega(texto, de=HUESPED, campo="messages", mid=None, numero="5217775694983", **extra):
        env.n += 1
        msg = {"id": mid or f"in{env.n}", "timestamp": str(time.time()), "type": "text", "text": {"body": texto}} | extra
        valor = {"metadata": {"display_phone_number": numero}}
        if campo == "messages":
            valor["messages"] = [msg | {"from": de}]
        else:
            valor["message_echoes"] = [msg | {"from": numero, "to": de}]
        r = env.http.post("/webhook/s", json={"entry": [{"changes": [{"field": campo, "value": valor}]}]})
        assert r.status_code == 200
    env.llega = llega
    env.a = lambda n: [e for e in env.enviados if e["to"] == n]
    return env


def test_contesta_y_no_repite(m):
    m.claude = [salida(opciones=["Quiero reservar", "Ya tengo reservación"])]
    m.llega("hola", mid="x")
    m.llega("hola", mid="x")
    assert len(m.enviados) == 1 and m.enviados[0]["type"] == "interactive"


def test_formato_de_numeros():
    assert A.norm("55 0000 0009") == A.norm("+52 55 0000 0009") == A.norm("5215500000009") == "5215500000009"


def test_a_quien_contesta(m, monkeypatch):
    m.llega("ok, voy", de=STAFF1)
    assert not m.enviados  # el equipo no es huésped
    monkeypatch.setattr(A, "TODOS", False)
    m.llega("hola")
    assert not m.enviados  # sin números de prueba no contesta a nadie


def test_ignora_otro_numero_reacciones_y_secreto(m):
    m.llega("hola", numero="5219980000001")
    m.llega("", type="reaction", reaction={"emoji": "👍"})
    assert not m.enviados
    assert m.http.post("/webhook/otro", json={}).status_code == 404


def test_aviso_completo_va_a_los_dos(m):
    m.claude = [salida(tipo_aviso="fisico", motivo="Faltan toallas", nombre="Ana", espacio_huesped="M3", hospedado=True)]
    m.llega("faltan toallas")
    for n in (STAFF1, STAFF2):
        (e,) = m.a(n)
        assert [p["text"] for p in e["template"]["components"][0]["parameters"]] == ["Ana, M3", f"+{HUESPED}", "Faltan toallas", "faltan toallas"]


def test_aviso_espera_datos_y_luego_sale_una_vez(m):
    m.claude = [salida(tipo_aviso="fisico", motivo="Faltan toallas", hospedado=True), salida(nombre="Ana", espacio_huesped="M3", hospedado=True)]
    m.llega("faltan toallas")
    assert not m.a(STAFF1)
    m.llega("Ana, M3")
    A.procesar_avisos()
    assert len(m.a(STAFF1)) == 1 == len(m.a(STAFF2))


def test_aviso_sale_aunque_nunca_den_los_datos(m, monkeypatch):
    m.claude = [salida(tipo_aviso="fisico", motivo="Fuga", hospedado=True)]
    m.llega("hay un problema")
    monkeypatch.setattr(A.time, "time", lambda t=time.time(): t + 301)
    A.procesar_avisos()
    assert len(m.a(STAFF1)) == 1


def test_urgente_sale_de_inmediato(m):
    m.claude = [salida(tipo_aviso="fisico", urgente=True, motivo="No puede entrar")]
    m.llega("no abre la puerta")
    assert len(m.a(STAFF1)) == 1


def test_aviso_se_reintenta_si_whatsapp_no_lo_entrega(m, monkeypatch):
    m.claude = [salida(tipo_aviso="fisico", urgente=True, motivo="Fuga")]
    m.llega("fuga")
    fallo = {"field": "messages", "value": {"statuses": [{"id": "wamid.2", "status": "failed"}]}}
    assert m.enviados[1]["to"] == STAFF1
    m.http.post("/webhook/s", json={"entry": [{"changes": [fallo]}]})
    monkeypatch.setattr(A.time, "time", lambda t=time.time(): t + 61)
    A.procesar_avisos()
    assert len(m.a(STAFF1)) == 2 and len(m.a(STAFF2)) == 1


def test_se_calla_cuando_contesta_una_persona(m):
    m.llega("Yo te atiendo", campo="smb_message_echoes")
    m.llega("gracias")
    assert not m.enviados and not m.pedidos


def test_saludo_automatico_de_la_app_no_lo_calla(m):
    m.claude = [salida(), salida()]
    m.llega("hola")
    m.llega("Bienvenido a Aldea Makaua", campo="smb_message_echoes")
    m.llega("¿tienen alberca?")
    assert len(m.enviados) == 2


@pytest.mark.parametrize("fallo", [NS(stop_reason="refusal", content=[]), json.JSONDecodeError("x", "", 0)])
def test_si_claude_falla_avisa_al_equipo(m, fallo):
    m.claude = [fallo]
    m.llega("hola")
    assert "Le aviso al equipo" in m.a(HUESPED)[0]["text"]["body"] and len(m.a(STAFF1)) == 1


def test_cotiza_y_manda_tarjeta(m, monkeypatch):
    hoy = A.datetime.now(A.TZ).date()
    ci, co = (hoy + A.datetime.resolution.__class__(days=d) for d in (10, 12))
    datos = {"/api/listings": [{"id": i, "unit": u, "name": "Domo", "guests": 2, "features": "1 cama;Baño", "photo": "/f.jpg"} for i, u in ((1, "M1"), (2, "M2"))],
             "/api/quote": {"nights": 2, "total_mxn": 2109, "min_nights": 1, "cleaning_mxn": 231}}
    monkeypatch.setattr(A, "web", lambda ruta, ttl=0, **p: {"busy": [{"start": str(ci), "end": str(co)}] if p["listing"] == 2 else []} if ruta == "/api/availability" else datos[ruta])
    uso = NS(type="tool_use", id="t1", name="buscar_disponibilidad", input={"checkin": str(ci), "checkout": str(co), "personas_por_espacio": 2})
    m.claude = [NS(stop_reason="tool_use", content=[uso]), salida(respuesta="Mira:", espacios=["M1", "M2"])]
    m.llega("quiero reservar")
    texto, foto = m.enviados
    assert texto["text"]["body"] == "Mira:"
    assert foto["type"] == "image" and "$2,109 MXN" in foto["image"]["caption"] and "espacio=M1&" in foto["image"]["caption"]


@pytest.mark.parametrize("numero,url", [("+52 1 998 000 0001", ""), (None, ""), ("+52 777 569 4983", "https://wa.uvaponiente.com/webhook/z")])
def test_no_toca_uva_poniente(m, numero, url):
    m.numero, m.url = numero, url
    A.registrar()
    assert not m.config and "no se cambió nada" in A.ESTADO["webhook"]


def test_registra_solo_makaua(m):
    m.plantilla = ""
    A.registrar()
    assert [r for r, _ in m.config] == ["/v1/configs/webhook", "/v1/configs/templates"] and A.ESTADO["webhook"] == "registrado"
    assert m.http.get("/").json()["webhook"] == "registrado"


def test_no_contesta_mensajes_atrasados(m):
    m.llega("hola", timestamp=str(int(time.time()) - 7200))
    assert not m.enviados


def test_numero_de_prueba(m, monkeypatch):
    monkeypatch.setattr(A, "PILOTO", {STAFF1})
    m.llega("Va que va", de=STAFF1, campo="smb_message_echoes")
    m.claude = [salida()]
    m.llega("hola", de=STAFF1)
    assert len(m.a(STAFF1)) == 1
    m.llega("Reiniciar", de=STAFF1)
    assert "reiniciada" in m.a(STAFF1)[1]["text"]["body"]


def test_siempre_manda_la_tarjeta_que_ofrece():
    h1 = {"unidad": "H1"}
    ofrece = salida(respuesta="La S1 está ocupada, pero sí hay H1. Aquí tienes la tarjeta.")
    assert A.elegidas(ofrece, {"H1": h1}) == [h1]
    assert A.elegidas(salida(espacios=["H1 · Oasis"]), {"H1": h1}) == [h1]
    assert not A.faltan_tarjetas(ofrece, {"H1": h1}) and A.faltan_tarjetas(ofrece, {})
    assert not A.faltan_tarjetas(salida(respuesta="La H1 tiene baño privado."), {})


def test_corrige_si_promete_tarjeta_sin_cotizar(m):
    m.claude = [salida(respuesta="Aquí tienes la tarjeta de H1."), salida(respuesta="¿Para qué fechas?")]
    m.llega("quiero la H1")
    assert [e["text"]["body"] for e in m.enviados] == ["¿Para qué fechas?"]
    assert m.pedidos[1]["messages"][-1]["content"] == A.FALTAN


def test_si_insiste_sin_tarjeta_va_la_pagina(m):
    m.claude = [salida(respuesta="Aquí tienes la tarjeta de H1.")] * 2
    m.llega("quiero la H1")
    assert m.enviados[0]["text"]["body"].endswith(A.WEB)


def test_enero_es_el_que_viene():
    hoy = A.datetime.now(A.TZ).date()
    pasado = hoy - A.datetime.resolution.__class__(days=300)
    if (pasado.month, pasado.day) != (2, 29):
        assert A.proxima(str(pasado), str(pasado))[0] == str(pasado.replace(year=pasado.year + 1))
    assert A.proxima(str(hoy), str(hoy)) == (str(hoy), str(hoy))
    assert A.proxima("mañana", "x") == ("mañana", "x")


def test_manda_fotos_y_si_no_hay_el_enlace(m, monkeypatch):
    monkeypatch.setattr(A, "web", lambda ruta, ttl=0, **p: [f"/fotos/galeria/{i}.jpg" for i in range(9)])
    m.claude = [salida(respuesta="Mira más fotos:", fotos="h1")]
    m.llega("más fotos de la H1")
    assert [e["type"] for e in m.enviados] == ["text"] + ["image"] * 4
    assert m.enviados[1]["image"]["link"] == A.WEB + "/fotos/galeria/1.jpg"
    monkeypatch.setattr(A, "web", lambda ruta, ttl=0, **p: [])
    m.claude = [salida(respuesta="Mira:", fotos="M1")]
    m.llega("y de la M1")
    assert m.enviados[-1]["text"]["body"].endswith("espacio=M1")


def test_varias_tarjetas_llevan_enlace_a_todas(m, monkeypatch):
    f = {u: dict(unidad=u, nombre="Domo", caracteristicas="1 cama", personas=2, noches=2, total_mxn=2109, foto="", enlace=f"x{u}", enlace_fechas="https://todas") for u in ("M1", "H1")}
    monkeypatch.setattr(A, "preguntar", lambda *a: (salida(espacios=["M1", "H1"]), f))
    m.llega("quiero reservar")
    assert "https://todas" in m.enviados[-1]["text"]["body"] and len(m.enviados) == 4


def test_si_va_muy_seguido_espera_y_reintenta(m, monkeypatch):
    original, lleno, esperas = A.d360, [2], []

    def d360(metodo, ruta, **kw):
        if ruta == "/messages" and lleno[0]:
            lleno[0] -= 1
            return Resp(429)
        return original(metodo, ruta, **kw)
    monkeypatch.setattr(A, "d360", d360)
    monkeypatch.setattr(A.time, "sleep", esperas.append)
    m.claude = [salida(respuesta="Hola, ¿en qué te ayudo?")]
    m.llega("hola")
    assert [e["text"]["body"] for e in m.a(HUESPED)] == ["Hola, ¿en qué te ayudo?"]
    assert [e for e in esperas if e] == list(A.ESPERAS_429[:2])


def test_si_escribe_mientras_contesta_no_se_pierde(m, monkeypatch):
    original = A.preguntar

    def preguntar(msgs, nota):
        with A.closing(A.db()) as con:  # llega otro mensaje mientras Claude piensa
            A.guardar(con, A.norm(HUESPED), "huesped", "¿y aceptan mascotas?", "otro", time.time() + 1)
        monkeypatch.setattr(A, "preguntar", original)
        return original(msgs, nota)
    monkeypatch.setattr(A, "preguntar", preguntar)
    m.claude = [salida(respuesta="Sí hay alberca")]
    m.llega("¿hay alberca?")
    with A.closing(A.db()) as con:
        assert [(x["role"], x["content"]) for x in A.historial(con, A.norm(HUESPED))] == [
            ("user", "¿hay alberca?"), ("assistant", "Sí hay alberca"), ("user", "¿y aceptan mascotas?")]


def test_nunca_termina_con_el_equipo(m, monkeypatch):
    monkeypatch.setattr(A, "PILOTO", {A.norm(HUESPED)})
    with A.closing(A.db()) as con:
        A.guardar(con, A.norm(HUESPED), "equipo", "Yo te ayudo", "e1", time.time() + 5)
    m.claude = [salida()]
    m.llega("hola")
    assert m.pedidos[0]["messages"][-1] == {"role": "user", "content": "hola"}


def test_reiniciar_borra_tambien_los_envios(m, monkeypatch):
    monkeypatch.setattr(A, "PILOTO", {A.norm(HUESPED)})
    m.claude = [salida(tipo_aviso="fisico", urgente=True, motivo="Fuga")]
    m.llega("fuga")
    m.llega("reiniciar")
    with A.closing(A.db()) as con:
        assert con.execute("SELECT COUNT(*) FROM envios").fetchone() == (0,)
