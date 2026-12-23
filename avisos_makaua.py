"""Aviso al dueño cuando entra una reservación nueva en Aldea Makaua (aldeamakaua.com o Airbnb).

La página de Makaua hace POST /makaua/reserva con el encabezado X-Makaua-Secret. Aquí solo se guarda la
huella SHA-256 de esa clave (al azar, 256 bits), así que no hace falta otra variable en Render.
Solo le escribe al número del dueño que manda la página; nunca al huésped.
"""
import hashlib
import hmac
import logging
import os

import reservas_web as R

log = logging.getLogger("asistente.makaua")
KEY_SHA256 = os.environ.get("MAKAUA_KEY_SHA256", "1c8d444dc2c4635014713f18070953df5e544d066c7a7aef2eb5c581d2d950ec").strip().lower()
TEMPLATE = "aviso_reserva_makaua"
TEMPLATES = {
    TEMPLATE: (
        "🏡 Nueva reservación en Aldea Makaua.\nOrigen: {{1}}\nEspacio: {{2}}\nFechas: {{3}}\nHuésped: {{4}}\n"
        "Total: {{5}}\nClave: {{6}}\nEste es un aviso automático de tu página.",
        ["Airbnb", "M1 · Domo 1", "19–22 dic 2026, 3 noches", "Ana López, 2 personas", "$4,200 MXN", "HMABC12345"]),
}


def autorizado(clave):
    return hmac.compare_digest(hashlib.sha256((clave or "").encode()).hexdigest(), KEY_SHA256)


def params(b):
    n = int(b.get("guests") or 0)
    huesped = str(b.get("guest_name") or "nombre pendiente, ver en Airbnb")
    if n:
        huesped += f", {n} {'persona' if n == 1 else 'personas'}"
    total = R.money(b["total_mxn"]) if b.get("total_mxn") is not None else "ver en Airbnb"
    return [str(b.get("origen") or "-"), R.espacio(b) or "-", f"{R.fechas(b, 'es')}, {R.noches(b, 'es')}", huesped, total, str(b.get("id") or "-")]


def procesar(A, b):
    """Devuelve True solo si WhatsApp aceptó el mensaje; si no, la página lo reintenta."""
    to = R.norm_phone(b.get("to"))
    if len(to) < 11:
        return False
    p = params(b)
    ok = False
    if A.template_status(TEMPLATE) == "APPROVED":
        ok = A.send_template(to, [A._param(x) for x in p], name=TEMPLATE)
    elif A.template_status(A.TEMPLATE) == "APPROVED":  # mientras Meta aprueba la nueva
        ok = A.send_template(to, [A._param(f"Aldea Makaua, {p[1]}"), A._param("no aplica"),
                                  A._param(f"NUEVA RESERVACIÓN ({p[0]}): {p[2]}. {p[3]}. Total: {p[4]}. Clave {p[5]}"),
                                  A._param("ninguno, es un aviso automático")])
    log.info("Aviso Makaua %s: %s", b.get("id"), "aceptado" if ok else "NO enviado")
    return ok
