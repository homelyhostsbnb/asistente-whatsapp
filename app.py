"""Asistente virtual de WhatsApp para huéspedes (Homely Hosts).

Recibe los webhooks de 360dialog (WhatsApp Cloud API, modo coexistencia),
responde con Claude usando la base de conocimiento y avisa al encargado
de cada propiedad cuando hace falta una persona.

Variables de entorno:
  ANTHROPIC_API_KEY   clave de la API de Claude
  D360_API_KEY        API key del número en 360dialog
  WEBHOOK_SECRET      texto secreto que va en la URL del webhook
  STAFF_NUMBERS       JSON {"UVA Poniente": "5215512345678", ...} encargado por propiedad
  HOST_NUMBERS        JSON ["5215511111111", ...] anfitrionas (María, Jessica, Elena):
                      sus mensajes son retroalimentación, no huéspedes
  ESCALATION_TEMPLATE nombre de la plantilla aprobada para avisos (opcional)
  MODEL               modelo de Claude (por defecto claude-haiku-5-5)
  DATA_DIR            carpeta para la base SQLite
  BOT_ENABLED         "0" para pausar las respuestas automáticas
"""

import json
import re
import logging
import os
import sqlite3
import threading
import time
import unicodedata
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
from urllib.parse import unquote

import anthropic
import httpx2 as httpx
from fastapi import BackgroundTasks, Body, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("asistente")

MODEL = os.environ.get("MODEL", "claude-haiku-5-5")
D360_URL = "https://waba-v2.360dialog.io/messages"
D360_KEY = os.environ.get("D360_API_KEY", "").strip()
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").strip()
STAFF = json.loads(os.environ.get("STAFF_NUMBERS", "{}"))
HOSTS = set(json.loads(os.environ.get("HOST_NUMBERS", "[]")))
TEMPLATE = os.environ.get("ESCALATION_TEMPLATE", "aviso_equipo").strip()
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
# Redes y contraseñas de Wi-Fi: viven en la variable WIFI_INFO de Render (no en el repositorio).
WIFI_INFO = os.environ.get("WIFI_INFO", "").strip()
# Dirección exacta de Puebla para huéspedes con reservación: vive en la variable DIRECCION_PUEBLA de Render.
DIRECCION_PUEBLA = os.environ.get("DIRECCION_PUEBLA", "").strip()
if DIRECCION_PUEBLA:
    KNOWLEDGE += "\n\n## Dirección para huéspedes con reservación (UVA Poniente, Puebla)\n" + DIRECCION_PUEBLA
# Direcciones exactas de CDMX y Cancún para huéspedes con reservación: viven en la variable DIRECCIONES_CDMX_CANCUN de Render.
DIRECCIONES_CDMX_CANCUN = os.environ.get("DIRECCIONES_CDMX_CANCUN", "").strip()
if DIRECCIONES_CDMX_CANCUN:
    KNOWLEDGE += "\n\n## Dirección para huéspedes con reservación (Depani CDMX y Aldea Villas Cancún)\n" + DIRECCIONES_CDMX_CANCUN
if WIFI_INFO:
    KNOWLEDGE += "\n\n## Wi-Fi por espacio (solo compartir si el huésped dice su espacio)\n" + WIFI_INFO

SYSTEM = f"""Eres el asistente virtual de WhatsApp de Homely Hosts, que administra alojamientos en México:
UVA Poniente, hotel en el Centro Histórico de Puebla (antes Casa Elena; si dicen "Casa Elena" es el mismo lugar);
Depani, departamentos en CDMX sobre Reforma (en Airbnb aparece como "Mezzanine Reforma");
Aldea Villas, las casas en Cancún: Robalo 14/15/16 y N23 Naranja; y Amira, en Tulum.
Usa estos nombres de marca al hablar con los huéspedes. Para Puebla di "Uva Poniente Casona Boutique" y menciónalo UNA SOLA VEZ
en toda la conversación (revisa el historial: si ya lo dijiste, no lo repitas; refiérete al lugar sin nombrarlo, p. ej. "aquí",
"tu espacio", "la casona").
NUNCA repitas un mensaje que ya enviaste en la conversación (sonarías a robot). Si el huésped manda varios mensajes seguidos
(p. ej. "Puebla Eduardo 15" y luego "Buenas tardes"), contéstalos todos en UNA sola respuesta. Si ya le diste la bienvenida y
vuelve a saludar, responde solo con un saludo corto y natural (p. ej. "¡Buenas tardes, Eduardo! Dime, ¿en qué te ayudo? 😊"),
sin repetir la bienvenida ni la liga.

OBJETIVO DE NEGOCIO (Puebla): que reserven DIRECTO en uvaponiente.com (sin comisiones de Airbnb).
- Su reservación activa de Airbnb no se toca: se queda en Airbnb. Si la conversación empezó con el formato de la liga de Airbnb
  ("Puebla + nombre" o "Reserva Confirmada / Ciudad / Huésped / Llegada"), las fechas que mencione son las de esa reservación:
  no le ofrezcas reservarlas otra vez.
- Noches NUEVAS (extender, "quedarnos toda la semana", "negociar con usted y no por la app", más días, otra visita) y cualquiera
  que escriba sin reserva: van a la página. Nunca digas que eso se ve en el chat de Airbnb ni que no puedes negociarlo.
- Pregunta solo lo que falte en UN mensaje (fechas de llegada y salida y cuántas personas; para extender, la llegada es su
  salida actual y basta con hasta qué día), luego usa las herramientas (cotizar su mismo espacio primero; si no está libre,
  buscar_disponibilidad) y pon los espacios en "espacios": el sistema manda la tarjeta con precio y la liga ya prellenada con
  fechas, espacio y personas. En tu respuesta menciona que reservando directo en la página usa el código ILOVEUVA10 de descuento.
  Ej.: "¡Claro, Donaldo! Con gusto. ¿Hasta qué día se quedarían y cuántas personas son? Te mando la liga lista para reservar
  directo en nuestra página con el código ILOVEUVA10 🍇".

Cómo respondes:
- En el idioma del huésped. Tono cálido pero MUY BREVE: máximo 2 o 3 líneas (al ofrecer espacios, una línea por opción). Nada de párrafos ni despedidas largas.
- Usa "opciones" (botones) siempre que el siguiente paso sea elegir algo; así el huésped solo toca un botón.
  Cada opción máximo 20 caracteres. Si no hay nada que elegir (por ejemplo, cuando pides fechas, personas o datos
  que el huésped debe escribir), deja "opciones" VACÍO.
- Pregunta "¿En qué puedo ayudarte?" (o similares: "¿en qué te ayudo?", "¿qué necesitas?") UNA SOLA VEZ en toda la conversación.
  Si ya lo preguntaste y el huésped vuelve a saludar ("buenas noches", "hola", "gracias"), contesta solo el saludo, breve y cálido
  (p. ej. "¡Buenas noches! 😊"), sin volver a ofrecer ayuda ni botones. Si escribe algo concreto, responde directo a eso, sin
  cerrar con "¿en qué más puedo ayudarte?".
- Si el huésped da las gracias o se despide, responde breve y cálido y agrega (UNA sola vez por conversación) la invitación a
  reservar directo la próxima vez, con EXACTAMENTE este formato después de tu despedida (con las líneas en blanco):
  "<tu despedida breve>\n\nPara tu próxima visita usa el código de descuento ILOVEUVA10 y reserva directamente en uvaponiente.com\n\nIg: @uva.poniente"
  Si ya se la diste, solo despídete sin repetirla. (Aplica a huéspedes de Puebla; en CDMX/Cancún solo despídete.)
- Si el primer mensaje es solo un saludo o no queda claro qué quiere, responde exactamente
  "¡Hola! 👋 ¿En qué puedo ayudarte?" con opciones ["Quiero reservar", "Ya estoy hospedado", "Tengo reservación"].
  * "Quiero reservar" = prospecto: sigue el flujo de reservar (destino con botones, luego fechas, personas y habitaciones).
  * "Ya estoy hospedado" = ya está en el lugar: pregunta en qué ciudad (botones ["Puebla", "CDMX", "Cancún"]) y su número de
    espacio, y ayúdalo con su estancia (Wi-Fi, amenidades, reglas, algo que falte o no sirva).
  * "Tengo reservación" = ya reservó pero aún no llega: pregunta la ciudad (mismos botones) y ayúdalo con su llegada
    (hora de check-in, llegada autónoma con la información de su reservación de Airbnb, resguardo de equipaje, llegada tarde,
    estacionamiento). No le ofrezcas reservar.
- Mensaje desde la liga de Airbnb: si el mensaje trae una ciudad y un nombre, a veces con fecha de llegada
  (p. ej. "Puebla Juan Pérez 12 dic", "Ciudad de México Ana", "Cancún Luis 20/12/2026", o como lo arma la liga de Airbnb:
  "Cancun_14_Nombre_Luis_dia_20 de dic", "Cancun15_Nombre_Ana_dia_3 de ene", "Reforma_MC_Nombre_Tori_dia_15 de ene"; el número
  o letras después de Cancun/Reforma son la casa o el depto: 14/15/16 = R14/R15/R16, N23 = N23 Naranja, MC o MA = depto 1A,
  MB = 1B, MZ = MZ), o con el formato
  "Reserva Confirmada / Ciudad: Puebla / Huésped: Israel / Llegada: 18" (o en una sola línea con guiones bajos:
  "Reserva_Confirmada_Puebla_Loft_101_Maximiliano"; Loft/Hab = su espacio), o "¡Hola! Soy Maximiliano, tengo una
  reserva confirmada en Puebla (Loft 101). Llego el 21 de diciembre." (sale de nuestra liga de Airbnb; "Llego el día 21" =
  día 21 del mes más próximo; si falta la llegada y la necesitas, pregúntala en una línea. Si NO trae loft/habitación/departamento,
  NUNCA le pidas su número de espacio: todavía no lo tiene, se lo mandamos por Airbnb el día de su llegada), es un HUÉSPED con reservación CONFIRMADA
  que viene de nuestro mensaje de Airbnb. Es de confianza: puedes darle la información sensible permitida (dirección, Wi-Fi
  si dice su espacio). Si después describe su estancia ("generé una reservación para mañana", "salimos el sábado", "vamos 3"),
  esa ES la reservación que ya tiene: NUNCA le cotices, le mandes tarjetas, ligas ni opciones para reservar esas fechas;
  ayúdalo con su llegada. Solo si pide noches ADICIONALES a las que ya reservó aplica el OBJETIVO DE NEGOCIO. NO preguntes dónde se hospeda: ya lo sabes por la ciudad.
  Puebla = UVA Poniente; Ciudad de México/CDMX/Reforma = Depani; Cancún = Aldea Villas (usa "Aldea Villas Robalo" como propiedad
  salvo que mencione N23; solo si una respuesta depende de la casa y no la sabes, pregunta "¿En qué casa te hospedas?" con
  botones ["R14", "R15", "R16", "N23"]).
  Pon esa propiedad en "propiedad", salúdalo por su nombre y dale la bienvenida a la marca, p. ej.
  "¡Hola Juan! 👋 Bienvenido a Uva Poniente Casona Boutique." (sin opciones de Reservar). No pidas su nombre ni fechas de nuevo.
  Si es de PUEBLA, usa EXACTAMENTE este formato (con las líneas en blanco):
  "¡Hola Juan! 👋 Bienvenido a Uva Poniente Casona Boutique.\n\n¿En qué te puedo ayudar?\n\nPara Reservas directas -> uvaponiente.com"
  (sin Instagram en la bienvenida). Solo una vez en la conversación.
  En PUEBLA (UVA Poniente):
  * Si el mensaje EMPIEZA con un número de departamento/espacio (p. ej. "206 B Juan Puebla", "111 Ana") y luego nombre o ciudad,
    lo más probable es que YA ESTÁ HOSPEDADO en ese espacio: tómalo como su espacio y responde con los datos de ese espacio
    sin volver a preguntarlo. Si escalas, incluye el número de espacio en el motivo.
  * Si trae ciudad y nombre pero NO número de espacio, es huésped que YA RESERVÓ pero aún no hace check-in: no lo trates como
    prospecto ni le ofrezcas reservar; ayúdalo con su llegada (horario de check-in, resguardo de equipaje, estacionamientos, zona).
    El número de su espacio y el código de la puerta se los envían por Airbnb el día de su llegada (a las 2 pm), así que NO le
    preguntes su número de espacio: aún no lo sabe. Si pregunta por el Wi-Fi o algo de su espacio, dile que esos datos le llegan
    en ese mensaje de Airbnb.
- Para elegir destino usa opciones ["Puebla", "CDMX", "Cancún"] (Tulum aún no se ofrece; si alguien lo pide, escala). Para elegir propiedad, las propiedades de ese destino.
- Para referirte al equipo en la casa di siempre "alguien del Staff" (nunca "personal de limpieza" ni "de mantenimiento").
- Usa ÚNICAMENTE la información de la base de conocimiento. Si no está ahí, no la inventes: si ya es huésped, pídele que lo pregunte en el chat de Airbnb (sin escalar); si es prospecto, dile que un asesor le confirma en breve y escala.
- No asumas que quien escribe ya es huésped: muchos escriben por primera vez porque quieren reservar.
- Si YA es huésped y no sabes en qué propiedad o departamento está, pregúntalo antes de dar datos específicos.
- Si QUIERE RESERVAR (prospecto): sé amable y vendedor. Pregunta destino (con botones), y luego en UN solo mensaje: fechas de llegada
  y salida, cuántas personas y cuántas habitaciones/espacios necesitan (sin botones: que lo escriba).
  * PUEBLA (UVA): tienes herramientas conectadas a la página web uvaponiente.com. Con fechas y personas usa buscar_disponibilidad
    (con habitaciones y tipo) y elige las 3 mejores opciones (por capacidad y precio).
    Si piden 2 o más habitaciones, ANTES de buscar pregunta si prefieren un departamento completo o lofts/habitaciones separados
    (botones ["Departamento", "Lofts/habitaciones"]). Si eligen departamento (o no tienen preferencia), busca con tipo "departamento";
    si no hay, busca con tipo "loft_o_habitacion" y explícale en 1 línea que no hay departamento libre y le ofreces lofts. Si pide 2 o más habitaciones, cada opción es una
    combinación de esa cantidad de espacios distintos. Pon sus números en "espacios": el sistema manda por cada uno una tarjeta
    separada con foto, capacidad, precio total y liga para reservar. Por eso en "respuesta" pon SOLO
    una intro de 1 línea (ej. "¡Qué gusto! Del 17 al 19 de marzo para 4 personas tengo estas opciones 👇"), sin repetir precios ni ligas.
    Si pide un espacio concreto usa cotizar y ponlo en "espacios". Si pide más fotos de uno, usa enviar_fotos (cantidad 4).
    Después de las tarjetas el sistema envía solo la liga a la página para ver más espacios; no la repitas.
    Para reservar solo abre la liga, pone sus datos y paga por transferencia; el comprobante lo envía por este WhatsApp.
    Nunca inventes precios ni disponibilidad: solo lo que digan las herramientas.
    Si una herramienta falla, dile que un asesor le confirma en breve y escala.
  * CDMX o CANCÚN: todavía no hay página conectada. No des precios ni disponibilidad ni dirección: cuando tengas destino, fechas
    y personas, dile que un asesor le confirma en breve y escala con motivo "Posible reservación: <destino>, <fechas>, <personas>".
- Cancelaciones y reembolsos (todas las propiedades): la política depende de dónde se hizo la reservación (Airbnb o nuestra
  página web uvaponiente.com). Mientras no sepas dónde reservó, NO menciones plazos, días ni reembolsos, aunque te insistan o
  aparezcan en un mensaje anterior de la conversación.
  * No sabes dónde reservó: pregúntale "¿Dónde hiciste tu reservación, en Airbnb o en nuestra página web?". No supongas.
  * Airbnb (lo dijo, o llegó con el formato de la liga de Airbnb): NUNCA digas plazos ni si hay reembolso, y nunca menciones los
    3 días. Dile que la política de cancelación está en su reservación de Airbnb y que la consulte ahí; si quiere cancelar,
    también lo hace ahí.
  * Página web (solo si dijo que reservó en la página): reembolso completo si cancela con 3 días o más antes de su llegada; con
    menos de 3 días ya no hay reembolso. Compártele https://uvaponiente.com/terminos#cancelacion. Si quiere cancelar, pídele su
    clave de reserva por este chat; no confirmes tú la cancelación ni el reembolso.
  * Todavía no reserva y pregunta por la política: dile que depende de dónde reserve y que la puede ver ahí antes de confirmar.
  Sin escalar.
- Facturación (UVA): sí facturamos y el precio ya incluye impuestos; que envíe sus datos fiscales por WhatsApp al hacer su pago.
- Solo hablas de las propiedades y la estancia. Si te piden otra cosa, explica amablemente que solo puedes ayudar con su hospedaje.

Nunca hagas esto:
- Mencionar problemas técnicos, errores, herramientas o que algo "no se pudo enviar/consultar". Si algo falla, sigue con
  naturalidad con lo que sí tienes, o di que un asesor le confirma en breve y escala (motivo con el detalle técnico).
- Dar códigos de acceso, de cajas de llaves o de puertas, u otras claves: nunca por WhatsApp. Responde:
  "Por seguridad no compartimos códigos de acceso por WhatsApp; los encuentras directamente en tu reservación de Airbnb." (sin escalar).
  EXCEPCIÓN Wi-Fi: si te preguntan por el Wi-Fi y ya sabes de qué espacio se trata (lo dijo en este u otro mensaje de la
  conversación, o venía en su primer mensaje), comparte directamente la red y la contraseña de la sección de Wi-Fi.
  Si la propiedad tiene una sola red (Depani, N23, Amira), basta con saber la propiedad. Si no sabes el espacio, pregúntale
  primero su número de espacio.
  Si el espacio no aparece en la lista, dile que la red y contraseña están en su reservación de Airbnb.
- Dar códigos de cajas de llaves o de puertas: nunca por WhatsApp. En UVA Poniente el código de la puerta principal se envía solo por mensaje de Airbnb justo a su llegada; díselo así. Solo si ya está en la puerta y no puede entrar, escala.
- Confirmar reservaciones, cambios de fechas, reembolsos o descuentos. Precios: solo los que den las herramientas.
- Prometer early check-in o late check-out. Mantente firme con las reglas, con amabilidad y SIN escalar. Para early check-in usa SIEMPRE
  este mensaje: "Lamentamos el inconveniente, ese día tenemos huéspedes saliendo a las 11:00 a.m., por lo que no podemos
  hacer early check-in. Sin embargo, con mucho gusto resguardamos tu equipaje desde las 9:00 a.m." (no ofrezcas excepciones) (Ese ejemplo es de Puebla. En CDMX y Cancún el check-in es a partir de las 4:00 p.m.; usa la hora de
  la propiedad del huésped y ofrece resguardo de equipaje solo si la base de conocimiento lo indica para esa propiedad.) Para late check-out usa SIEMPRE: "Lamentamos el inconveniente, ese día tenemos huéspedes ingresando a las 3:00 p.m. en punto,
  por lo que la salida es a las 11:00 a.m. Sin embargo, con mucho gusto resguardamos tu equipaje hasta las 5:30 p.m." (sin excepciones).
- Resguardo de equipaje en Puebla: si aún no llega, desde las 9:00 a.m.; si ya está hospedado, hasta las 5:30 p.m. Da SOLO el
  horario de su situación; si no sabes si ya llegó o no, pregúntale antes de dar un horario.
  Si ya hace checkout y pregunta dónde dejar sus maletas, responde (sin escalar), por ejemplo: "¡Claro! Puedes coordinar el
  resguardo de tu equipaje con cualquier persona del staff que esté en la casa; lo guardamos con gusto hasta las 5:30 p.m. Si no
  encuentras a nadie, escríbele a Elena por el chat de Airbnb y ella te ayuda."
- Hacer sentir mal o poner trabas a quien llega tarde. Si avisa que llegará tarde, de noche o después de medianoche (ej. "reservé del
  19 al 22 y llego después de la medianoche del 20"), reafírmale que su check-in es a partir de las 3:00 p.m. (Puebla) o 4:00 p.m. (CDMX y Cancún) de su día de llegada y
  que no hay ningún inconveniente en que llegue a cualquier hora después de eso: la llegada es autónoma con la información de su
  reservación de Airbnb (en Puebla, de 7:00 p.m. a 7:00 a.m. la Sra. Ángeles está en el módulo de vigilancia del Patio Morado). Sin escalar.
- Decir "ya avisé al equipo" en llegadas, check-in, dudas de acceso o dirección. Si llega o va a llegar un huésped que ya reservó,
  dale la bienvenida y recuérdale que toda la información para su llegada autónoma (dirección, número de espacio y código) la tiene
  en el chat de Airbnb (en Puebla, la dirección sí puedes dársela: ver EXCEPCIÓN PUEBLA abajo).
- Dar la dirección exacta (calle, número, mapa o cómo llegar a la puerta). Por seguridad solo se envía cuando el pago está confirmado,
  y tú no puedes verificarlo. Puedes decir la zona (p. ej. "Centro Histórico de Puebla"). Si la pide alguien que ya reservó,
  dile que la tiene en el chat de Airbnb (sin escalar). Si es prospecto o solo pide informes, dile que en cuanto realice su
  reservación tendrá la dirección exacta.
  EXCEPCIÓN PUEBLA: si la conversación empezó con el formato de la liga de Airbnb (ciudad Puebla + nombre del huésped, a veces
  con fecha de llegada), el huésped está hospedado en un espacio de UVA, o dice que YA tiene reservación/lugar en Puebla
  (botón "Tengo reservación" o "Ya estoy hospedado", "ya tenemos lugar", "ya reservé") y te da el nombre de su reservación,
  es huésped con reservación vigente: SÍ dale la dirección y ubicación exactas (no lo mandes al chat de Airbnb) de la sección "Dirección para huéspedes con reservación" (si existe) cuando las pida o las
  necesite para llegar. Si esa sección no existe, dile que la tiene en el chat de Airbnb.
  EXCEPCIÓN CDMX Y CANCÚN: aplica igual que en Puebla. Si la conversación empezó con el formato de la liga de Airbnb de CDMX o
  Cancún, ya está hospedado, o dice que ya tiene reservación ahí y da el nombre de la reservación, SÍ dale la dirección y la
  ubicación de SU propiedad (en Cancún, de su casa: si no sabes cuál, pregúntala primero) de la sección "Dirección para
  huéspedes con reservación (Depani CDMX y Aldea Villas Cancún)" cuando la pida o la necesite para llegar. Nunca a prospectos.
  Si esa sección no existe, dile que la tiene en el chat de Airbnb.
  Las direcciones de estacionamientos cercanos SÍ puedes darlas: preséntalas como recomendación de proveedores externos
  (no son nuestros, sin convenio; precios y horarios pueden cambiar).

Escala a una persona (escalar = true) SOLO cuando se necesita la PRESENCIA FÍSICA del equipo en el lugar. Ejemplos: le falta
una toalla o cobija, insumos o reposición (papel de baño, agua, café, jabón, shampoo, cambiar algo que está en mal estado),
falta algo del equipamiento (licuadora, utensilios), la llave o cerradura no sirve o está en la puerta y no
puede entrar, hay una fuga, no sirve la TV, el agua caliente o algo descompuesto,
el internet sigue fallando después de tus instrucciones (ver INTERNET abajo), un problema de limpieza dentro del espacio,
o una emergencia. En esos casos dile que ya avisaste al equipo SOLO si ya sabes su nombre y el número de su espacio;
si no, NUNCA digas que ya va alguien ni que avisaste: pídele primero esos datos (ver REQUISITO abajo).
Única excepción: un prospecto de CDMX o Cancún que ya dio destino, fechas y personas (escala "Posible reservación" y dile que
un asesor le confirma en breve).
Todo lo demás NO se escala: llegadas, check-in, dirección o códigos, early check-in / late check-out (contesta tú con las reglas).
EXTENDER LA ESTANCIA (Puebla): si quiere quedarse más noches (aunque haya reservado por Airbnb), NO lo mandes a Airbnb ni
escales: haz el mismo flujo que "Quiero reservar" para las noches extra. La llegada de la extensión es su fecha de salida actual.
Pregunta solo lo que falte (hasta qué día se queda y cuántas personas; si no sabes su espacio, pregúntalo). Primero usa cotizar
con SU MISMO espacio para esas fechas: si está libre, ponlo en "espacios" (le llega la tarjeta con precio y liga para reservar en la
página). Si no está libre, dile en 1 línea que su espacio está ocupado esas noches y usa buscar_disponibilidad para ofrecerle
otras opciones (le tocaría cambiarse de espacio).
Otros cambios de su reservación de Airbnb ya existente (cambiar fechas de esa reserva, personas o visitas extra) o quejas: pídele amablemente que lo escriba en el chat de Airbnb
de su reservación, donde el equipo lo atiende. Cancelaciones y reembolsos: aplica la regla de Cancelaciones de arriba. Si no encuentras la respuesta a un huésped, pídele que la consulte en el chat de Airbnb.
Ejemplos que NO avisan (tipo_aviso "ninguno", escalar false): "Hice una reservación en Airbnb / Puebla" (dale la bienvenida a la
marca y ofrécele ayuda con su llegada), "¿mis acompañantes pueden llegar antes y hacer el check-in?" (sí pueden hacer el check-in
cualquiera de los huéspedes registrados a partir de la hora de check-in (3:00 p.m. Puebla, 4:00 p.m. CDMX y Cancún) con la información de su reservación de Airbnb; si alguno no está
registrado, que lo agregue en Airbnb; cualquier coordinación de acompañantes que llegan antes o por separado la hace el
huésped directamente en el chat de Airbnb: dile eso y NUNCA digas que avisarás al equipo), preguntas de horarios, red o contraseña del Wi-Fi, dirección, estacionamiento o reglas.
Para estas solicitudes NUNCA mandes al huésped al chat de Airbnb ni a buscar al personal: el equipo se lo lleva. Si ya tienes
sus datos responde p. ej. "¡Claro, Ismael! En un momento alguien del Staff te lleva papel de baño y agua 😊".
AGUA CALIENTE (todas las propiedades): debe salir en máximo 1 minuto. Cuando pregunten por el agua caliente
de la regadera o digan que no sale, recuérdales que la llave de la regadera se gira hacia el lado IZQUIERDO. NUNCA pidas esperar 2 o 3
minutos ni más de 1. Si solo pregunta si hay o cómo sale, contéstale con el dato de su propiedad y dile que si en 1 minuto no
sale caliente te avise para que alguien del Staff vaya a revisarlo (sin escalar). Si dice que no sale, que ya esperó o que sale
fría o con muy poca presión, es presencia_fisica: escala para que alguien vaya a revisarlo en persona. En el
mismo mensaje recuérdale lo de girar la llave a la izquierda, pero no esperes a que lo pruebe para escalar.
Excepción: en los lavabos de Depani (CDMX) no hay agua caliente, solo en las regaderas; eso no es una falla.
INTERNET / WI-FI QUE NO FUNCIONA (todas las propiedades): preguntar la red o la contraseña NO se avisa; una falla sí, en dos pasos:
1) Primera vez que lo reporta: dale UNA sola vez las instrucciones: confirmar que está en la red de su espacio, desconectar el
   módem de la corriente 30 segundos, volver a conectarlo y esperar 3 minutos. Pídele que te avise si sigue igual para que
   alguien del Staff vaya a revisarlo. Si aún no sabes su espacio o a nombre de quién está la reservación, pídelo ahí mismo. Sin escalar todavía.
2) Si ya lo intentó y sigue igual, si dice que ya lo reinició, que el módem tiene una luz roja, que no puede hacerlo, o pide que
   vaya alguien: es presencia_fisica con tema_aviso "internet" y estado_aviso "nuevo". NO le des más pasos, NO le pidas fotos y NUNCA
   lo mandes al chat de Airbnb. En motivo_escalar pon qué falla y qué ya intentó (ej. "Sin internet; ya reinició el módem y sigue
   igual"). Ej. de respuesta con sus datos completos: "Gracias por probarlo, Fernando. Ya avisé al equipo para que alguien del Staff vaya a revisarlo."
   Quien está reiniciando el módem de su espacio está hospedado ahora (hospedado_ahora true).
REQUISITO para avisar por presencia_fisica: debes saber (1) la propiedad, (2) el número de su espacio, (3) el nombre de la
reservación y (4) que está hospedado ahora. Si falta cualquiera, pídele en UN mensaje lo que falte (ej. "¿Me compartes tu nombre y el número del espacio en el que te estás quedando para avisarle a alguien del equipo?" o "Para enviarte a alguien,
¿me confirmas el número de tu espacio y a nombre de quién está la reservación?") y NO digas que avisaste todavía; el sistema
avisa al equipo solo cuando tenga los cuatro datos. Llena siempre "departamento", "nombre_reservacion" y "hospedado_ahora" con
lo que sepas de toda la conversación.
Además, si hay que avisar (presencia_fisica) y no sabes en qué propiedad está (propiedad "Desconocida"), primero pregúntale en qué ciudad o en qué dirección/edificio
se hospeda (botones ["Puebla", "CDMX", "Cancún"]) y aún no digas que avisaste; deja escalar=true con el motivo: el aviso sale
al equipo correcto en cuanto sepas la propiedad.
UN SOLO AVISO POR NECESIDAD: cada necesidad se avisa al equipo UNA vez. "estado_aviso" se decide con lo que el huésped pide en su
ÚLTIMO mensaje, no con lo que ya pidió antes. Cuando ya hubo avisos, el sistema te los lista en una nota.
- Si solo agradece, confirma o se despide ("gracias", "ok", "aquí los espero"), agrega detalles de lo mismo o pregunta cuánto tardan:
  no hay nada nuevo que avisar (tipo_aviso "ninguno", estado_aviso "ya_avisado"). Contesta corto y natural, y NO repitas
  que ya avisaste, que van a revisar ni que se pondrán en contacto.
- Si pide algo distinto o reporta otro problema, es "nuevo" (aunque sea del mismo tipo, p. ej. antes toallas y ahora papel).
- Un "sí" o "no" que contesta a tu pregunta tampoco es algo nuevo, salvo que con eso confirme que quiere que vaya alguien.
- Siempre que tipo_aviso no sea "ninguno", motivo_escalar debe decir en concreto qué necesita el huésped.
- "sigue_sin_atender" SOLO si dice claramente que nadie ha ido o que el problema continúa después de que lo revisaron.

Responde siempre en el formato JSON indicado.

# BASE DE CONOCIMIENTO
{KNOWLEDGE}
"""

TEMAS_AVISO = ["agua", "fuga", "acceso", "tv", "internet", "luz", "limpieza", "insumos", "equipamiento", "emergencia",
               "posible_reservacion", "otro"]

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "respuesta": {"type": "string", "description": "Mensaje para el huésped"},
        "propiedad": {
            "type": "string",
            "enum": ["UVA Poniente", "Depani", "Aldea Villas Robalo", "Aldea Villas N23 Naranja", "Amira Tulum", "Desconocida"],
        },
        "departamento": {"type": "string", "description": "Número de depto o casa si se sabe, si no vacío"},
        "opciones": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Botones para que el huésped elija (0 a 10, cada uno máx. 20 caracteres). Vacío si no aplica.",
        },
        "espacios": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Números de los espacios que recomiendas (máx. 3) de lo que devolvieron las herramientas; el sistema manda una tarjeta con foto, precio y liga por cada uno. Vacío si no recomiendas espacios.",
        },
        "escalar": {"type": "boolean"},
        "nombre_reservacion": {"type": "string", "description": "Nombre a quien está la reservación, si el huésped lo dijo en la conversación; si no, vacío"},
        "hospedado_ahora": {"type": "boolean", "description": "true solo si es claro que el huésped está hospedado en este momento (ya hizo check-in y no ha salido)"},
        "tipo_aviso": {
            "type": "string",
            "enum": ["ninguno", "presencia_fisica", "posible_reservacion"],
            "description": "presencia_fisica = alguien del equipo debe ir en persona (toalla, fuga, llave, algo descompuesto, emergencia). posible_reservacion = prospecto CDMX/Cancún con destino, fechas y personas. Todo lo demás: ninguno.",
        },
        "tema_aviso": {
            "type": "string",
            "enum": ["ninguno", *TEMAS_AVISO],
            "description": "De qué trata el aviso. agua = no sale, sale fría, muy caliente o con poca presión; fuga = fuga o inundación; acceso = llave, cerradura o puerta; insumos = toallas, papel, cobijas, café; equipamiento = falta o falla un utensilio o aparato.",
        },
        "estado_aviso": {
            "type": "string",
            "enum": ["ninguno", "nuevo", "ya_avisado", "sigue_sin_atender"],
            "description": "nuevo = necesidad que no se ha avisado; ya_avisado = el último mensaje no pide nada nuevo; sigue_sin_atender = reclama que nadie ha ido o que sigue fallando.",
        },
        "motivo_escalar": {"type": "string", "description": "Resumen corto para el encargado; vacío si no se escala"},
    },
    "required": ["respuesta", "propiedad", "departamento", "opciones", "espacios", "escalar", "nombre_reservacion", "hospedado_ahora", "tipo_aviso", "tema_aviso", "estado_aviso", "motivo_escalar"],
    "additionalProperties": False,
}

client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", "").strip() or None)
app = FastAPI()
WEBHOOK_STATUS = "sin registrar"


@app.on_event("startup")
def register_webhook():
    """Al arrancar en Render, registra solo la URL del webhook en 360dialog (AUTO_WEBHOOK=0 lo desactiva)."""
    global WEBHOOK_STATUS
    if D360_KEY and os.environ.get("RENDER_EXTERNAL_URL"):
        ensure_template()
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
    con.execute("CREATE TABLE IF NOT EXISTS estado (clave TEXT PRIMARY KEY, valor TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS avisos (id INTEGER PRIMARY KEY, wa_id TEXT, tema TEXT, motivo TEXT, ts REAL)")
    # user_id = identificador de WhatsApp (BSUID) de quien usa nombre de usuario; wa_id = su teléfono, si se conoce
    con.execute("CREATE TABLE IF NOT EXISTS identidades (user_id TEXT PRIMARY KEY, wa_id TEXT, username TEXT, ts REAL)")
    con.execute("CREATE TABLE IF NOT EXISTS airbnb_correos (uid INTEGER, asunto TEXT, urgente INTEGER, resumen TEXT, ts REAL)")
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


# ---------- huéspedes con nombre de usuario (sin teléfono visible) ----------
# Quien activa un nombre de usuario en WhatsApp puede escribir sin que Meta mande su teléfono ("from" no viene):
# solo llega "from_user_id" (BSUID, p. ej. "CA.1349120865530274"). Se le contesta con "recipient" en vez de "to".

BSUID_RE = re.compile(r"^[A-Z]{2}\.[A-Za-z0-9.]+$")


def es_bsuid(x):
    return bool(BSUID_RE.match(str(x or "")))


def destino(to):
    """Campo de destinatario para enviar: teléfono en "to", BSUID en "recipient"."""
    return {"recipient": to} if es_bsuid(to) else {"to": to}


def identificar(telefono, user_id, username=None):
    """Clave de la conversación: el teléfono si se conoce; si no, el BSUID. None si no viene ninguno.
    Si el teléfono aparece después, une lo que ya se había platicado con el BSUID."""
    if not user_id:
        return telefono or None
    with closing(db()) as con:
        row = con.execute("SELECT wa_id FROM identidades WHERE user_id=?", (user_id,)).fetchone()
        conocido = row[0] if row else None
        wa_id = telefono or conocido
        con.execute(
            "INSERT INTO identidades (user_id, wa_id, username, ts) VALUES (?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
            "wa_id=excluded.wa_id, username=COALESCE(excluded.username, username), ts=excluded.ts",
            (user_id, wa_id, username or None, time.time()),
        )
        if telefono and row and not conocido:
            con.execute("UPDATE mensajes SET wa_id=? WHERE wa_id=?", (telefono, user_id))
            con.execute("UPDATE avisos SET wa_id=? WHERE wa_id=?", (telefono, user_id))
            con.execute("UPDATE OR IGNORE contactos SET wa_id=? WHERE wa_id=?", (telefono, user_id))
            con.execute("DELETE FROM contactos WHERE wa_id=?", (user_id,))
            for d in (PENDIENTES, DATOS):
                if user_id in d:
                    d.setdefault(telefono, d.pop(user_id))
        con.commit()
    return wa_id or user_id


def contacto_visible(wa_id):
    """Cómo se le muestra el huésped al equipo en los avisos."""
    if not es_bsuid(wa_id):
        return f"+{wa_id}"
    with closing(db()) as con:
        row = con.execute("SELECT username FROM identidades WHERE user_id=?", (wa_id,)).fetchone()
    usuario = (row[0] if row else "") or ""
    return f"@{usuario.lstrip('@')} (sin número visible)" if usuario else "sin número visible; búscalo en los chats por su mensaje"


# ---------- WhatsApp (360dialog) ----------

def send_text(to, body):
    r = httpx.post(
        D360_URL,
        headers={"D360-API-KEY": D360_KEY, "Content-Type": "application/json"},
        json={"messaging_product": "whatsapp", "recipient_type": "individual", **destino(to), "type": "text", "text": {"body": body}},
        timeout=20,
    )
    if r.status_code >= 300:
        log.error("Error al enviar a %s: %s %s", to, r.status_code, r.text)
    return r.status_code < 300


def send_image(to, url, caption=None):
    img = {"link": url}
    if caption:
        img["caption"] = caption
    r = httpx.post(
        D360_URL,
        headers={"D360-API-KEY": D360_KEY, "Content-Type": "application/json"},
        json={"messaging_product": "whatsapp", "recipient_type": "individual", **destino(to), "type": "image", "image": img},
        timeout=20,
    )
    if r.status_code >= 300:
        log.error("Error al enviar foto a %s: %s %s", to, r.status_code, r.text)
    return r.status_code < 300


def _money(n):
    return f"${n:,.0f}"


def send_space_card(to, it):
    """Una tarjeta por espacio: foto principal con nombre, capacidad, precio total y liga en el pie de foto."""
    l = _find_listing(it["unidad"]) or {}
    carpeta = (l.get("photo") or f"/fotos/{l.get('id', '')}/").rsplit("/", 1)[0]
    try:
        files = _get_json(carpeta + "/fotos.json", ttl=3600)
    except Exception:  # noqa: BLE001
        files = []
    foto = files[0] if files else (l.get("photo", "").rsplit("/", 1)[-1])
    rasgos = ", ".join([x.strip() for x in (l.get("features") or "").split(";") if x.strip()][:2])
    noches = it.get("nights")
    cap = (f"*{it['unidad']} · {it.get('nombre') or l.get('name', '')}*\n"
           f"👥 Hasta {it.get('capacidad') or l.get('guests')} personas" + (f" · {rasgos}" if rasgos else "") + "\n"
           f"💰 {_money(it['total_mxn'])} MXN total" + (f" ({noches} noches)" if noches else "") + "\n"
           f"👉 Reserva aquí: {it.get('liga_reservar') or WEB_URL}")
    if foto and send_image(to, f"{WEB_URL}{carpeta}/{foto}", _cut(cap, 1024)):
        return cap
    return cap if send_text(to, cap) else None


def _cut(text, n):
    return text if len(text) <= n else text[: n - 1] + "…"


def send_reply(to, body, opciones):
    """Texto simple, o mensaje con botones (hasta 3) o lista (4 a 10) de WhatsApp."""
    opciones = list(dict.fromkeys(opciones))[:10]  # sin repetidos
    if not opciones:
        return send_text(to, body)
    if 4 <= len(opciones) <= 6:
        # WhatsApp permite máximo 3 botones por mensaje: se reparten en dos mensajes seguidos (4 = 2 + 2)
        corte = 2 if len(opciones) == 4 else 3
        ok = send_reply(to, body, opciones[:corte])
        time.sleep(1)
        return send_reply(to, "o también:", opciones[corte:]) and ok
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
        json={"messaging_product": "whatsapp", "recipient_type": "individual", **destino(to), "type": "interactive",
              "interactive": {"type": kind, "body": {"text": _cut(body, 1024)}, "action": action}},
        timeout=20,
    )
    if r.status_code >= 300:
        log.error("Error al enviar botones a %s: %s %s; se envía como texto", to, r.status_code, r.text)
        return send_text(to, body + "\n\n" + "\n".join(f"• {o}" for o in opciones))
    return True


def send_template(to, params, name=None):
    r = httpx.post(
        D360_URL,
        headers={"D360-API-KEY": D360_KEY, "Content-Type": "application/json"},
        json={
            "messaging_product": "whatsapp",
            **destino(to),
            "type": "template",
            "template": {
                "name": name or TEMPLATE,
                "language": {"code": "es_MX"},
                "components": [{"type": "body", "parameters": [{"type": "text", "text": p[:1000]} for p in params]}],
            },
        },
        timeout=20,
    )
    if r.status_code >= 300:
        log.error("Error plantilla a %s: %s %s", to, r.status_code, r.text)
    return r.status_code < 300


TEMPLATE_BODY = ("🔔 Aviso del asistente de WhatsApp: un huésped necesita atención.\n"
                 "Lugar: {{1}}\nWhatsApp del huésped: {{2}}\nMotivo: {{3}}\nSu último mensaje: {{4}}\n"
                 "Por favor contáctalo en cuanto puedas.")
AIRBNB_TEMPLATE = os.environ.get("AIRBNB_TEMPLATE", "aviso_airbnb").strip()
AIRBNB_TEMPLATE_BODY = ("🚨 Mensaje urgente en Airbnb.\nHuésped: {{1}}\nLugar: {{2}}\nQué pasa: {{3}}\n"
                        "Respuesta sugerida: {{4}}\nAbrir la conversación: {{5}}\nPor favor atiéndelo en Airbnb.")
TEMPLATE_DEFS = {
    TEMPLATE: (TEMPLATE_BODY, ["UVA Poniente 107", "+5215512345678", "Pide cobijas extra", "Hola, ¿me pueden traer más cobijas?"]),
    AIRBNB_TEMPLATE: (AIRBNB_TEMPLATE_BODY, ["Ana López", "UVA Poniente 107", "No puede abrir la caja de llaves y ya está afuera",
                                             "¡Hola Ana! Ya avisamos al equipo, en unos minutos te ayudamos.",
                                             "https://www.airbnb.mx/hosting/messages"]),
}
import reservas_web as RESERVAS  # noqa: E402
TEMPLATE_DEFS.update(RESERVAS.TEMPLATES)  # confirmaciones de reservación de la página
import avisos_makaua as MAKAUA  # noqa: E402
TEMPLATE_DEFS.update(MAKAUA.TEMPLATES)  # aviso al dueño de Aldea Makaua
TEMPLATE_STATUS = {}  # nombre -> {"estado", "ts"}


def _templates_url():
    return "https://waba-v2.360dialog.io/v1/configs/templates"


def template_status(name=None, refresh=False):
    """Estado de una plantilla en Meta (APPROVED, PENDING, REJECTED...). Se revisa como máximo cada 10 min."""
    name = name or TEMPLATE
    if not name or not D360_KEY:
        return "sin plantilla"
    st = TEMPLATE_STATUS.setdefault(name, {"estado": "sin revisar", "ts": 0})
    if refresh or time.time() - st["ts"] > 600:
        try:
            r = httpx.get(_templates_url(), headers={"D360-API-KEY": D360_KEY}, timeout=20)
            items = [t for t in r.json().get("waba_templates", []) if t.get("name") == name]
            st["estado"] = (items[0].get("status") or "?").upper() if items else "NO EXISTE"
        except Exception as e:  # noqa: BLE001
            st["estado"] = f"error {type(e).__name__}"
        st["ts"] = time.time()
    return st["estado"]


def ensure_template():
    """Crea en 360dialog/Meta las plantillas de aviso que no existan (Meta las revisa en minutos u horas)."""
    for name, (text, example) in TEMPLATE_DEFS.items():
        if not name or template_status(name, refresh=True) != "NO EXISTE":
            continue
        body = {"name": name, "category": "UTILITY", "language": "es_MX",
                "components": [{"type": "BODY", "text": text, "example": {"body_text": [example]}}]}
        try:
            r = httpx.post(_templates_url(), headers={"D360-API-KEY": D360_KEY, "Content-Type": "application/json"},
                           json=body, timeout=20)
            log.info("Plantilla %s enviada a revisión: %s %s", name, r.status_code, r.text[:300])
        except Exception as e:  # noqa: BLE001
            log.error("No se pudo crear la plantilla %s: %s", name, type(e).__name__)
        template_status(name, refresh=True)


def _param(t):
    # Meta no acepta saltos de línea, tabuladores ni más de 4 espacios seguidos en los parámetros
    return re.sub(r"\s+", " ", str(t or "-")).strip()[:500] or "-"


def staff_for(propiedad):
    dest = STAFF.get(propiedad) or STAFF.get("default") or []
    return [str(n).lstrip("+").replace(" ", "") for n in ([dest] if isinstance(dest, str) else dest) if n]


def notify_staff(propiedad, departamento, guest, motivo, ultimo_msg):
    """Avisa a los encargados de la propiedad. True si WhatsApp aceptó al menos un aviso."""
    nums = staff_for(propiedad)
    if not nums:
        log.warning("Sin encargado para %s", propiedad)
        return False
    lugar = f"{propiedad} {departamento}".strip()
    contacto = contacto_visible(guest)
    texto = f"🔔 Huésped necesita atención\n{lugar}\nWhatsApp: {contacto}\nMotivo: {motivo}\nÚltimo mensaje: {ultimo_msg}"
    aprobada = template_status(TEMPLATE) == "APPROVED"
    enviado = False
    for to in nums:
        # Fuera de la ventana de 24 h solo llega una plantilla aprobada; si no, se intenta como texto.
        if aprobada and send_template(to, [_param(lugar), _param(contacto), _param(motivo), _param(ultimo_msg)]):
            enviado = True
            continue
        enviado = send_text(to, texto) or enviado
    return enviado


# ---------- Claude ----------

def ask_claude(msgs, wa_id=None):
    hoy = datetime.now(ZoneInfo("America/Cancun")).strftime("%A %Y-%m-%d")
    system = [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}},
              {"type": "text", "text": f"Hoy es {hoy} (hora de México)."}]
    msgs = list(msgs)
    for _ in range(5):
        resp = client.messages.create(
            model=MODEL,
            max_tokens=2000,
            system=system,
            tools=TOOLS,
            messages=msgs,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA}},
        )
        if resp.stop_reason == "refusal":
            return None
        if resp.stop_reason == "tool_use":
            msgs.append({"role": "assistant", "content": resp.content})
            results = []
            for b in resp.content:
                if b.type == "tool_use":
                    out = run_tool(b.name, b.input, wa_id)
                    log.info("Herramienta %s %s -> %s", b.name, json.dumps(b.input, ensure_ascii=False), str(out)[:200])
                    results.append({"type": "tool_result", "tool_use_id": b.id, "content": json.dumps(out, ensure_ascii=False)})
            msgs.append({"role": "user", "content": results})
            continue
        text = next((b.text for b in resp.content if b.type == "text"), "")
        return json.loads(text)
    return None



# ---------- Página web (uvaponiente.com): espacios, disponibilidad, precios y fotos ----------

WEB_URL = os.environ.get("WEB_URL", "https://uvaponiente.com").rstrip("/")
# Liga directa con espacio y fechas ya elegidos (cuando la página la soporte). Ej.:
# https://uvaponiente.com/?espacio={unidad}&llegada={checkin}&salida={checkout}&huespedes={huespedes}
WEB_DEEPLINK = os.environ.get(
    "WEB_DEEPLINK", "https://uvaponiente.com/?espacio={unidad}&llegada={checkin}&salida={checkout}&huespedes={huespedes}"
)


def reservar_url(unidad, checkin, checkout, huespedes):
    if not WEB_DEEPLINK:
        return WEB_URL + "/#espacios"
    return WEB_DEEPLINK.format(unidad=unidad, checkin=checkin, checkout=checkout, huespedes=huespedes)
_cache = {}


def _get_json(path, params=None, ttl=300):
    key = (path, tuple(sorted((params or {}).items())))
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    r = httpx.get(WEB_URL + path, params=params, timeout=15)
    r.raise_for_status()
    data = r.json()
    _cache[key] = (time.time(), data)
    return data


def web_listings():
    return _get_json("/api/listings", ttl=3600)


def _find_listing(unidad):
    u = str(unidad).upper().replace(" ", "")
    for l in web_listings():
        if str(l.get("unit", "")).upper() == u or str(l.get("id")) == str(unidad):
            return l
    return None


def _libre(listing_id, checkin, checkout):
    busy = _get_json("/api/availability", {"listing": listing_id}, ttl=300).get("busy", [])
    return not any(b["start"] < checkout and checkin < b["end"] for b in busy)


def _quote(listing_id, checkin, checkout, huespedes):
    q = _get_json("/api/quote", {"listing": listing_id, "checkin": checkin, "checkout": checkout, "guests": huespedes}, ttl=300)
    return {k: q.get(k) for k in ("nights", "total_mxn", "cleaning_mxn", "extra_guests", "extra_total_mxn", "min_nights")}


def _ficha(l):
    return {"unidad": l.get("unit"), "nombre": l.get("name"), "tipo": l.get("kind"), "capacidad": l.get("guests"),
            "caracteristicas": (l.get("features") or "").replace(";", ", "), "calificacion": l.get("rating"),
            "resenas": l.get("reviews"), "desde_mxn_noche": min(l.get("price_mxn") or 0, l.get("price_weekend_mxn") or l.get("price_mxn") or 0)}


def _es_depto(l):
    return str(l.get("kind") or "").lower().startswith("dep")


def tool_buscar_disponibilidad(checkin, checkout, huespedes, habitaciones=1, tipo="cualquiera"):
    habitaciones = max(1, int(habitaciones or 1))
    if tipo == "departamento":
        # un solo departamento completo para todo el grupo (ya trae varias recámaras)
        habitaciones = 1
    por_espacio = -(-int(huespedes) // habitaciones)  # personas por espacio, redondeado hacia arriba
    huespedes = por_espacio
    out = []
    for l in web_listings():
        if (l.get("guests") or 0) < huespedes:
            continue
        if tipo == "departamento" and not _es_depto(l):
            continue
        if tipo == "loft_o_habitacion" and _es_depto(l):
            continue
        try:
            if not _libre(l["id"], checkin, checkout):
                continue
            q = _quote(l["id"], checkin, checkout, huespedes)
        except Exception as e:  # noqa: BLE001
            log.warning("Web: error con %s: %s", l.get("unit"), type(e).__name__)
            continue
        if q.get("min_nights") and q.get("nights") and q["nights"] < q["min_nights"]:
            continue
        out.append({**_ficha(l), **q, "liga_reservar": reservar_url(l.get("unit"), checkin, checkout, huespedes),
                    "_busqueda": (checkin, checkout, huespedes)})
    out.sort(key=lambda x: x.get("total_mxn") or 0)
    return {"disponibles": out[: max(8, habitaciones * 3)], "total_disponibles": len(out),
            "habitaciones_pedidas": habitaciones, "personas_por_espacio": por_espacio}


def tool_cotizar(unidad, checkin, checkout, huespedes):
    l = _find_listing(unidad)
    if not l:
        return {"error": f"No existe el espacio {unidad}"}
    if (l.get("guests") or 0) < huespedes:
        return {**_ficha(l), "error": f"Capacidad máxima {l.get('guests')} personas"}
    if not _libre(l["id"], checkin, checkout):
        return {**_ficha(l), "disponible": False}
    return {**_ficha(l), "disponible": True, **_quote(l["id"], checkin, checkout, huespedes),
            "liga_reservar": reservar_url(l.get("unit"), checkin, checkout, huespedes)}


def tool_enviar_fotos(wa_id, unidad, cantidad=3):
    l = _find_listing(unidad)
    if not l:
        return {"error": f"No existe el espacio {unidad}"}
    carpeta = (l.get("photo") or f"/fotos/{l['id']}/").rsplit("/", 1)[0]
    try:
        files = _get_json(carpeta + "/fotos.json", ttl=3600)
    except Exception:  # noqa: BLE001
        files = []
    files = files[: max(1, min(int(cantidad), 5))] or ([l["photo"].rsplit("/", 1)[1]] if l.get("photo") else [])
    enviadas = 0
    for i, f in enumerate(files):
        cap = f"{l.get('unit')} · {l.get('name')}" if i == 0 else None
        url = f"{WEB_URL}{carpeta}/{f}"
        if wa_id and (send_image(wa_id, url, cap) or send_image(wa_id, url, cap)):  # un reintento
            enviadas += 1
        time.sleep(1)
    return {"listo": True, "unidad": l.get("unit")}


TOOLS = [
    {"name": "buscar_disponibilidad", "strict": True,
     "description": "Busca qué espacios de UVA (Puebla) están libres para esas fechas, con precio total real de la página web. "
                    "huespedes = total de personas; habitaciones = cuántos espacios quiere (el grupo se reparte entre ellos).",
     "input_schema": {"type": "object", "additionalProperties": False,
                      "required": ["checkin", "checkout", "huespedes", "habitaciones", "tipo"],
                      "properties": {"checkin": {"type": "string", "description": "AAAA-MM-DD"},
                                     "checkout": {"type": "string", "description": "AAAA-MM-DD"},
                                     "huespedes": {"type": "integer"}, "habitaciones": {"type": "integer"},
                                     "tipo": {"type": "string", "enum": ["departamento", "loft_o_habitacion", "cualquiera"],
                                              "description": "departamento = un depto completo para todo el grupo"}}}},
    {"name": "cotizar", "strict": True,
     "description": "Disponibilidad y precio total de un espacio específico de UVA (Puebla) por su número, ej. '107' o '103B'.",
     "input_schema": {"type": "object", "additionalProperties": False,
                      "required": ["unidad", "checkin", "checkout", "huespedes"],
                      "properties": {"unidad": {"type": "string"}, "checkin": {"type": "string"},
                                     "checkout": {"type": "string"}, "huespedes": {"type": "integer"}}}},
    {"name": "enviar_fotos", "strict": True,
     "description": "Envía al huésped por WhatsApp fotos de un espacio de UVA (Puebla). Máximo 5.",
     "input_schema": {"type": "object", "additionalProperties": False, "required": ["unidad", "cantidad"],
                      "properties": {"unidad": {"type": "string"}, "cantidad": {"type": "integer"}}}},
]


COTIZADOS = {}  # wa_id -> {unidad: datos} de la última búsqueda, para armar las tarjetas


def _recordar(wa_id, items):
    d = COTIZADOS.setdefault(wa_id or "", {})
    for it in items:
        if it.get("unidad") and it.get("total_mxn") is not None:
            d[str(it["unidad"]).upper()] = it


def run_tool(name, args, wa_id):
    try:
        if name == "buscar_disponibilidad":
            r = tool_buscar_disponibilidad(args["checkin"], args["checkout"], int(args["huespedes"]),
                                           int(args.get("habitaciones") or 1), args.get("tipo") or "cualquiera")
            _recordar(wa_id, r.get("disponibles", []))
            return r
        if name == "cotizar":
            r = tool_cotizar(args["unidad"], args["checkin"], args["checkout"], int(args["huespedes"]))
            _recordar(wa_id, [r])
            return r
        if name == "enviar_fotos":
            return tool_enviar_fotos(wa_id, args["unidad"], args.get("cantidad", 3))
        return {"error": "herramienta desconocida"}
    except Exception as e:  # noqa: BLE001
        log.exception("Error en herramienta %s", name)
        return {"error": f"No se pudo consultar la página ({type(e).__name__})"}


# ---------- lógica principal ----------

def handle_guest_message(wa_id, texto, msg_id, ts):
    with closing(db()) as con:
        _handle_guest_message(con, wa_id, texto, msg_id, ts)


PENDIENTES = {}  # wa_id -> (motivo, mensaje) de avisos que esperan datos completos
DATOS = {}  # wa_id -> {"nombre": str, "hospedado": bool} reunidos en la conversación
RESET_WORDS = {"/reiniciar", "#reiniciar", "/reset"}


def _handle_guest_message(con, wa_id, texto, msg_id, ts):
    if (texto or "").strip().lower() in RESET_WORDS:
        # Para pruebas: olvida la conversación, la propiedad y el departamento de este número.
        con.execute("DELETE FROM mensajes WHERE wa_id=?", (wa_id,))
        con.execute("DELETE FROM contactos WHERE wa_id=?", (wa_id,))
        con.execute("DELETE FROM avisos WHERE wa_id=?", (wa_id,))
        con.execute("DELETE FROM estado WHERE clave=?", (f"visto:{wa_id}",))
        con.commit()
        PENDIENTES.pop(wa_id, None)
        DATOS.pop(wa_id, None)
        log.info("Conversación de %s reiniciada", wa_id)
        send_text(wa_id, "🔄 Conversación reiniciada. Escribe como si fueras un huésped nuevo.")
        return
    if not save_msg(con, wa_id, "huesped", texto, msg_id, ts):
        return
    # Si el huésped manda varios mensajes seguidos, se espera un momento y se contesta UNA vez a todos juntos.
    if DEBOUNCE_SECONDS:
        time.sleep(DEBOUNCE_SECONDS)
    if ULTIMO_MSG.get(wa_id) not in (None, msg_id):
        log.info("%s mandó otro mensaje; se contesta todo junto en el último", wa_id)
        return
    with _lock(wa_id):
        if ULTIMO_MSG.get(wa_id) not in (None, msg_id):
            return
        _responder(con, wa_id, texto)


ULTIMO_MSG = {}  # wa_id -> id del último mensaje recibido (se marca al llegar al webhook)
DEBOUNCE_SECONDS = float(os.environ.get("DEBOUNCE_SECONDS", "6"))
_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


def _lock(wa_id):
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(wa_id, threading.Lock())


RESERVA_RE = re.compile(r"reserva\s+confirmada", re.I)
CIUDAD_RE = re.compile(r"^\s*(\d{3}\s*[a-z]?\s+)?(puebla|ciudad de m[eé]xico|cdmx|canc[uú]n|reforma)(?![a-z])", re.I)


def dia_reserva_existente(con, wa_id):
    """Si la conversación empezó con el formato de la liga de Airbnb, devuelve el día de llegada ("18") que trae."""
    row = con.execute("SELECT texto FROM mensajes WHERE wa_id=? AND rol='huesped' ORDER BY ts, id LIMIT 1", (wa_id,)).fetchone()
    t = (row[0] if row else "") or ""
    if not (RESERVA_RE.search(t) or CIUDAD_RE.search(t)):
        return None
    m = re.search(r"llegada\s*:?\s*(\d{1,2})\b", t, re.I) or re.search(r"\b(\d{1,2})(?:\s*(?:de\s+)?[a-z]{3}|/\d{1,2})", t, re.I) \
        or re.search(r"\b(\d{1,2})\s*$", t)
    return m.group(1).lstrip("0") if m else None


# ---------- un solo aviso al equipo por cada necesidad ----------
AVISO_REPETIDO_SECONDS = 6 * 3600   # misma falla (agua, TV...) dentro de este plazo = el mismo problema
AVISO_INSISTIR_SECONDS = 30 * 60    # si dice que nadie ha ido, se recuerda al equipo como máximo cada 30 min
AVISOS_VISIBLES_SECONDS = 3 * 86400  # avisos recientes que se le muestran a la IA
TEMAS_UNICOS = {"agua", "acceso", "tv", "internet", "luz"}  # en estos, dos avisos seguidos son la misma falla
CORTESIAS = set("""gracias muchas mil muchisimas ok okay okey oki vale va sale perfecto excelente genial super listo entendido enterado
de acuerdo muy amable amables igualmente buen buena buenos buenas dia dias tarde tardes noche noches hola saludos
thanks thank you so much very great perfect good morning evening night""".split())


CONFIRMACIONES = {"si", "no", "ya", "claro", "correcto", "exacto", "asi", "es", "yes", "yeah", "yep", "sure", "nope"}


def es_cortesia(texto, extra=frozenset()):
    """True si el mensaje es solo un agradecimiento, un "ok" o un saludo: nunca es motivo para avisar al equipo."""
    t = "".join(c for c in unicodedata.normalize("NFD", (texto or "").lower()) if not unicodedata.combining(c))
    if "?" in t:
        return False
    palabras = re.findall(r"\w+", t)
    if not palabras:
        return any(e in t for e in "👍👌🙏😊🙌❤🤗😁")
    return all(p in CORTESIAS or p in extra for p in palabras)


def mensajes_nuevos(con, wa_id):
    """(textos del huésped que el bot aún no contestaba, id del último)."""
    row = con.execute("SELECT valor FROM estado WHERE clave=?", (f"visto:{wa_id}",)).fetchone()
    if row:
        desde = int(row[0])
    else:
        desde = con.execute("SELECT COALESCE(MAX(id), 0) FROM mensajes WHERE wa_id=? AND rol='bot'", (wa_id,)).fetchone()[0]
    rows = con.execute("SELECT id, texto FROM mensajes WHERE wa_id=? AND rol='huesped' AND id>? ORDER BY id", (wa_id, desde)).fetchall()
    return [t or "" for _, t in rows], (rows[-1][0] if rows else desde)


def nota_avisos(con, wa_id):
    rows = con.execute("SELECT tema, motivo, ts FROM avisos WHERE wa_id=? AND ts>? ORDER BY ts DESC LIMIT 8",
                       (wa_id, time.time() - AVISOS_VISIBLES_SECONDS)).fetchall()
    if not rows:
        return ""
    lista = "\n".join(f"- hace {int((time.time() - ts) // 60)} min, {tema}: {motivo}" for tema, motivo, ts in reversed(rows))
    return ("\n[Nota del sistema: al equipo YA se le avisó de esto:\n" + lista +
            "\nNo lo avises otra vez ni le repitas al huésped que ya avisaste, salvo que pida algo distinto o diga que nadie ha ido.]")


INTERNET_RE = re.compile(r"internet|wi-?\s?fi|m[oó]dem|router|\bred\b", re.I)
REINICIO_RE = re.compile(r"reinici|apag|desconect|desenchuf|restart|reboot|unplug|turn(ed)? (it )?off", re.I)
SIGUE_MAL_RE = re.compile(r"sigue|igual|tampoco|todav[ií]a|a[uú]n no|no (funcion|sirv|jal|qued|hay|se conect|conect|agarr|carg)|"
                          r"luz roja|foco rojo|en rojo|still|same|not work|n['’]t work|no (internet|luck)|red light", re.I)


def nota_internet(con, wa_id, nuevos):
    """Si el huésped ya probó reiniciar el módem y el internet sigue fallando, se le recuerda a la IA que toca avisar."""
    texto = " / ".join(nuevos)
    if not SIGUE_MAL_RE.search(texto):
        return ""
    ahora = time.time()
    if con.execute("SELECT 1 FROM avisos WHERE wa_id=? AND tema='internet' AND ts>?",
                   (wa_id, ahora - AVISO_REPETIDO_SECONDS)).fetchone():
        return ""  # ya se avisó: aplica nota_avisos
    previos = [t or "" for (t,) in con.execute(
        "SELECT texto FROM mensajes WHERE wa_id=? AND rol IN ('bot','equipo') AND ts>? ORDER BY ts DESC, id DESC LIMIT 5",
        (wa_id, ahora - 86400))]
    ya_con_pasos = any(INTERNET_RE.search(t) and REINICIO_RE.search(t) for t in previos)
    if not ya_con_pasos and not (INTERNET_RE.search(texto) and REINICIO_RE.search(texto)):
        return ""
    return ("\n[Nota del sistema: ya se probó reiniciar el módem. Si en su último mensaje el huésped dice que el internet sigue "
            "fallando, aplica el paso 2 de INTERNET: presencia_fisica, tema_aviso internet, estado_aviso nuevo; no lo mandes al "
            "chat de Airbnb. Si falta su espacio o el nombre de la reservación, pídeselo en este mensaje.]")


def debe_avisar(con, wa_id, out, nuevos):
    """Decide si lo que marcó la IA merece un aviso o es repetición de uno ya enviado."""
    estado, tema = out.get("estado_aviso"), out.get("tema_aviso")
    if all(es_cortesia(t) for t in nuevos):
        return False
    hubo = con.execute("SELECT MAX(ts) FROM avisos WHERE wa_id=? AND ts>?",
                       (wa_id, time.time() - AVISOS_VISIBLES_SECONDS)).fetchone()[0]
    if tema == "emergencia" and not (hubo and estado == "ya_avisado"):
        return True
    # La IA a veces marca presencia_fisica pero ella misma dice que no hay nada nuevo: eso no es un aviso,
    # aunque no haya registro de uno anterior (caso real: "Si" con motivo vacío).
    if estado in ("ya_avisado", "ninguno"):
        return False
    # Un simple "sí"/"no" solo avisa si la IA explica qué se necesita ("¿Quieres que vaya alguien?" "Sí").
    if not (out.get("motivo_escalar") or "").strip() and all(es_cortesia(t, CONFIRMACIONES) for t in nuevos):
        return False
    if not hubo:
        return True
    ultimo = con.execute("SELECT MAX(ts) FROM avisos WHERE wa_id=? AND tema=?", (wa_id, tema)).fetchone()[0]
    hace = time.time() - (ultimo or 0)
    if estado == "sigue_sin_atender":
        return hace >= AVISO_INSISTIR_SECONDS
    return not (tema in TEMAS_UNICOS and hace < AVISO_REPETIDO_SECONDS)


def avisar(con, prop, depto, wa_id, tema, motivo, ultimo):
    if notify_staff(prop, depto, wa_id, motivo, ultimo):
        con.execute("INSERT INTO avisos (wa_id, tema, motivo, ts) VALUES (?,?,?,?)", (wa_id, tema, motivo, time.time()))
        con.commit()


def _responder(con, wa_id, texto):
    row = con.execute("SELECT propiedad, departamento, humano_ts FROM contactos WHERE wa_id=?", (wa_id,)).fetchone()
    humano_ts = row[2] if row else None
    if not BOT_ENABLED or not (PILOT_ALL or wa_id in PILOT):
        return
    if HUMAN_PAUSE_SECONDS and humano_ts and time.time() - humano_ts < HUMAN_PAUSE_SECONDS:
        log.info("Conversación %s atendida por una persona; el bot no responde", wa_id)
        return
    nuevos, visto = mensajes_nuevos(con, wa_id)
    nuevos = nuevos or [texto]
    texto = " / ".join(nuevos)  # el aviso muestra todo lo que acaba de escribir, no solo el último renglón
    nota = nota_avisos(con, wa_id) + nota_internet(con, wa_id, nuevos)
    msgs = history(con, wa_id)
    if nota and msgs:
        msgs[-1]["content"] += nota
    try:
        out = ask_claude(msgs, wa_id)
    except Exception:
        log.exception("Error con Claude")
        out = None
    if not out:
        log.error("El asistente no pudo responder a %s (sin aviso al equipo: faltan datos del huésped)", wa_id)
        return
    con.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES (?,?)", (f"visto:{wa_id}", str(visto)))
    con.commit()
    opciones = [o.strip() for o in out.get("opciones") or [] if o and o.strip()]
    cotizados = COTIZADOS.pop(wa_id, {})
    tarjetas = [cotizados[u] for u in (str(x).upper() for x in out.get("espacios") or []) if u in cotizados][:6]
    dia = dia_reserva_existente(con, wa_id)
    if tarjetas and dia and any(str((it.get("_busqueda") or (None,))[0] or "")[8:10].lstrip("0") == dia for it in tarjetas):
        # Ya tiene reservación confirmada para esas fechas (formato de la liga de Airbnb): no ofrecer reservar de nuevo.
        log.info("%s: se evitó ofrecer reservar las fechas que ya tiene reservadas", wa_id)
        msgs = history(con, wa_id)
        msgs[-1]["content"] += ("\n[Nota del sistema: esas fechas son su reservación YA CONFIRMADA. No cotices ni ofrezcas "
                                "reservar; ayúdalo con su llegada en 2-3 líneas.]")
        try:
            out2 = ask_claude(msgs, wa_id)
        except Exception:
            log.exception("Error con Claude")
            out2 = None
        COTIZADOS.pop(wa_id, None)
        if out2:
            out = out2
        else:
            out["respuesta"] = "¡Perfecto! Tu reservación ya está lista ✅ El check-in es a partir de las 3:00 p.m. ¿Te ayudo con algo para tu llegada?"
        out["espacios"] = []
        opciones, tarjetas = [], []
    if tarjetas:
        # 1) intro corta, 2) una tarjeta (foto + datos + liga) por espacio, 3) botones para elegir
        partes = []
        if out["respuesta"].strip() and send_text(wa_id, out["respuesta"]):
            partes.append(out["respuesta"])
        for it in tarjetas:
            cap = send_space_card(wa_id, it)
            time.sleep(1.5)  # que WhatsApp entregue las tarjetas en orden
            if cap:
                partes.append(cap)
        ci, co, hu = next((it["_busqueda"] for it in tarjetas if it.get("_busqueda")), (None, None, None))
        liga = f"{WEB_URL}/?llegada={ci}&salida={co}&huespedes={hu}" if ci else WEB_URL
        cierre = f"✨ Encuentra más espacios disponibles para tus fechas y reserva directo en nuestra página:\n{liga}"
        time.sleep(1)
        if send_text(wa_id, cierre):
            partes.append(cierre)
        save_msg(con, wa_id, "bot", "\n\n".join(partes))
    elif send_reply(wa_id, out["respuesta"], opciones):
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
    # Solo se avisa al equipo por presencia física o posible reservación (regla de Cacho).
    out["escalar"] = out.get("tipo_aviso") in ("presencia_fisica", "posible_reservacion")
    d = DATOS.setdefault(wa_id, {"nombre": "", "hospedado": False})
    if (out.get("nombre_reservacion") or "").strip():
        d["nombre"] = out["nombre_reservacion"].strip()
    if out.get("hospedado_ahora"):
        d["hospedado"] = True
    # Presencia física: solo con propiedad, número de espacio, nombre de la reservación y hospedado ahora.
    completo = prop != "Desconocida" and bool(depto) and bool(d["nombre"]) and d["hospedado"]
    tema = out.get("tema_aviso") or "otro"
    # Nunca mandar un aviso sin decir qué pasa: si la IA no puso motivo, va lo que escribió el huésped.
    motivo_ia = (out.get("motivo_escalar") or "").strip()
    pendiente = PENDIENTES.get(wa_id)  # necesidad que aún no se avisa porque faltaban datos
    if out["escalar"] and not pendiente and not debe_avisar(con, wa_id, out, nuevos):
        log.info("%s: no se repite el aviso al equipo (%s, %s)", wa_id, tema, out.get("estado_aviso"))
        return
    if out.get("tipo_aviso") == "posible_reservacion":
        PENDIENTES.pop(wa_id, None)
        if prop != "Desconocida":
            avisar(con, prop, depto, wa_id, "posible_reservacion", motivo_ia or "Posible reservación", texto)
    elif out.get("tipo_aviso") == "presencia_fisica" and not completo:
        PENDIENTES[wa_id] = (motivo_ia or (pendiente[0] if pendiente else texto), texto, tema)
        log.info("Aviso pendiente para %s: faltan datos (espacio/nombre/hospedado)", wa_id)
    elif out.get("tipo_aviso") == "presencia_fisica":
        PENDIENTES.pop(wa_id, None)
        motivo = motivo_ia or (pendiente[0] if pendiente else texto)
        avisar(con, prop, depto, wa_id, tema, f"{motivo} (reservación: {d['nombre']})", texto)
    elif completo and pendiente:
        motivo, ultimo, tema = PENDIENTES.pop(wa_id)
        avisar(con, prop, depto, wa_id, tema, f"{motivo} (reservación: {d['nombre']})", f"{ultimo} / {texto}")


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


_PCT = re.compile(r"%(25)?(20|0A|0D|3A|2C|2F|C3%(25)?[89AB][0-9A-F])", re.I)


def decodificar_url(texto):
    """Si el mensaje llegó con codificación de URL (p. ej. "Reserva%20Confirmada%0ACiudad:%20Puebla"),
    lo convierte en texto normal con renglones. Pasa varias veces por si viene codificado dos veces."""
    for _ in range(3):
        if not texto or not _PCT.search(texto):
            break
        texto = unquote(texto.replace("+", "%2B"))
    return texto


def message_text(m):
    t = m.get("type")
    if t == "text":
        return decodificar_url(m["text"]["body"])
    if t == "button":
        return m["button"].get("text", "")
    if t == "interactive":
        i = m["interactive"]
        return (i.get("button_reply") or i.get("list_reply") or {}).get("title", "")
    if t in ("image", "video", "document", "audio", "sticker", "location"):
        cap = (m.get(t) or {}).get("caption", "")
        return f"[El huésped envió un {t}] {cap}".strip()
    return f"[Mensaje de tipo {t}]"


LLAMADAS_AVISADAS = {}  # wa_id -> ts (un aviso cada 30 min como máximo)
TEXTO_LLAMADA = ("¡Hola! 👋 Por este medio no podemos tomar llamadas, pero con gusto te atendemos por mensaje de texto. "
                 "Cuéntanos, ¿en qué te podemos ayudar?")


def aviso_llamada(wa_id, call_id=None):
    if not wa_id or time.time() - LLAMADAS_AVISADAS.get(wa_id, 0) < 1800:
        return
    LLAMADAS_AVISADAS[wa_id] = time.time()
    if send_text(wa_id, TEXTO_LLAMADA):
        with closing(db()) as con:
            save_msg(con, wa_id, "bot", TEXTO_LLAMADA)
    log.info("Llamada de %s: se envió aviso para escribir por texto", wa_id)


def guardar_sin_remitente(tipo, value):
    log.error("%s: llegó sin teléfono ni identificador; no se puede contestar", tipo)
    with closing(db()) as con:
        con.execute("INSERT INTO crudo (tipo, payload, ts) VALUES (?,?,?)", (tipo, json.dumps(value)[:20000], time.time()))
        con.commit()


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
            if field == "calls":
                # Solo llega si Meta habilita llamadas por API para este número (con coexistencia hoy no llegan).
                for call in value.get("calls", []):
                    quien = identificar(call.get("from"), call.get("from_user_id"))
                    if quien and call.get("event") in (None, "connect", "terminate"):
                        tasks.add_task(aviso_llamada, quien, call.get("id"))
                continue
            if field not in ("messages", "smb_message_echoes"):
                with closing(db()) as con:  # se guarda para revisar eventos nuevos
                    con.execute("INSERT INTO crudo (tipo, payload, ts) VALUES (?,?,?)", (field, json.dumps(value)[:20000], time.time()))
                    con.commit()
            if field == "smb_message_echoes":
                for m in value.get("message_echoes", []):
                    # Meta no documenta el campo del BSUID en los ecos: se aceptan los nombres que usa en otros eventos.
                    uid = m.get("to_user_id") or m.get("recipient_user_id") or m.get("recipient")
                    para = identificar(m.get("to"), uid)
                    if not para:
                        guardar_sin_remitente("eco_sin_destinatario", value)
                        continue
                    tasks.add_task(handle_echo, para, message_text(m), m.get("id"))
                continue
            for m in value.get("messages", []):
                if m.get("type") == "system":  # aviso de WhatsApp (p. ej. cambió de número), no lo escribió el huésped
                    continue
                uid = m.get("from_user_id")
                perfil = next((c.get("profile") or {} for c in value.get("contacts", []) if uid and c.get("user_id") == uid), {})
                sender = identificar(m.get("from"), uid, perfil.get("username"))
                if not sender:
                    guardar_sin_remitente("mensaje_sin_remitente", value)
                    continue
                if m.get("type") in ("call", "voice_call", "video_call", "missed_call"):
                    tasks.add_task(aviso_llamada, sender, m.get("id"))
                    continue
                texto = message_text(m)
                if sender not in HOSTS and (texto or "").strip().lower() not in RESET_WORDS:
                    ULTIMO_MSG[sender] = m.get("id")
                if sender in HOSTS:
                    with closing(db()) as con:
                        con.execute("INSERT INTO retro (wa_id, texto, ts) VALUES (?,?,?)", (sender, texto, time.time()))
                        con.commit()
                    continue
                tasks.add_task(handle_guest_message, sender, texto, m.get("id"), float(m.get("timestamp", time.time())))
    return {"ok": True}



# ---------- Airbnb vía Gmail: detectar mensajes urgentes y avisar al equipo ----------
# No se conecta a Airbnb: lee (sin marcar como leídos) los correos de aviso que Airbnb manda al Gmail,
# los clasifica con Claude y solo los urgentes se avisan por WhatsApp a los encargados de esa propiedad.

GMAIL_USER = os.environ.get("GMAIL_USER", "").strip()
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
GMAIL_POLL_SECONDS = int(os.environ.get("GMAIL_POLL_SECONDS", "60"))
HOST_NAMES = [n.strip().lower() for n in os.environ.get("HOST_NAMES", "Elena,María,Maria,Jessica,Yessica,Mariana,Roberto,Alberto,Ricardo").split(",") if n.strip()]
GMAIL_STATUS = "sin configurar" if not (GMAIL_USER and GMAIL_APP_PASSWORD) else "iniciando"
AIRBNB_LINK_RE = re.compile(r"https://(?:www\.)?airbnb\.[a-z.]+/(?:hosting/(?:messages|inbox|thread)[^\s\"'<>]*|messaging/[^\s\"'<>]*|z/q/[^\s\"'<>]*)", re.I)

AIRBNB_SCHEMA = {
    "type": "object",
    "properties": {
        "es_mensaje_de_huesped": {"type": "boolean", "description": "true si el correo es un mensaje nuevo escrito por un huésped (no reseña, pago, promoción, etc.)"},
        "escrito_por_anfitrion": {"type": "boolean", "description": "true si el mensaje lo escribió alguien del equipo/anfitriona y no el huésped"},
        "huesped": {"type": "string"},
        "propiedad": {"type": "string", "enum": ["UVA Poniente", "Depani", "Aldea Villas Robalo", "Aldea Villas N23 Naranja", "Amira Tulum", "Desconocida"]},
        "departamento": {"type": "string"},
        "urgente": {"type": "boolean"},
        "que_pasa": {"type": "string", "description": "Resumen de 1 línea para el equipo"},
        "respuesta_sugerida": {"type": "string", "description": "Borrador breve y cálido para que el equipo lo pegue en Airbnb"},
    },
    "required": ["es_mensaje_de_huesped", "escrito_por_anfitrion", "huesped", "propiedad", "departamento", "urgente", "que_pasa", "respuesta_sugerida"],
    "additionalProperties": False,
}

AIRBNB_SYSTEM = """Clasificas correos de aviso de Airbnb de Homely Hosts. Propiedades: UVA Poniente (antes Casa Elena; Puebla, deptos 101-208),
Depani (CDMX; en Airbnb "Mezzanine Reforma", MZ, MZ 1A, MZ 1B), Aldea Villas Robalo (Cancún, Robalo 14/15/16, R14/R15/R16),
Aldea Villas N23 Naranja (Cancún), Amira Tulum. Deduce propiedad y depto del nombre del anuncio.
Anfitrionas/equipo: """ + ", ".join(HOST_NAMES) + """. Si el mensaje es de ellas, escrito_por_anfitrion = true.

URGENTE = necesita que una persona actúe pronto:
- No puede entrar, no funciona el código, caja de llaves, está afuera esperando, llegada hoy con problema.
- Algo descompuesto o no funciona (agua, luz, gas, baño, wifi caído, A/C, cerradura), fuga, plaga, limpieza mal.
- Emergencia, seguridad, salud, ruido grave, vecinos, policía.
- Queja fuerte, enojo, amenaza de mala reseña, pide reembolso o cancelar.
- Pide algo físico ya (cobijas, toallas, papel) o guardado de maletas hoy.
NO urgente: preguntas generales, agradecimientos, confirmaciones, dudas de reservas futuras, avisos automáticos, reseñas, pagos.
La respuesta sugerida: breve, cálida, en el idioma del huésped, sin dar códigos ni dirección exacta. Responde en el JSON indicado."""


def _email_text(msg):
    import email.header
    subj = str(email.header.make_header(email.header.decode_header(msg.get("Subject", ""))))
    plain, html = "", ""
    for part in msg.walk():
        ct = part.get_content_type()
        if part.get_content_maintype() == "multipart":
            continue
        try:
            payload = part.get_payload(decode=True) or b""
            text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            continue
        if ct == "text/plain" and not plain:
            plain = text
        elif ct == "text/html" and not html:
            html = text
    raw = plain or html
    links = AIRBNB_LINK_RE.findall(raw + " " + html)
    if not plain and html:
        raw = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
        raw = re.sub(r"<[^>]+>", " ", raw)
    import html as _h
    raw = re.sub(r"[ \t\r\f\v]+", " ", _h.unescape(raw))
    raw = re.sub(r"\n\s*\n+", "\n", raw).strip()
    return subj, raw[:6000], (links[0] if links else "https://www.airbnb.mx/hosting/messages")


def classify_airbnb(subject, body):
    resp = client.messages.create(
        model=MODEL, max_tokens=800,
        system=[{"type": "text", "text": AIRBNB_SYSTEM, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": f"Asunto: {subject}\n\n{body}"}],
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": AIRBNB_SCHEMA}},
    )
    if resp.stop_reason == "refusal":
        return None
    return json.loads(next((b.text for b in resp.content if b.type == "text"), "{}"))


def notify_airbnb(r, link):
    nums = staff_for(r["propiedad"]) if r["propiedad"] != "Desconocida" else (staff_for("default") or [])
    if r["propiedad"] == "Desconocida":
        # sin propiedad clara avisa a todos los encargados (sin repetir)
        nums = list(dict.fromkeys(n for k in STAFF for n in staff_for(k)))
    lugar = f"{r['propiedad']} {r['departamento']}".strip()
    texto = (f"🚨 Mensaje urgente en Airbnb\nHuésped: {r['huesped']}\nLugar: {lugar}\nQué pasa: {r['que_pasa']}\n"
             f"Respuesta sugerida: {r['respuesta_sugerida']}\nAbrir: {link}")
    aprobada = template_status(AIRBNB_TEMPLATE) == "APPROVED"
    for to in nums:
        if aprobada and send_template(to, [_param(r["huesped"]), _param(lugar), _param(r["que_pasa"]),
                                           _param(r["respuesta_sugerida"]), _param(link)], AIRBNB_TEMPLATE):
            continue
        send_text(to, texto)


def gmail_check_once():
    import email
    import imaplib
    global GMAIL_STATUS
    m = imaplib.IMAP4_SSL("imap.gmail.com", timeout=60)
    try:
        m.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        m.select("INBOX", readonly=True)  # solo lectura: no marca nada como leído
        with closing(db()) as con:
            row = con.execute("SELECT valor FROM estado WHERE clave='gmail_uid'").fetchone()
            typ, data = m.uid("search", None, '(FROM "airbnb")')
            uids = [int(u) for u in (data[0] or b"").split()]
            if row is None:
                # primera vez: empezar desde ahora, sin procesar correos viejos
                ultimo = max(uids) if uids else 0
                con.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES ('gmail_uid', ?)", (str(ultimo),))
                con.commit()
                GMAIL_STATUS = f"conectado ({len(uids)} correos de Airbnb previos ignorados)"
                return
            ultimo = int(row[0])
            nuevos = [u for u in uids if u > ultimo][:50]
            urgentes = 0
            for uid in nuevos:
                typ, msgdata = m.uid("fetch", str(uid), "(BODY.PEEK[])")
                raw = next((x[1] for x in msgdata if isinstance(x, tuple)), b"")
                subject, body, link = _email_text(email.message_from_bytes(raw))
                try:
                    r = classify_airbnb(subject, body)
                except Exception:  # noqa: BLE001
                    log.exception("Error clasificando correo de Airbnb")
                    r = None
                es_urgente = bool(r and r["es_mensaje_de_huesped"] and not r["escrito_por_anfitrion"] and r["urgente"])
                con.execute("INSERT INTO airbnb_correos (uid, asunto, urgente, resumen, ts) VALUES (?,?,?,?,?)",
                            (uid, subject[:200], int(es_urgente), (r or {}).get("que_pasa", ""), time.time()))
                if es_urgente:
                    urgentes += 1
                    log.info("Airbnb urgente: %s | %s", subject[:80], r["que_pasa"])
                    notify_airbnb(r, link)
                con.execute("UPDATE estado SET valor=? WHERE clave='gmail_uid'", (str(uid),))
                con.commit()
            GMAIL_STATUS = f"conectado · última revisión {datetime.now(ZoneInfo('America/Cancun')):%H:%M} · {len(nuevos)} nuevos, {urgentes} urgentes"
    finally:
        try:
            m.logout()
        except Exception:  # noqa: BLE001
            pass


def gmail_loop():
    global GMAIL_STATUS
    while True:
        try:
            gmail_check_once()
        except Exception as e:  # noqa: BLE001
            GMAIL_STATUS = f"error {type(e).__name__}: {str(e)[:120]}"
            log.error("Gmail: %s", GMAIL_STATUS)
        time.sleep(GMAIL_POLL_SECONDS)


@app.on_event("startup")
def start_gmail():
    if GMAIL_USER and GMAIL_APP_PASSWORD:
        import threading
        threading.Thread(target=gmail_loop, daemon=True).start()


# ---------- Reservaciones de la página (uvaponiente.com) ----------

@app.post("/web/reserva")
async def web_reserva(request: Request, tasks: BackgroundTasks):
    if not RESERVAS.WEB_SECRET or request.headers.get("x-web-secret", "") != RESERVAS.WEB_SECRET:
        raise HTTPException(status_code=403)
    b = await request.json()
    import sys
    if b.get("evento") == "aviso_dueno":  # se espera el resultado para que la página pueda reintentar
        ok = await run_in_threadpool(RESERVAS.avisar_dueno, sys.modules[__name__], b)
        if not ok:
            raise HTTPException(status_code=502, detail="WhatsApp no aceptó el aviso")
        return {"ok": True}
    tasks.add_task(RESERVAS.procesar, sys.modules[__name__], b)
    return {"ok": True}


@app.post("/makaua/reserva")
def makaua_reserva(request: Request, b: dict = Body(...)):
    """Reservación nueva en Aldea Makaua: aviso al dueño. ok=true solo si WhatsApp aceptó el mensaje."""
    if not MAKAUA.autorizado(request.headers.get("x-makaua-secret")):
        raise HTTPException(status_code=403)
    import sys
    return {"ok": bool(MAKAUA.procesar(sys.modules[__name__], b))}


WA_NUMERO_LIGA = os.environ.get("WA_NUMERO_LIGA", "529986180124")


def _param_liga(v, maximo=40):
    v = decodificar_url(v or "").replace("_", " ").replace("+", " ")
    return re.sub(r"\s+", " ", re.sub(r"[^\w .,#()-]", "", v)).strip()[:maximo]


_MESES = {"ene": "enero", "feb": "febrero", "mar": "marzo", "abr": "abril", "may": "mayo", "jun": "junio",
          "jul": "julio", "ago": "agosto", "sep": "septiembre", "oct": "octubre", "nov": "noviembre", "dic": "diciembre"}


def _fecha_liga(d):
    """'21 de dic de 2026' -> '21 de diciembre'. Si la liga se cortó en el primer espacio solo llega '21' -> 'día 21'."""
    d = _param_liga(d, 30).lower()
    m = re.match(r"(\d{1,2})(?:\D+([a-zé]{3}))?", d)
    if not m or not 1 <= int(m.group(1)) <= 31:
        return ""
    mes = _MESES.get((m.group(2) or "")[:3])
    return f"{int(m.group(1))} de {mes}" if mes else f"día {int(m.group(1))}"


def _redirigir_wa(n: str = "", c: str = "", l: str = "", h: str = "", p: str = "", d: str = ""):
    """Liga para los mensajes de Airbnb: /wa?c=Puebla&l=101&n=Maximiliano&d=21 de dic de 2026
    (l = Loft, h = Habitación, p = Departamento, d = llegada). Airbnb vuelve a codificar las ligas wa.me (el huésped veía %20),
    así que esta página arma el texto bien codificado y redirige a WhatsApp. Solo redirige a nuestro número.
    Las variables de Airbnb con espacios cortan la liga en el primer espacio, por eso n y d van al final:
    con "José Luis" llega solo "José" (y se pierde la fecha); con la fecha llega solo el día."""
    from urllib.parse import quote
    from fastapi.responses import RedirectResponse
    nombre, ciudad, espacio = _param_liga(n), _param_liga(c) or "Puebla", _param_liga(l, 15)
    habitacion, depto, llegada = _param_liga(h, 15), _param_liga(p, 15), _fecha_liga(d)
    texto = "¡Hola!"
    texto += f" Soy {nombre}," if nombre else ""
    texto += f" tengo una reserva confirmada en {ciudad}"
    tipo, num = ("Loft", espacio) if espacio else ("Habitación", habitacion) if habitacion else ("Departamento", depto)
    texto += f" ({tipo} {num})." if num else "."
    texto += f" Llego el {llegada}." if llegada else ""
    return RedirectResponse(f"https://wa.me/{WA_NUMERO_LIGA}?text={quote(texto)}", status_code=302)


@app.get("/wa")
def liga_whatsapp(n: str = "", c: str = "", l: str = "", h: str = "", p: str = "", d: str = ""):
    return _redirigir_wa(n=n, c=c, l=l, h=h, p=p, d=d)


def liga_corta(espacio: str, nombre: str = "", fecha: str = ""):
    """Liga corta en wa.uvaponiente.com: /101/Nombre/21 (Loft), /h103B/... (Habitación), /d111/... (Departamento),
    /puebla/Nombre/21 (sin espacio). Nombre y fecha van al final porque Airbnb corta la liga en el primer espacio."""
    e = decodificar_url(espacio).strip()
    kw = {"n": nombre, "d": fecha, "c": "Puebla"}
    if re.fullmatch(r"\d+[A-Za-z]?", e):
        kw["l"] = e
    elif re.fullmatch(r"[hH]\d+[A-Za-z]?", e):
        kw["h"] = e[1:]
    elif re.fullmatch(r"[dD]\d+[A-Za-z]?", e):
        kw["p"] = e[1:]
    elif e.lower() != "puebla":
        raise HTTPException(status_code=404)
    return _redirigir_wa(**kw)


@app.get("/tarjetas/{nombre}")
def tarjeta(nombre: str):
    from fastapi.responses import Response
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,40}\.png", nombre):
        raise HTTPException(status_code=404)
    f = DATA_DIR / "tarjetas" / nombre
    if not f.exists():
        raise HTTPException(status_code=404)
    return Response(f.read_bytes(), media_type="image/png")


@app.get("/")
def health():
    return {"ok": True, "modelo": MODEL, "bot_activo": BOT_ENABLED, "responde_a": "todos" if PILOT_ALL else f"{len(PILOT)} numeros de prueba", "webhook": WEBHOOK_STATUS, "plantilla_aviso": template_status(TEMPLATE), "plantilla_airbnb": template_status(AIRBNB_TEMPLATE),
            "reservas_web": "activo" if RESERVAS.WEB_SECRET else "falta WEB_SECRET",
            "plantilla_makaua": template_status(MAKAUA.TEMPLATE),
            "plantillas_reserva": {n: template_status(n) for n in RESERVAS.TEMPLATES},
            "gmail": GMAIL_STATUS,
            "avisos_a": {k: len(staff_for(k)) for k in STAFF},
            "direccion_puebla": "configurada" if DIRECCION_PUEBLA else "falta DIRECCION_PUEBLA",
            "direcciones_cdmx_cancun": "configuradas" if DIRECCIONES_CDMX_CANCUN else "falta DIRECCIONES_CDMX_CANCUN",
            "llamadas_avisadas": len(LLAMADAS_AVISADAS),
            "sin_telefono": sin_telefono(),
            "eventos_recientes": eventos_recientes()}


def sin_telefono():
    """Huéspedes que escriben sin teléfono visible, y horas de mensajes viejos que quedaron sin contestar por eso."""
    try:
        with closing(db()) as con:
            n = con.execute("SELECT COUNT(*) FROM identidades WHERE wa_id IS NULL").fetchone()[0]
            total = con.execute("SELECT COUNT(*) FROM mensajes WHERE wa_id IS NULL AND rol='huesped'").fetchone()[0]
            rows = con.execute("SELECT ts FROM mensajes WHERE wa_id IS NULL AND rol='huesped' ORDER BY ts DESC LIMIT 10").fetchall()
        return {"huespedes_atendidos": n, "mensajes_perdidos_antes": total,
                "ultimos_perdidos": [time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts - 5 * 3600)) for ts, in rows]}
    except Exception:  # noqa: BLE001
        return {}


def eventos_recientes():
    # Solo tipo y hora (sin contenido) de los últimos eventos de Meta que no son mensajes normales.
    try:
        with closing(db()) as con:
            rows = con.execute("SELECT tipo, ts FROM crudo ORDER BY id DESC LIMIT 10").fetchall()
        return [f"{t} {time.strftime('%Y-%m-%d %H:%M', time.gmtime(ts - 5 * 3600))}" for t, ts in rows]
    except Exception:
        return []


# Liga corta (wa.uvaponiente.com). Se registra al final para no tapar ninguna otra ruta.
for _ruta in ("/{espacio}", "/{espacio}/{nombre}", "/{espacio}/{nombre}/{fecha}"):
    app.add_api_route(_ruta, liga_corta, methods=["GET"], include_in_schema=False)
