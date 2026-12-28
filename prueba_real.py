"""Prueba con Claude real, sin mandar WhatsApp: python prueba_real.py"""
import logging
import app

logging.disable(logging.CRITICAL)
CASOS = {
    "baño propio": [("user", "Tienes lugar del 12 al 14 de enero?"), ("assistant", "¡Hola! Soy el asistente virtual de Aldea Makaua. ¿Cuántas personas serían?"),
                    ("user", "Para 2 personas."), ("assistant", "Sí hay lugar para 2 personas del 12 al 14 de enero (2 noches). Estas son las opciones que te recomiendo:\n\n*M1 · Domo en el corazón de Tepoztlán*"),
                    ("user", "gracias, tendras espacio en la villa con baño propio?")],
    "pide el enlace": [("user", "Hay lugar del 12 al 14 de enero para 2?"), ("assistant", "Sí, la H1 en la Villa, con baño privado. El total es de $2,167 MXN."), ("user", "no me llegó el link de la H1")],
    "opciones": [("user", "Hola, tienen lugar del 12 al 14 de enero para 2 personas?")],
    "avería": [("user", "Soy Ana, estoy en M1 y no sale agua caliente")],
}
for nombre, charla in CASOS.items():
    for _ in range(3):
        out, cotizados = app.preguntar([{"role": r, "content": t} for r, t in charla], f"Ahora es {app.datetime.now(app.TZ):%A %Y-%m-%d %H:%M} en Tepoztlán.")
        print(f"[{nombre}]", "TARJETAS", [f["unidad"] for f in app.elegidas(out, cotizados)], "| AVISO", out["tipo_aviso"], "|", out["respuesta"][:230].replace("\n", " "))
