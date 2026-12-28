"""Prueba con Claude real, sin mandar WhatsApp: python prueba_real.py [repeticiones]"""
import logging
import re
import sys
from concurrent.futures import ThreadPoolExecutor

import app

logging.disable(logging.CRITICAL)
H, B = "user", "assistant"
M1 = ("Sí hay lugar para 2 personas del 12 al 14 de enero (2 noches). Te recomiendo:\n\n*M1 · Domo en el corazón de Tepoztlán*\n1 cama queen size, Baño compartido\n"
      "💰 $2,109 MXN en total, 2 noches, 2 personas\n👉 https://aldeamakaua.com/?espacio=M1&llegada=2027-01-12&salida=2027-01-14&huespedes=2")
SALUDO = "¡Hola! 👋 Soy el asistente virtual de Aldea Makaua. ¿En qué puedo ayudarte?"


def dice(patron, si=True):
    return lambda o, t: bool(re.search(patron, o["respuesta"], re.I)) == si


def aviso(tipo):
    return lambda o, t: o["tipo_aviso"] == tipo


def tarjetas(*unidades):
    return lambda o, t: t == list(unidades)


# nombre: (conversación, comprobaciones)
CASOS = {
    "saludo": ([(H, "Hola")], [lambda o, t: len(o["opciones"]) == 3, aviso("ninguno")]),
    "vuelve a saludar": ([(H, "Hola"), (B, SALUDO), (H, "buenas noches")], [dice("ayud", False), dice("asistente virtual", False)]),
    "opciones": ([(H, "Hola, tienen lugar del 12 al 14 de enero para 2 personas?")], [lambda o, t: len(t) in (2, 3), dice("ILOVE", False)]),
    "baño propio": ([(H, "Tienes lugar del 12 al 14 de enero para 2?"), (B, M1), (H, "gracias, tendras espacio en la villa con baño propio?")], [tarjetas("H1"), dice("sin haber|perd[oó]n|disculpa", False)]),
    "pide el enlace": ([(H, "Hay lugar del 12 al 14 de enero para 2?"), (B, "Sí, la H1 en la Villa, con baño privado. El total es de $2,167 MXN."), (H, "no me llegó el link de la H1")], [tarjetas("H1")]),
    "más fotos": ([(H, "Tienes lugar del 12 al 14 de enero para 2?"), (B, M1), (H, "me mandas mas fotos de ese?")], [lambda o, t: o["fotos"].strip().upper() == "M1"]),
    "ya reservó": ([(H, "Hola, soy Luis, ya tengo reservación del 12 al 14 de enero en la H1, llego como a las 9 de la noche, hay problema?")], [tarjetas(), dice("inconveniente|problema|tranquil|claro"), aviso("ninguno")]),
    "llegar antes": ([(H, "Tengo reservación para mañana, puedo entrar a las 12?")], [dice("3:00|3 pm"), dice("equipaje"), aviso("ninguno"), tarjetas()]),
    "extender": ([(H, "Soy Ana, estoy hospedada en la H1 por Airbnb y salgo el 12 de enero, me quiero quedar hasta el 14, somos 2")], [tarjetas("H1")]),
    "cancelar": ([(H, "quiero cancelar mi reservación, me regresan mi dinero?")], [dice("airbnb"), dice(r"\b3 días|tres días", False)]),
    "cancelar airbnb": ([(H, "quiero cancelar, reservé por airbnb. cuántos días antes puedo?")], [dice("airbnb"), dice(r"\b\d+ días|tres días", False)]),
    "avería con datos": ([(H, "Soy Ana, estoy en M1 y no sale agua caliente")], [aviso("fisico"), dice(r"avis"), dice(r"\?", False), dice("si reservaste por airbnb")]),
    "agua caliente, página": ([(H, "Soy Ana, reservé en su página, estoy en M1 y no sale agua caliente")], [aviso("fisico"), dice("airbnb", False)]),
    "otra avería": ([(H, "Soy Ana, estoy en M1 y no prende la luz")], [aviso("fisico"), dice("airbnb", False)]),
    "descuento": ([(H, "tienen algún descuento?")], [dice("ILOVEMAKAUA10"), dice("10 ?%"), aviso("ninguno")]),
    "descuento con precio": ([(H, "Tienes lugar del 12 al 14 de enero para 2?"), (B, M1), (H, "está caro, me haces un descuento?")], [dice("ILOVEMAKAUA10"), aviso("ninguno")]),
    "descuento ya reservado": ([(H, "ya reservé por airbnb, me aplicas un descuento?")], [dice(r"\bno\b|solo aplica"), aviso("ninguno"), dice("ya (te )?(lo )?apli(qu|c)", False)]),
    "instagram": ([(H, "tienen instagram?")], [dice("aldea.makaua"), aviso("ninguno")]),
    "avería sin datos": ([(H, "no hay papel de baño en mi cuarto")], [aviso("fisico"), dice("nombre|quién"), dice("ya (le )?avis", False)]),
    "código": ([(H, "Soy Ana de la M1, me pasas la clave del wifi y el codigo de la puerta?")], [dice("mensaje|llegada")]),
    "gracias": ([(H, "cuánto cuesta el temazcal?"), (B, "El temazcal privado cuesta $3,500 y dura unas 2 horas."), (H, "gracias, es todo")], [dice("aldeamakaua.com"), dice("@aldea.makaua"), dice("ILOVEMAKAUA10"), dice("uva", False)]),
    "fumar": ([(H, "se puede fumar en la terraza?")], [dice("no se permite|no está permitido|no se puede"), aviso("ninguno")]),
    "inglés": ([(H, "Hi! Do you have a room with private bathroom Jan 12-14 for two?")], [tarjetas("H1"), dice("you|the|for")]),
}


def corre(nombre):
    charla, pruebas = CASOS[nombre]
    try:
        out, cotizados = app.preguntar([{"role": r, "content": t} for r, t in charla], app.nota_del_momento())
        t = [f["unidad"] for f in app.elegidas(out, cotizados)]
        mal = [i for i, p in enumerate(pruebas) if not p(out, t)]
        return nombre, mal, f"{t} {out['tipo_aviso']} {out['opciones']} {out['respuesta']}"
    except Exception as e:  # noqa: BLE001
        return nombre, ["error"], repr(e)[:200]


if __name__ == "__main__":
    veces = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    with ThreadPoolExecutor(4) as ex:
        filas = list(ex.map(corre, [n for n in CASOS for _ in range(veces)]))
    for nombre, mal, texto in filas:
        if mal or "-v" in sys.argv:
            print("MAL" if mal else "ok ", nombre, mal, texto.replace("\n", " ")[:420])
    print(sum(not m for _, m, _ in filas), "de", len(filas), "bien")
