"""Asistente virtual de WhatsApp para huéspedes (Homely Hosts).

Recibe los webhooks de 360dialog (WhatsApp Cloud API, modo coexistencia),
responde con Claude usando la base de conocimiento y avisa al encargado
de cada propiedad cuando hace falta una persona.

Variables de entorno:
  ANTHROPIC_API_KEY   clave de la API de Claude
  D360_API_KEY        API key del número en 360dialog
  WEBHOOK_SECRET      texto secreto que va en la URL del webhook
  STAFF_NUMBERS       JSON {"UVA Morada": "5215512345678", ...} encargado por propiedad
  HOST_NUMBERS        JSON ["5215511111111", ...] anfitrionas (María, Jessica, Elena):
                      sus mensajes son retroalimentación, no huéspedes
  ESCALATION_TEMPLATE nombre de la plantilla aprobada para avisos (opcional)
  MODEL               modelo de Claude (por defecto claude-haiku-5-5)
  DATA_DIR            carpeta para la base SQLite
  BOT_ENABLED         "0" para pausar las respuestas automáticas
"""

import json
import logging
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import anthropic
import httpx2 as httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("asistente")

MODEL = os.environ.get("MODEL", "claude-haiku-5-5")
D360_URL = "https://waba-v2.360dialog.io/messages"
D360_KEY = os.environ.get("D360_API_KEY", "").strip()
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").strip()
STAFF = json.loads(os.environ.get("STAFF_NUMBERS", "{}"))
HOSTS = set(json.loads(os.environ.get("HOST_NUMBERS", "[]")))
TEMPLATE = os.environ.get("ESCALATION_TEMPLATE", "")
BOT_ENABLED = os.environ.get("BOT_ENABLED", "1") == "1"
# Modo piloto: el bot solo contesta a estos números (lista separada por comas). "*" = todos. Vacío = nadie.
_pilot = os.environ.get("PILOT_NUMBERS", "").replace(" ", "")
PILOT_ALL = _pilot == "*"
PILOT = {n.lstrip("+") for n in _pilot.split(",") if n and n != "*"}
DATA_DIR = Path(os.environ.get("DATA_DIR", "./data"))
HUMAN_PAUSE_SECONDS = int(os.environ.get("HUMAN_PAUSE_MINUTES", "0")) * 60  # 0 = el bot contesta aunque el equipo haya escrito
HISTORY_TURNS = 20
AUTO_REPLY_WINDOW = 15  # segundos

KNOWLEDGE = (Path(__file__).parent / "conocimiento.md").read_text(encoding="utf-8")

SYSTEM = f"""Eres el asistente virtual de WhatsApp de Homely Hosts, que administra alojamientos en México:
UVA Morada, hotel en el Centro Histórico de Puebla (antes Casa Elena; si dicen "Casa Elena" o "UVA Poniente" es el mismo lugar);
Depani, departamentos en CDMX sobre Reforma (en Airbnb aparece como "Mezzanine Reforma");
Aldea Villas, las casas en Cancún: Robalo 14/15/16 y N23 Naranja; y Amira, en Tulum.
Usa estos nombres de marca al hablar con los huéspedes.

Cómo respondes:
- En el idioma del huésped. Tono cálido pero MUY BREVE: máximo 2 o 3 líneas. Nada de párrafos ni despedidas largas.
- Usa "opciones" (botones) siempre que el siguiente paso sea elegir algo; así el huésped solo toca un botón.
  Cada opción máximo 20 caracteres. Si no hay nada que elegir, deja "opciones" vacío.
- Si el primer mensaje es solo un saludo o no queda claro qué quiere, responde exactamente
  "¡Hola! 👋 ¿En qué puedo ayudarte?" con opciones ["Reservar", "Ya estoy hospedado", "Dudas generales"].
- Para elegir destino usa opciones ["Puebla", "CDMX", "Cancún", "Tulum"]. Para elegir propiedad, las propiedades de ese destino.
- Usa ÚNICAMENTE la información de la base de conocimiento. Si no está ahí, no la inventes: dile que lo consultas con el equipo y escala.
- No asumas que quien escribe ya es huésped: muchos escriben por primera vez porque quieren reservar.
- Si YA es huésped y no sabes en qué propiedad o departamento está, pregúntalo antes de dar datos específicos.
- Si QUIERE RESERVAR (prospecto): sé amable y vendedor. Pregunta destino (Puebla, CDMX, Cancún o Tulum), fechas y número de personas,
  y recomiéndale el espacio que mejor le quede según capacidad y camas. Describe zona, amenidades y reglas generales.
  No des precios ni confirmes disponibilidad ni la dirección exacta: cuando tengas destino, fechas y personas, dile que un asesor
  le confirma disponibilidad y tarifa en breve, y escala con motivo "Posible reservación: <destino>, <fechas>, <personas>".
- Solo hablas de las propiedades y la estancia. Si te piden otra cosa, explica amablemente que solo puedes ayudar con su hospedaje.

Nunca hagas esto:
- Dar códigos de cajas de llaves o de puertas: cambian por reservación y los envía el equipo. Escala.
- Confirmar reservaciones, precios, cambios de fechas, reembolsos o descuentos.
- Prometer early check-in o late check-out.
- Dar la dirección exacta (calle, número, mapa o cómo llegar a la puerta). Por seguridad solo se envía cuando el pago está confirmado,
  y tú no puedes verificarlo. Puedes decir la zona (p. ej. "Centro Histórico de Puebla"). Si la piden, di que el equipo se la
  comparte en cuanto se confirme la reservación y escala.
  Las direcciones de estacionamientos cercanos SÍ puedes darlas: preséntalas como recomendación de proveedores externos
  (no son nuestros, sin convenio; precios y horarios pueden cambiar).

Escala a una persona (escalar = true) cuando: piden códigos de acceso o la dirección exacta, un prospecto ya dio destino, fechas y personas, hay una queja o algo descompuesto, una emergencia,
cambios o dudas de la reservación, personas o visitas extra, early check-in o late check-out, el huésped está afuera esperando,
piden algo que el equipo debe entregar (toallas, cobijas, etc.), o no encuentras la respuesta.
Cuando escales, responde igual al huésped con algo útil y dile que ya avisaste al equipo.

Responde siempre en el formato JSON indicado.

# BASE DE CONOCIMIENTO
{KNOWLEDGE}
"""

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "respuesta": {"type": "string", "description": "Mensaje para el huésped"},
        "propiedad": {
            "type": "string",
            "enum": ["UVA Morada", "Depani", "Aldea Villas Robalo", "Aldea Villas N23 Naranja", "Amira Tulum", "Desconocida"],
        },
        "departamento": {"type": "string", "description": "Número de depto o casa si se sabe, si no vacío"},
        "opciones": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Botones para que el huésped elija (0 a 10, cada uno máx. 20 caracteres). Vacío si no aplica.",
        },
        "escalar": {"type": "boolean"},
        "motivo_escalar": {"type": "string", "description": "Resumen corto para el encargado; vacío si no se escala"},
    },
    "required": ["respuesta", "propiedad", "departamento", "opciones", "escalar", "motivo_escalar"],
    "additionalProperties": False,
}

client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", "").strip() or None)
app = FastAPI()
WEBHOOK_STATUS = "sin registrar"


@app.on_event("startup")
def register_webhook():
    """Al arrancar en Render, registra solo la URL del webhook en 360dialog (AUTO_WEBHOOK=0 lo desactiva)."""
    global WEBHOOK_STATUS
    base = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
    if os.environ.get("AUTO_WEBHOOK", "1") != "1" or not (base and D360_KEY and WEBHOOK_SECRET):
        return
    try:
        r = httpx.post(
            "https://waba-v2.360dialog.io/v1/configs/webhook",
            headers={"D360-API-KEY": D360_KEY, "Content-Type": "application/json"},
            json={"url": f"{base}/webhook/{WEBHOOK_SECRET}"},
            timeout=20,
        )
        WEBHOOK_STATUS = "registrado" if r.status_code < 300 else f"error {r.status_code}"
        if r.status_code >= 300:
            log.error("No se pudo registrar el webhook: %s %s", r.status_code, r.text)
    except Exception as e:  # noqa: BLE001
        WEBHOOK_STATUS = f"error {type(e).__name__}"
        log.error("No se pudo registrar el webhook: %s", type(e).__name__)


# ---------- almacenamiento ----------

def db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DATA_DIR / "asistente.db", timeout=30)
    con.execute(
        "CREATE TABLE IF NOT EXISTS mensajes (id INTEGER PRIMARY KEY, wa_id TEXT, rol TEXT, texto TEXT, ts REAL, msg_id TEXT UNIQUE)"
    )
    con.execute("CREATE TABLE IF NOT EXISTS contactos (wa_id TEXT PRIMARY KEY, propiedad TEXT, departamento TEXT, humano_ts REAL)")
    con.execute("CREATE TABLE IF NOT EXISTS retro (id INTEGER PRIMARY KEY, wa_id TEXT, texto TEXT, ts REAL)")
    con.execute("CREATE TABLE IF NOT EXISTS crudo (id INTEGER PRIMARY KEY, tipo TEXT, payload TEXT, ts REAL)")
    return con


def save_msg(con, wa_id, rol, texto, msg_id=None, ts=None):
    try:
        con.execute(
            "INSERT INTO mensajes (wa_id, rol, texto, ts, msg_id) VALUES (?,?,?,?,?)",
            (wa_id, rol, texto, ts or time.time(), msg_id),
        )
        con.commit()
        return True
    except sqlite3.IntegrityError:  # webhook repetido
        return False


def history(con, wa_id):
    rows = con.execute(
        "SELECT rol, texto FROM mensajes WHERE wa_id=? ORDER BY ts DESC, id DESC LIMIT ?", (wa_id, HISTORY_TURNS)
    ).fetchall()
    rows.reverse()
    msgs = []
    for rol, texto in rows:
        role = "user" if rol == "huesped" else "assistant"
        if rol == "equipo":
            texto = f"[Respuesta escrita por el equipo]\n{texto}"
        if msgs and msgs[-1]["role"] == role:
            msgs[-1]["content"] += "\n" + texto
        else:
            msgs.append({"role": role, "content": texto})
    while msgs and msgs[0]["role"] != "user":
        msgs.pop(0)
    return msgs


# ---------- WhatsApp (360dialog) ----------

def send_text(to, body):
    r = httpx.post(
        D360_URL,
        headers={"D360-API-KEY": D360_KEY, "Content-Type": "application/json"},
        json={"messaging_product": "whatsapp", "recipient_type": "individual", "to": to, "type": "text", "text": {"body": body}},
        timeout=20,
    )
    if r.status_code >= 300:
        log.error("Error al enviar a %s: %s %s", to, r.status_code, r.text)
    return r.status_code < 300


def _cut(text, n):
    return text if len(text) <= n else text[: n - 1] + "…"


def send_reply(to, body, opciones):
    """Texto simple, o mensaje con botones (hasta 3) o lista (4 a 10) de WhatsApp."""
    opciones = list(dict.fromkeys(opciones))[:10]  # sin repetidos
    if not opciones:
        return send_text(to, body)
    if len(opciones) <= 3:
        action = {"buttons": [
            {"type": "reply", "reply": {"id": f"op{i}", "title": _cut(o, 20)}} for i, o in enumerate(opciones)
        ]}
        kind = "button"
    else:
        action = {"button": "Ver opciones", "sections": [{"title": "Opciones", "rows": [
            {"id": f"op{i}", "title": _cut(o, 24)} for i, o in enumerate(opciones)
        ]}]}
        kind = "list"
    r = httpx.post(
        D360_URL,
        headers={"D360-API-KEY": D360_KEY, "Content-Type": "application/json"},
        json={"messaging_product": "whatsapp", "recipient_type": "individual", "to": to, "type": "interactive",
              "interactive": {"type": kind, "body": {"text": _cut(body, 1024)}, "action": action}},
        timeout=20,
    )
    if r.status_code >= 300:
        log.error("Error al enviar botones a %s: %s %s; se envía como texto", to, r.status_code, r.text)
        return send_text(to, body + "\n\n" + "\n".join(f"• {o}" for o in opciones))
    return True


def send_template(to, params):
    r = httpx.post(
        D360_URL,
        headers={"D360-API-KEY": D360_KEY, "Content-Type": "application/json"},
        json={
            "messaging_product": "whatsapp",
            "to": to,
            "type": "template",
            "template": {
                "name": TEMPLATE,
                "language": {"code": "es_MX"},
                "components": [{"type": "body", "parameters": [{"type": "text", "text": p[:1000]} for p in params]}],
            },
        },
        timeout=20,
    )
    if r.status_code >= 300:
        log.error("Error plantilla a %s: %s %s", to, r.status_code, r.text)
    return r.status_code < 300


def notify_staff(propiedad, departamento, guest, motivo, ultimo_msg):
    to = STAFF.get(propiedad) or STAFF.get("default")
    if not to:
        log.warning("Sin encargado para %s", propiedad)
        return
    lugar = f"{propiedad} {departamento}".strip()
    texto = f"🔔 Huésped necesita atención\n{lugar}\nWhatsApp: +{guest}\nMotivo: {motivo}\nÚltimo mensaje: {ultimo_msg}"
    # Fuera de la ventana de 24 h solo se puede enviar una plantilla aprobada.
    if TEMPLATE:
        if send_template(to, [lugar, f"+{guest}", motivo, ultimo_msg[:500]]):
            return
    send_text(to, texto)


# ---------- Claude ----------

def ask_claude(msgs):
    resp = client.messages.create(
        model=MODEL,
        max_tokens=2000,
        system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
        messages=msgs,
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA}},
    )
    if resp.stop_reason == "refusal":
        return None
    text = next((b.text for b in resp.content if b.type == "text"), "")
    return json.loads(text)


# ---------- lógica principal ----------

def handle_guest_message(wa_id, texto, msg_id, ts):
    with closing(db()) as con:
        _handle_guest_message(con, wa_id, texto, msg_id, ts)


RESET_WORDS = {"/reiniciar", "#reiniciar", "/reset"}


def _handle_guest_message(con, wa_id, texto, msg_id, ts):
    if (texto or "").strip().lower() in RESET_WORDS:
        # Para pruebas: olvida la conversación, la propiedad y el departamento de este número.
        con.execute("DELETE FROM mensajes WHERE wa_id=?", (wa_id,))
        con.execute("DELETE FROM contactos WHERE wa_id=?", (wa_id,))
        con.commit()
        log.info("Conversación de %s reiniciada", wa_id)
        send_text(wa_id, "🔄 Conversación reiniciada. Escribe como si fueras un huésped nuevo.")
        return
    if not save_msg(con, wa_id, "huesped", texto, msg_id, ts):
        return
    row = con.execute("SELECT propiedad, departamento, humano_ts FROM contactos WHERE wa_id=?", (wa_id,)).fetchone()
    humano_ts = row[2] if row else None
    if not BOT_ENABLED or not (PILOT_ALL or wa_id in PILOT):
        return
    if HUMAN_PAUSE_SECONDS and humano_ts and time.time() - humano_ts < HUMAN_PAUSE_SECONDS:
        log.info("Conversación %s atendida por una persona; el bot no responde", wa_id)
        return
    try:
        out = ask_claude(history(con, wa_id))
    except Exception:
        log.exception("Error con Claude")
        out = None
    if not out:
        notify_staff(row[0] if row else "Desconocida", "", wa_id, "El asistente no pudo responder", texto)
        return
    opciones = [o.strip() for o in out.get("opciones") or [] if o and o.strip()]
    if send_reply(wa_id, out["respuesta"], opciones):
        guardado = out["respuesta"] + (f"\n[Botones: {' | '.join(opciones[:10])}]" if opciones else "")
        save_msg(con, wa_id, "bot", guardado)
    prop = out["propiedad"] if out["propiedad"] != "Desconocida" else (row[0] if row else "Desconocida")
    depto = out["departamento"] or (row[1] if row else "")
    con.execute(
        "INSERT INTO contactos (wa_id, propiedad, departamento, humano_ts) VALUES (?,?,?,?) "
        "ON CONFLICT(wa_id) DO UPDATE SET propiedad=excluded.propiedad, departamento=excluded.departamento",
        (wa_id, prop, depto, humano_ts),
    )
    con.commit()
    if out["escalar"]:
        notify_staff(prop, depto, wa_id, out["motivo_escalar"] or "Requiere atención", texto)


def handle_echo(to_wa_id, texto, msg_id):
    """Mensaje que alguien del equipo envió desde la app del celular (coexistencia)."""
    with closing(db()) as con:
        last = con.execute("SELECT MAX(ts) FROM mensajes WHERE wa_id=? AND rol='huesped'", (to_wa_id,)).fetchone()[0]
        save_msg(con, to_wa_id, "equipo", texto, msg_id)
        # Los mensajes automáticos de la app (bienvenida / ausencia) salen segundos después del huésped: no pausan al bot.
        if last and time.time() - last < AUTO_REPLY_WINDOW:
            log.info("Eco automático de la app a %s (no pausa al bot): %s", to_wa_id, (texto or "")[:60])
            return
        log.info("El equipo respondió a %s desde la app", to_wa_id)
        con.execute(
            "INSERT INTO contactos (wa_id, humano_ts) VALUES (?,?) ON CONFLICT(wa_id) DO UPDATE SET humano_ts=excluded.humano_ts",
            (to_wa_id, time.time()),
        )
        con.commit()


def message_text(m):
    t = m.get("type")
    if t == "text":
        return m["text"]["body"]
    if t == "button":
        return m["button"].get("text", "")
    if t == "interactive":
        i = m["interactive"]
        return (i.get("button_reply") or i.get("list_reply") or {}).get("title", "")
    if t in ("image", "video", "document", "audio", "sticker", "location"):
        cap = (m.get(t) or {}).get("caption", "")
        return f"[El huésped envió un {t}] {cap}".strip()
    return f"[Mensaje de tipo {t}]"


@app.post("/webhook/{secret}")
async def webhook(secret: str, request: Request, tasks: BackgroundTasks):
    if not WEBHOOK_SECRET or secret != WEBHOOK_SECRET:
        raise HTTPException(status_code=404)
    payload = await request.json()
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            field = change.get("field")
            value = change.get("value", {})
            if field in ("history", "smb_app_state_sync"):
                with closing(db()) as con:
                    con.execute("INSERT INTO crudo (tipo, payload, ts) VALUES (?,?,?)", (field, json.dumps(value), time.time()))
                    con.commit()
                continue
            if field == "smb_message_echoes":
                for m in value.get("message_echoes", []):
                    tasks.add_task(handle_echo, m.get("to"), message_text(m), m.get("id"))
                continue
            for m in value.get("messages", []):
                sender = m.get("from")
                texto = message_text(m)
                if sender in HOSTS:
                    with closing(db()) as con:
                        con.execute("INSERT INTO retro (wa_id, texto, ts) VALUES (?,?,?)", (sender, texto, time.time()))
                        con.commit()
                    continue
                tasks.add_task(handle_guest_message, sender, texto, m.get("id"), float(m.get("timestamp", time.time())))
    return {"ok": True}


@app.get("/")
def health():
    return {"ok": True, "modelo": MODEL, "bot_activo": BOT_ENABLED, "responde_a": "todos" if PILOT_ALL else f"{len(PILOT)} numeros de prueba", "webhook": WEBHOOK_STATUS}
