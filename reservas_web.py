"""Mensajes de WhatsApp de las reservaciones de uvaponiente.com (los mismos momentos que los correos).

La página (Cloudflare Worker) hace POST /web/reserva con el encabezado X-Web-Secret = WEB_SECRET.
Eventos: apartado (solicitud recibida, pago pendiente), confirmada, vencida, cancelada.
- Si el huésped escribió a este número en las últimas 24 h: tarjeta en imagen + texto con los datos.
- Si no: plantilla aprobada por Meta (reserva_*). Mientras Meta no la apruebe, se intenta como texto.
- Al anfitrión (STAFF_NUMBERS "default") le llega el aviso de nuevo apartado.
- Evento "aviso_dueno": reserva nueva (página, efectivo o Airbnb). Se manda solo al número que trae "to"; nunca al huésped.
"""
import io
import logging
import os
import secrets
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger("asistente.reservas")
WEB_SECRET = os.environ.get("WEB_SECRET", "").strip()
TZ = ZoneInfo("America/Mexico_City")
FONTS = Path(__file__).parent / "fonts"
LOGO_URL = "https://uvaponiente.com/marca/uva-icono-correo.png"
MORADO, LILA, GRIS, TEXTO, BORDE, FONDO = "#8a4a82", "#ae64a5", "#616160", "#3d3d3c", "#E7E1E6", "#FBF9FA"
ESTADOS = {  # etiqueta, fondo, color, título, subtítulo
    "apartado": ({"es": "Pago pendiente", "en": "Payment pending"}, "#F1E6EF", MORADO,
                 {"es": "Recibimos tu solicitud", "en": "We received your request"}),
    "confirmada": ({"es": "Confirmada", "en": "Confirmed"}, "#E3F1E8", "#22623A",
                   {"es": "Tu reserva está confirmada", "en": "Your booking is confirmed"}),
    "vencida": ({"es": "Fechas liberadas", "en": "Dates released"}, "#EEEDEC", GRIS,
                {"es": "Tus fechas se liberaron", "en": "Your dates were released"}),
    "cancelada": ({"es": "Cancelada", "en": "Cancelled"}, "#EEEDEC", GRIS,
                  {"es": "Reserva cancelada", "en": "Booking cancelled"}),
}
MESES = {"es": "ene feb mar abr may jun jul ago sep oct nov dic".split(),
         "en": "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()}

TEMPLATES = {
    "reserva_apartado": (
        "Hola {{1}}, recibimos tu solicitud de reserva {{2}} en Uva Poniente Casona Boutique: {{3}}, {{4}}. Total: {{5}}.\n"
        "Para confirmarla, haz tu transferencia y envía el comprobante por este chat antes del {{6}} (hora del centro de México). "
        "Datos para la transferencia: {{7}}\n¡Gracias por reservar directo con nosotros!",
        ["Ana", "48213", "203 · King Suite con Tina", "19–22 dic 2026, 3 noches", "$4,200 MXN", "15 dic, 6:00 p.m.",
         "Banco X, CLABE 000000000000000000, a nombre de Uva Poniente"]),
    "reserva_confirmada": (
        "Hola {{1}}, recibimos tu pago y tu reserva {{2}} está confirmada ✅\n{{3}}, {{4}}.\n"
        "Llegada desde las 3:00 p.m., salida antes de las 11:00 a.m. Dirección: {{5}}. ¡Te esperamos!",
        ["Ana", "48213", "203 · King Suite con Tina", "19–22 dic 2026, 3 noches", "Centro Histórico, Puebla"]),
    "reserva_vencida": (
        "Hola {{1}}, no recibimos a tiempo el comprobante de tu reserva {{2}} ({{3}}, {{4}}), así que las fechas se liberaron, "
        "sin ningún cargo para ti. Si ya pagaste o quieres reservar de nuevo, escríbenos por este chat.",
        ["Ana", "48213", "203 · King Suite con Tina", "19–22 dic 2026"]),
    "reserva_cancelada": (
        "Hola {{1}}, tu reserva {{2}} ({{3}}, {{4}}) fue cancelada y las fechas se liberaron. {{5}}\nGracias por tu interés en Uva Poniente.",
        ["Ana", "48213", "203 · King Suite con Tina", "19–22 dic 2026",
         "No hay ningún cargo para ti. Si tienes dudas, escríbenos por este chat."]),
    "nueva_reservacion": (
        "🔔 Nueva reservación por {{1}}.\nEspacio: {{2}}\nFechas: {{3}}\nHuésped: {{4}}\nTotal: {{5}}\nClave: {{6}}\n"
        "Este aviso se envía cada vez que llega una reservación.",
        ["Airbnb", "Casona Puebla, 203", "19–22 dic 2026, 3 noches", "Ana López, 2 huéspedes", "$4,200 MXN", "48213"]),
}


def norm_phone(p):
    d = "".join(c for c in str(p or "") if c.isdigit())
    if len(d) == 10:
        d = "52" + d
    if len(d) == 13 and d.startswith("521"):
        d = "52" + d[3:]
    return d


def _variantes(wa):
    v = {wa}
    if wa.startswith("52") and len(wa) == 12:
        v.add("521" + wa[2:])
    return v


def _d(s):
    return date.fromisoformat(str(s)[:10])


def fechas(b, lang):
    m = MESES[lang]
    a, z = _d(b["checkin"]), _d(b["checkout"])
    if a.month == z.month and a.year == z.year:
        return f"{a.day}–{z.day} {m[z.month-1]} {z.year}"
    return f"{a.day} {m[a.month-1]} – {z.day} {m[z.month-1]} {z.year}"


def noches(b, lang):
    n = int(b.get("nights") or (_d(b["checkout"]) - _d(b["checkin"])).days)
    return f"{n} {'noche' if n == 1 else 'noches'}" if lang == "es" else f"{n} night{'s' if n != 1 else ''}"


def vence(b, lang):
    if b.get("expires_text"):
        return b["expires_text"]
    try:
        t = datetime.fromisoformat(str(b["expires_at"]).replace("Z", "+00:00")).astimezone(TZ)
    except Exception:  # noqa: BLE001
        return str(b.get("expires_at") or "")
    h = t.strftime("%I:%M").lstrip("0") + (" p.m." if t.hour >= 12 else " a.m.")
    return f"{t.day} {MESES[lang][t.month-1]}, {h}"


def money(n):
    return f"${float(n or 0):,.0f} MXN"


def espacio(b):
    return " · ".join(x for x in [str(b.get("unit") or "").strip(), str(b.get("listing_name") or "").strip()] if x)


# ---------- tarjeta en imagen ----------

_LOGO = {"img": None, "ts": 0}


def _logo(httpx):
    if _LOGO["img"] is None and time.time() - _LOGO["ts"] > 3600:
        _LOGO["ts"] = time.time()
        try:
            from PIL import Image
            r = httpx.get(LOGO_URL, timeout=10)
            _LOGO["img"] = Image.open(io.BytesIO(r.content)).convert("RGBA")
        except Exception as e:  # noqa: BLE001
            log.warning("Sin logo para la tarjeta: %s", type(e).__name__)
    return _LOGO["img"]


def tarjeta_png(evento, b, lang, httpx=None):
    from PIL import Image, ImageDraw, ImageFont
    S = 2  # escala para que se vea nítida
    W = 560 * S
    f = lambda name, size: ImageFont.truetype(str(FONTS / name), size * S)
    serif, sans, bold = "DejaVuSerif.ttf", "DejaVuSans.ttf", "DejaVuSans-Bold.ttf"
    etiqueta, bg_pill, col_pill, titulo = ESTADOS[evento]
    sub = {"apartado": {"es": f"Vence el {vence(b, 'es')}", "en": f"Due {vence(b, 'en')}"},
           "confirmada": {"es": "Pago recibido", "en": "Payment received"},
           "vencida": {"es": "Sin ningún cargo para ti", "en": "No charge to you"},
           "cancelada": {"es": "Las fechas se liberaron", "en": "The dates were released"}}[evento][lang]
    img = Image.new("RGBA", (W + 48 * S, 700 * S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    x0, y0 = 24 * S, 24 * S
    cx = x0 + W // 2
    y = y0 + 22 * S
    logo = _logo(httpx) if httpx else None
    if logo is not None:
        lg = logo.resize((44 * S, 44 * S))
        img.paste(lg, (cx - lg.width // 2, y), lg)
        y += 50 * S
    d.text((cx, y), "uva poniente", font=f(serif, 22), fill=LILA, anchor="mt")
    y += 30 * S
    d.text((cx, y), "C A S O N A   B O U T I Q U E   P U E B L A", font=f(sans, 9), fill=GRIS, anchor="mt")
    y += 34 * S
    px = x0 + 32 * S
    d.text((px, y), titulo[lang], font=f(serif, 25), fill=MORADO)
    y += 46 * S
    pill = etiqueta[lang]
    pw = d.textlength(pill, font=f(bold, 13)) + 24 * S
    d.rounded_rectangle([px, y, px + pw, y + 28 * S], radius=14 * S, fill=bg_pill)
    d.text((px + 12 * S, y + 14 * S), pill, font=f(bold, 13), fill=col_pill, anchor="lm")
    d.text((px + pw + 14 * S, y + 14 * S), money(b.get("total_mxn")), font=f(bold, 22), fill=TEXTO, anchor="lm")
    y += 38 * S
    d.text((px, y), sub, font=f(sans, 14), fill=GRIS)
    y += 34 * S
    bx1 = x0 + W - 32 * S
    d.rounded_rectangle([px, y, bx1, y + 132 * S], radius=12 * S, outline=BORDE, width=S)
    iy = y + 16 * S
    d.text((px + 16 * S, iy), espacio(b)[:44], font=f(serif, 18), fill=MORADO)
    iy += 32 * S
    hu = int(b.get("guests") or 0)
    hues = (f"{hu} huésped" + ("es" if hu != 1 else "")) if lang == "es" else f"{hu} guest" + ("s" if hu != 1 else "")
    d.text((px + 16 * S, iy), f"{fechas(b, lang)} · {noches(b, lang)} · {hues}", font=f(sans, 15), fill=TEXTO)
    iy += 28 * S
    horario = ("Llegada desde las 3:00 pm · salida antes de las 11:00 am" if lang == "es"
               else "Check-in from 3:00 pm · check-out by 11:00 am")
    d.text((px + 16 * S, iy), horario, font=f(sans, 13), fill=GRIS)
    iy += 24 * S
    clave = (f"Clave {b.get('id')}" if lang == "es" else f"Booking {b.get('id')}")
    if b.get("coupon_code"):
        clave += f" · {'Cupón' if lang == 'es' else 'Coupon'} {b['coupon_code']}"
    d.text((px + 16 * S, iy), clave, font=f(sans, 13), fill=GRIS)
    y += 132 * S + 26 * S
    d.text((cx, y), "uvaponiente.com · @uva.poniente", font=f(sans, 13), fill=MORADO, anchor="mt")
    y += 36 * S
    alto = y + 24 * S
    final = Image.new("RGB", (img.width, alto), FONDO)
    ImageDraw.Draw(final).rounded_rectangle([x0, y0, x0 + W, y], radius=16 * S, fill="white", outline=BORDE, width=S)
    final.paste(img.crop((0, 0, img.width, alto)), (0, 0), img.crop((0, 0, img.width, alto)))
    out = io.BytesIO()
    final.save(out, "PNG", optimize=True)
    return out.getvalue()


# ---------- textos ----------

def texto_huesped(evento, b, lang):
    n = (b.get("guest_name") or "").split(" ")[0] or ("huésped" if lang == "es" else "there")
    esp, fe, no, tot = espacio(b), fechas(b, lang), noches(b, lang), money(b.get("total_mxn"))
    if lang == "en":
        if evento == "apartado":
            return (f"Hi {n}! We received your booking request {b.get('id')} at Uva Poniente Casona Boutique 🍇\n"
                    f"{esp}\n{fe} · {no}\nTotal: {tot}\n\nTo confirm it, make your transfer and send the receipt here "
                    f"before {vence(b, 'en')} (Mexico City time).\n\nTransfer details:\n{b.get('bank_info') or 'in your email'}")
        if evento == "confirmada":
            dire = f"\n\n📍 {b['address']}" + (f"\n{b['maps']}" if b.get("maps") else "") if b.get("address") else ""
            return (f"Hi {n}! We received your payment and your booking {b.get('id')} is confirmed ✅\n{esp}\n{fe} · {no}"
                    f"\nSelf check-in from 3:00 pm, check-out by 11:00 am.{dire}\n\nSee you soon!")
        if evento == "vencida":
            return (f"Hi {n}, we didn't receive the transfer receipt in time for booking {b.get('id')} ({esp}, {fe}), "
                    "so the dates were released at no charge. If you already paid or want to book again, just write to us here.")
        return (f"Hi {n}, your booking {b.get('id')} ({esp}, {fe}) was cancelled and the dates were released. "
                f"{b.get('cancel_note') or ''}").strip()
    if evento == "apartado":
        return (f"¡Hola {n}! Recibimos tu solicitud de reserva {b.get('id')} en Uva Poniente Casona Boutique 🍇\n"
                f"{esp}\n{fe} · {no}\nTotal: {tot}\n\nPara confirmarla, haz tu transferencia y envía el comprobante por este "
                f"chat antes del {vence(b, 'es')} (hora del centro de México). Si no lo recibimos a tiempo, las fechas se "
                f"liberan solas, sin ningún cargo.\n\nDatos para la transferencia:\n{b.get('bank_info') or 'en tu correo'}")
    if evento == "confirmada":
        dire = f"\n\n📍 {b['address']}" + (f"\n{b['maps']}" if b.get("maps") else "") if b.get("address") else ""
        return (f"¡Hola {n}! Recibimos tu pago y tu reserva {b.get('id')} está confirmada ✅\n{esp}\n{fe} · {no}\n"
                f"La llegada es autónoma desde las 3:00 p.m. y la salida antes de las 11:00 a.m.{dire}\n\n¡Te esperamos!")
    if evento == "vencida":
        return (f"Hola {n}, no recibimos a tiempo el comprobante de tu reserva {b.get('id')} ({esp}, {fe}), así que las "
                "fechas se liberaron, sin ningún cargo para ti. Si ya pagaste o todavía quieres hospedarte con nosotros, "
                "escríbenos por aquí.")
    return (f"Hola {n}, tu reserva {b.get('id')} ({esp}, {fe}) fue cancelada y las fechas se liberaron. "
            f"{b.get('cancel_note') or ''}").strip()


def params_plantilla(evento, b):
    n = (b.get("guest_name") or "").split(" ")[0] or "huésped"
    base = [n, str(b.get("id")), espacio(b), f"{fechas(b, 'es')}, {noches(b, 'es')}"]
    if evento == "apartado":
        return base + [money(b.get("total_mxn")), vence(b, "es"), b.get("bank_info") or "en tu correo"]
    if evento == "confirmada":
        return base + [b.get("address") or "te la compartimos por este chat"]
    if evento == "vencida":
        return [n, str(b.get("id")), espacio(b), fechas(b, "es")]
    return [n, str(b.get("id")), espacio(b), fechas(b, "es"),
            b.get("cancel_note") or "Si tienes dudas, escríbenos por este chat."]


def texto_anfitrion(b, wa):
    return (f"🆕 Nuevo apartado {b.get('id')} en la página\n{espacio(b)}\n{fechas(b, 'es')} · {noches(b, 'es')} · "
            f"{b.get('guests')} huésp.\nTotal: {money(b.get('total_mxn'))} (pago pendiente, vence {vence(b, 'es')})\n"
            f"Huésped: {b.get('guest_name')} · +{wa}\nPanel: https://uvaponiente.com/admin#reserva-{b.get('id')}")


# ---------- envío ----------

def procesar(A, b):
    """A = módulo app (send_text, send_image, send_template, db, save_msg...)."""
    evento = b.get("evento")
    if evento not in ESTADOS:
        log.warning("Evento de reserva desconocido: %s", evento)
        return
    lang = "en" if str(b.get("lang", "es")).lower().startswith("en") else "es"
    wa = norm_phone(b.get("phone"))
    if len(wa) < 11:
        log.warning("Reserva %s sin WhatsApp válido", b.get("id"))
        return
    if evento == "apartado":
        _avisar_anfitrion(A, b, wa)
    with A.closing(A.db()) as con:
        vs = list(_variantes(wa))
        q = "SELECT wa_id, MAX(ts) FROM mensajes WHERE rol='huesped' AND wa_id IN (%s)" % ",".join("?" * len(vs))
        row = con.execute(q, vs).fetchone()
        to = row[0] if row and row[0] else wa
        ventana = bool(row and row[1] and time.time() - row[1] < 23.5 * 3600)
        texto = texto_huesped(evento, b, lang)
        ok = False
        if ventana:
            try:
                png = tarjeta_png(evento, b, lang, A.httpx)
                tok = secrets.token_urlsafe(16)
                carpeta = A.DATA_DIR / "tarjetas"
                carpeta.mkdir(parents=True, exist_ok=True)
                (carpeta / f"{tok}.png").write_bytes(png)
                base = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
                if base:
                    A.send_image(to, f"{base}/tarjetas/{tok}.png")
                    time.sleep(1.5)
            except Exception as e:  # noqa: BLE001
                log.error("No se pudo crear la tarjeta de %s: %s", b.get("id"), e)
            ok = A.send_text(to, texto)
        if not ok:
            nombre = f"reserva_{evento}"
            if A.template_status(nombre) == "APPROVED":
                ok = A.send_template(to, [A._param(p) for p in params_plantilla(evento, b)], name=nombre)
            if not ok:
                ok = A.send_text(to, texto)  # solo llega si hay ventana abierta
        A.save_msg(con, to, "bot", f"[Mensaje automático de la página: reserva {evento}]\n{texto}")
        con.execute(
            "INSERT INTO contactos (wa_id, propiedad, departamento, humano_ts) VALUES (?,?,?,NULL) "
            "ON CONFLICT(wa_id) DO UPDATE SET propiedad=excluded.propiedad, departamento=excluded.departamento",
            (to, "UVA Poniente", str(b.get("unit") or "")))
        con.commit()
    log.info("Reserva %s (%s) → %s: %s", b.get("id"), evento, to, "enviado" if ok else "NO entregado (sin plantilla aprobada)")


def params_dueno(b):
    hu = int(b.get("guests") or 0)
    quien = (b.get("guest_name") or "sin nombre todavía") + (f", {hu} huésped{'es' if hu != 1 else ''}" if hu else "")
    cuando = f"{fechas(b, 'es')}, {noches(b, 'es')}" if b.get("checkin") and b.get("checkout") else "revísalas en Airbnb"
    total = money(b["total_mxn"]) if b.get("total_mxn") else "consúltalo en Airbnb" if b.get("origen") == "Airbnb" else "sin total"
    lugar = ", ".join(x for x in [str(b.get("brand") or "").strip(), espacio(b)] if x) or "sin identificar"
    return [b.get("origen") or "la página", lugar, cuando, quien, total, str(b.get("id") or "-")]


def avisar_dueno(A, b):
    """Manda el aviso de reserva nueva y devuelve True solo si WhatsApp lo aceptó."""
    to = norm_phone(b.get("to"))
    if len(to) < 11:
        log.warning("Aviso de reserva %s sin número de destino", b.get("id"))
        return False
    ps = [A._param(p) for p in params_dueno(b)]
    if A.template_status("nueva_reservacion") == "APPROVED" and A.send_template(to, ps, name="nueva_reservacion"):
        return True
    # Mientras Meta aprueba la plantilla nueva: la general del equipo, que sí llega fuera de la ventana de 24 h.
    if A.template_status(A.TEMPLATE) == "APPROVED" and A.send_template(to, [
            A._param(f"NUEVA RESERVACIÓN por {ps[0]}: {ps[1]}"), "no aplica",
            A._param(f"Nueva reservación {ps[5]}: {ps[2]}, {ps[3]}, total {ps[4]}"), "no aplica"]):
        return True
    return bool(A.send_text(to, "🔔 Nueva reservación por {}\nEspacio: {}\nFechas: {}\nHuésped: {}\nTotal: {}\nClave: {}".format(*ps)))


def _avisar_anfitrion(A, b, wa):
    nums = A.staff_for("default")
    texto = texto_anfitrion(b, wa)
    aprobada = A.template_status(A.TEMPLATE) == "APPROVED"
    for to in nums:
        if aprobada and A.send_template(to, [A._param(f"UVA Poniente {b.get('unit') or ''}"), A._param(f"+{wa}"),
                                             A._param(f"Nuevo apartado {b.get('id')} en la página: {fechas(b, 'es')}, "
                                                      f"{money(b.get('total_mxn'))}, vence {vence(b, 'es')}"),
                                             A._param(b.get("guest_name"))]):
            continue
        A.send_text(to, texto)
