# Asistente de WhatsApp de Aldea Makaua

Contesta en el +52 777 569 4983 y avisa al equipo cuando hace falta una persona. Es un servicio aparte del de Uva Poniente: no comparten código en uso, clave ni base de datos.

## Variables en Render

| Variable | Qué es |
| --- | --- |
| `D360_API_KEY` | Clave del canal **Aldea Makaua Tepoztlán** en 360dialog. Nunca la de Uva Poniente. |
| `ANTHROPIC_API_KEY` | Clave de la API de Claude. |
| `WEBHOOK_SECRET` | Render la genera sola. |
| `STAFF_NUMBERS` | WhatsApp a los que se avisa, separados por comas. |
| `PILOT_NUMBERS` | A quién contesta: vacío = nadie, números separados por comas = solo ellos, `*` = todos menos el equipo. |
| `HUMAN_PAUSE_MINUTES` | Minutos que se calla en un chat cuando alguien contesta desde la app. 120. |
| `BOT_ENABLED` | `0` apaga las respuestas. |
| `AUTO_WEBHOOK` | `0` evita que se conecte solo al número. |

## Al arrancar

1. Comprueba en 360dialog que la clave sea la de Makaua y que el número no tenga otro webhook. Si algo no cuadra, no cambia nada.
2. Registra su webhook.
3. Pide a Meta la plantilla `aviso_equipo_makaua`. Mientras no esté aprobada, los avisos solo llegan a quien le haya escrito al número en las últimas 24 horas.

La dirección principal del servicio muestra el estado: `webhook` debe decir `registrado` y `plantilla_aviso`, `APPROVED`.

## Cambiar respuestas

La información está en `conocimiento.md` y las reglas en `SYSTEM`, dentro de `app.py`. No pongas ahí el código de la puerta ni la clave del wifi.

## Probar

`python -m pytest test_app.py`. Usa mensajes simulados: no escribe a nadie ni gasta en Claude. En WhatsApp, un número de prueba puede mandar `/reiniciar` para empezar de cero.
