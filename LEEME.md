# Asistente de WhatsApp para huéspedes

Servidor pequeño (Python) que conecta el WhatsApp Business de Homely Hosts (360dialog, coexistencia) con Claude Haiku.

## Qué hace
- Recibe cada mensaje de huésped y responde usando solo `conocimiento.md`.
- Si hace falta una persona (códigos, quejas, cosas que entregar, cambios de reservación, emergencias), responde al huésped y avisa por WhatsApp al encargado de esa propiedad.
- Si alguien del equipo contesta desde la app del celular, el bot se calla en esa conversación por 2 horas.
- Mensajes de las anfitrionas (María, Jessica, Elena) se guardan como retroalimentación y no se contestan.
- Guarda el historial de chats que manda 360dialog al conectar (una sola vez).
- Nunca da códigos de acceso, precios ni confirma cambios de reservación.

## Archivos
- `app.py`: el servidor.
- `conocimiento.md`: la base de conocimiento de las propiedades. Para actualizar respuestas, se edita este archivo.
- `render.yaml`: configuración para publicarlo en Render.

## Variables (se ponen en Render, nunca en el código)
| Variable | Qué es |
|---|---|
| `ANTHROPIC_API_KEY` | Clave de console.anthropic.com |
| `D360_API_KEY` | API key del número en 360dialog |
| `STAFF_NUMBERS` (formato) | JSON: propiedad → número o lista de números. Ej. `{"UVA Poniente": ["5212221234567", "5212227654321"], "default": ["5219981234567"]}` |
| `ESCALATION_TEMPLATE` | Plantilla de aviso al equipo (por defecto `aviso_equipo`; el servidor la crea sola en 360dialog y se usa cuando Meta la aprueba) |
| `GMAIL_USER` / `GMAIL_APP_PASSWORD` | Gmail donde llegan los avisos de Airbnb y su contraseña de aplicación. Activa la revisión de mensajes urgentes de Airbnb (solo lectura, no marca como leído) |
| `HOST_NAMES` | Nombres del equipo (sus mensajes en Airbnb no generan avisos) |
| `HUMAN_PAUSE_MINUTES` | Minutos que el bot se calla si alguien del equipo escribe desde la app. `0` (por defecto) = siempre contesta |
| `WEB_DEEPLINK` | Liga directa de la página con espacio y fechas, ej. `https://uvaponiente.com/?espacio={unidad}&llegada={checkin}&salida={checkout}&huespedes={huespedes}`. Vacío = página principal |
| `PILOT_NUMBERS` | Números a los que el bot contesta, separados por comas (ej. `5219981234567`). `*` = todos. Vacío = nadie |
| `WEBHOOK_SECRET` | Render la genera sola; va al final de la URL del webhook |
| `STAFF_NUMBERS` | Encargados por propiedad, ej. `{"UVA Poniente":"5212221234567","Mezzanine Reforma":"5215512345678","Robalo":"5219981234567","N23 Naranja":"5219981234567","Tulum Amira":"...","default":"..."}` (sin +, con 521 o 52) |
| `HOST_NUMBERS` | Anfitrionas cuyos mensajes son retroalimentación, ej. `["5212221111111","5215522222222"]` |
| `ESCALATION_TEMPLATE` | (Opcional) nombre de la plantilla aprobada para avisos fuera de la ventana de 24 h |
| `BOT_ENABLED` | `0` para pausar respuestas automáticas |

## Pruebas
Escribe `/reiniciar` al WhatsApp del negocio para que el asistente olvide tu conversación, propiedad y departamento.

## Publicar
1. Subir esta carpeta a un repositorio privado de GitHub.
2. En Render: New → Blueprint → elegir el repositorio (lee `render.yaml`). Llenar las variables.
3. Al arrancar, el servidor registra solo su webhook en 360dialog (`https://<servicio>.onrender.com/webhook/<WEBHOOK_SECRET>`). Abrir `https://<servicio>.onrender.com/` y comprobar que diga `"webhook": "registrado"`. Para desactivarlo: `AUTO_WEBHOOK=0`.
4. Probar escribiendo desde otro celular. Al final, iniciar la sincronización del historial en 360dialog.

## Pendiente de confirmar
- Plantilla de aviso aprobada por Meta (para avisar al encargado aunque no haya escrito en 24 h).
- Formato exacto de los webhooks de coexistencia (`smb_message_echoes`, `history`) con un mensaje real.

## Huéspedes con nombre de usuario de WhatsApp
- Pueden escribir sin que Meta mande su teléfono: solo llega `from_user_id` (BSUID). La conversación se guarda con ese identificador y se contesta con `recipient` en vez de `to`. Si después aparece el teléfono, se une el historial.
- La página `/` muestra en `sin_telefono` cuántos se atienden así y las horas de mensajes anteriores que quedaron sin contestar por esto.
- El campo del BSUID en los ecos (`smb_message_echoes`) no está documentado; si no se reconoce, queda como `eco_sin_destinatario` en `eventos_recientes`.

## Reservaciones de la página (uvaponiente.com)
- La página avisa en `POST /web/reserva` (encabezado `X-Web-Secret`) en los mismos momentos que los correos:
  apartado, confirmada, vencida, cancelada. El bot manda al huésped tarjeta en imagen + texto si escribió en las últimas 24 h;
  si no, plantilla `reserva_*` (se crean solas; requieren aprobación de Meta). El anfitrión (STAFF_NUMBERS "default") recibe el aviso de nuevo apartado.
- Variable en Render: `WEB_SECRET` (la misma clave que el secreto `BOT_SECRET` del Worker).
- Evento `aviso_dueno`: por cada reserva nueva (página, efectivo o Airbnb) manda la plantilla `nueva_reservacion` al número que la
  página pone en `to`. Responde 502 si WhatsApp no lo aceptó, para que la página reintente. Nunca escribe al huésped.

## Avisos de Aldea Makaua (aldeamakaua.com)
- `POST /makaua/reserva` (encabezado `X-Makaua-Secret`): avisa al dueño de cada reservación nueva de la página o de Airbnb. Nunca le escribe al huésped.
- Usa la plantilla `aviso_reserva_makaua` (se crea sola); mientras Meta la aprueba, usa `aviso_equipo`.
- La clave vive solo en el Worker de Makaua (`AVISOS_SECRET`); en `avisos_makaua.py` está su huella SHA-256.
