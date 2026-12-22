# Vídeos en el chat de WhatsApp: recibirlos y enviarlos sin que los vea el agente

Preparado el 22/12/2026 sobre `main` (c90ea96). Es una propuesta de arquitectura, no está construido.
Lo marcado como **[sin verificar]** vive fuera del repo (n8n, Meta) y hay que comprobarlo antes de fiarse.

## 1. Objetivo

- El personal **recibe** vídeos que manda el paciente y puede abrirlos en el panel.
- El personal **envía** vídeos al paciente desde el compositor del hilo.
- **El agente (LLM) no ve nunca el binario ni lo interpreta.** El vídeo es para las personas de la clínica.

Fuera de alcance: documentos/PDF (misma idea, fase 2), stickers, ubicación, promover un vídeo a `Lesion`.

## 2. Estado actual (verificado en el código)

| Qué | Dónde | Hoy |
|---|---|---|
| Tipos de adjunto | `agent/models.py` `ChatAttachment.Kind` | Solo `IMAGE` y `AUDIO`. |
| Entrada del binario | `agent/media.py` `_KIND_BY_MESSAGE_TYPE`, `attach_media()` | Solo imagen y audio; un vídeo lanza «solo imagen o audio». |
| Validación | `agent/models.py` `ChatAttachment.save()` | `prepare_chat_image if kind == IMAGE else prepare_chat_audio`: **cualquier otro tipo caería en la validación de audio**. |
| Ficheros | `agent/files.py` | Lista blanca por firma de bytes (audio), imágenes reescritas sin metadatos, claves `chat-media/<2>/<uuid><ext>`. |
| Salida | `agent/services.py` `send_staff_media()` | Imagen o audio. Directo a la Cloud API, sin n8n; el agente no se entera. |
| Cloud API | `agent/whatsapp.py` `send_media()` | Genérica en el tipo; el pie de texto solo si `media_type == 'image'`. `upload_media` con `timeout=60`. |
| Panel | `templates/agent/_message_bubble.html` | Foto con marcador difuminado «Toca para ver» (visor), audio con `preload="none"`. Vídeo y documento: «no disponible en el panel». |
| Compositor | `templates/agent/_composer.html` | `accept` solo imagen/audio; textos de ayuda con los límites. |
| Servir | `agent/media.py` `signed_media_url()`, `GET /chats/adjuntos/<id>/` | URL firmada de 300 s, `no-store`, `AccessLog`, agente denegado. Ya pone `ResponseContentType` = mime del adjunto. |
| Retención | `agent/retention.py` `_purgeable_messages()` | Solo se salvan los mensajes con foto; **todo lo demás se purga y su objeto se borra del bucket**. |
| Inmutabilidad | migración `agent/0009` | Trigger de PostgreSQL: ningún `UPDATE` sobre `chat_attachments`. |
| nginx | `nginx/nginx.conf` | `client_max_body_size 20M` (cabe un vídeo de 16 MB). |
| n8n | `WA-Inbound-Orchestrator`, `WA-Media-Ingest` | **[sin verificar]** qué hace hoy con un mensaje de tipo vídeo (si el agente llega a contestarlo). |

Un vídeo entrante ya se registra como mensaje (`MessageType.VIDEO`, vista previa «🎬 Vídeo»); lo que falta es guardar el archivo.

## 3. Arquitectura

```
Paciente → Meta → n8n ─┬─ texto / nota de voz → agente (LLM) → respuesta
                       └─ vídeo → WA-Media-Ingest → POST /api/agent/messages/<id>/media/ → bucket privado
                                  └── aquí termina la rama: nunca llega al nodo del agente
Panel → POST /chats/<id>/enviar/ → Django (valida y guarda) → Meta → paciente   (n8n y AgentMemory no se enteran)
Panel ← GET /chats/adjuntos/<id>/ ← URL firmada (300 s, no-store, AccessLog) ← bucket privado
```

Principios (los mismos que fotos y audio):

1. **Django es el almacén; el LLM solo recibe el texto que n8n le pasa.** Que el agente no interprete el vídeo se garantiza haciendo que la rama de n8n termine en «guardar».
2. Mismo bucket privado `clinical_media`, prefijo `chat-media/`, clave UUID, solo la clave en la base, nunca una URL.
3. Validación por **contenido** (firma de bytes), con lista blanca; nunca por extensión ni por `Content-Type`.
4. Un adjunto por mensaje y **inmutable**: el binario llega después del texto y no se toca.
5. Nunca por sorpresa: marcador «Toca para ver», sin miniatura (un fotograma ya enseña contenido), cada visualización deja su `AccessLog`.

## 4. Cambios en Django

1. **Modelo.** `ChatAttachment.Kind.VIDEO = 'video'` (cabe en `max_length=10`). Migración solo de `choices`, sin cambio de esquema.
2. **Validación** (`agent/files.py`): `ALLOWED_VIDEO_TYPES` (`video/mp4` → `.mp4`, `video/3gpp` → `.3gp`), `CHAT_VIDEO_MAX_BYTES` (16 MiB, como `CHAT_AUDIO_MAX_BYTES`), `prepare_chat_video()`. Firma ISO-BMFF: bytes 4–8 = `ftyp` y *brand* en lista blanca (`isom`, `iso2`, `mp41`, `mp42`, `3gp4`, `3gp5`…). Rechazar vacío, exceso de tamaño y todo lo demás. Ampliar `PreparedMedia.extension` y `chat_media_upload_to`.
3. **Despacho por tipo** (`ChatAttachment.save()`): sustituir el `if/else` por un diccionario `kind → prepare_*`, para que un tipo nuevo no pueda caer en el validador equivocado.
4. **Entrada** (`agent/media.py`): añadir `MessageType.VIDEO → Kind.VIDEO` en `_KIND_BY_MESSAGE_TYPE`.
5. **Salida** (`agent/services.py`): `send_staff_media()` pasa de `is_audio` (booleano) a detectar `image | audio | video`; el vídeo admite pie de texto. `agent/whatsapp.py` `send_media()`: pie para `image` y `video`. Comprobar que el tipo sale como `video/mp4` o `video/3gpp`.
6. **Vista** (`ChatSendMessageView`): sin cambios de fondo; actualizar el docstring («pie de foto, solo en imágenes»).
7. **Timeouts.** `upload_media` (60 s) y `send_media` (30 s) se ejecutan dentro de la petición del panel: 16 MB por una línea lenta puede no caber. Mínimo, subir el de `upload_media`. Mejor: dejar el mensaje en `queued` y subir/enviar en una tarea de Celery (el servicio ya crea el mensaje en `queued` y notifica por `broadcast_message`).
8. **Metadatos del vídeo (decisión abierta, ver §7).** Restricción de diseño: el trigger de `agent/0009` impide cualquier `UPDATE`, así que **cualquier limpieza tiene que hacerse dentro de `prepare_chat_video()`, antes del primer `save()`**; no vale una tarea posterior que reescriba el fichero.

## 5. Cambios en el panel

- `_message_bubble.html`: rama `video` igual que la de foto (marcador «Vídeo · Toca para ver», sin `src` ni `poster`). Sin adjunto aún: «Vídeo sin descargar todavía». Ya no debe entrar en la rama «no disponible».
- `static/js/chat_inbox.js`: el visor (`data-media-open`) hoy pinta una imagen; hace falta que pinte `<video controls preload="none" playsinline>` cuando el adjunto es vídeo. Nada de autoplay.
- `_composer.html`: ampliar `accept` (`video/mp4,video/3gpp,.mp4,.3gp`) y los textos de ayuda con el límite.
- Vídeos que graba un iPhone (`.mov`, HEVC): Meta los rechazará. Mensaje claro al staff en vez del error crudo («WhatsApp no admite este formato; envíalo en MP4/H.264»).
- Probar la reproducción en **Safari/iPhone**: el vídeo con `Cache-Control: no-store` y peticiones de rango (R2 las admite) a veces se porta distinto.

## 6. Cambios en n8n (no viven en el repo) [sin verificar]

1. `WA-Inbound-Orchestrator`: comprobar cómo se enruta por `type`. Para `video` debe ir a `WA-Media-Ingest` y **terminar**: sin nodo del agente y sin escribir `AgentMemory`. Comprobar también qué pasa hoy con las fotos: la regla debe ser la misma para todos los binarios.
2. `WA-Media-Ingest`: aceptar `video` y mantener «no guardar ejecuciones» (el vídeo no debe quedarse en n8n). Revisar límites de datos binarios de n8n con 16 MB.
3. Qué recibe el paciente: por defecto, nada del agente; el mensaje queda en el hilo y avisa al personal como cualquier otro. Alternativa: un texto fijo («lo verá el equipo»). Decisión abierta.

## 7. Decisiones abiertas (de la clínica/producto, no técnicas)

1. **Metadatos.** (A) guardar el vídeo tal cual llega, como ya se hace con el audio; (B) quitar metadatos del contenedor sin recodificar (`ffmpeg -map_metadata -1 -c copy`, dentro de `prepare_chat_video()`, con tiempo máximo). B exige `ffmpeg` en la imagen de Docker y cuida la RAM (el servidor comparte máquina con n8n). Un vídeo que llega por WhatsApp ya pasó por Meta, pero **no se da por hecho** que borre el GPS: probar con un vídeo con ubicación.
2. **Retención.** Hoy un vídeo nuevo se **purgaría** como un audio (y su objeto se borraría del bucket), porque solo las fotos se salvan. Elegir: purgar como el audio, o salvarlo como la foto (`_purgeable_messages`; ojo: el informe llama `audio_files` a lo que borra). Salvarlo hace crecer R2 y la copia de B2 sin techo.
3. **Respuesta al paciente** (§6.3).

## 8. Efectos colaterales a revisar

- **Exportación** (`exports/schema.py`, `FileSpec('file', 'chat-media', 'checksum')`): ya incluye cualquier adjunto; los ZIP pesarán más. Actualizar el texto de `exports/readme.py` («Fotos y notas de voz»).
- **Copia de seguridad** (`backup/files-backup.sh`, `backup/README.md`): el prefijo `chat-media/` ya está cubierto; revisar el coste.
- **Documentación**: ampliar la sección «WhatsApp attachments» de `CLAUDE.md`.
- **Límites de Meta** [sin verificar, contrastar con la documentación vigente de la Cloud API antes de fijar constantes]: vídeo MP4/3GPP con H.264 + AAC, unos 16 MB.

## 9. Pruebas (pytest, `tests/agent/`)

- Validación: MP4 válido pasa; vacío, demasiado grande, firma falsa con extensión `.mp4` y un Ogg/Theora (vídeo) disfrazado de audio se rechazan.
- `attach_media` con vídeo: 201 una vez, 409 la segunda, 400 si el mensaje no es de vídeo o es saliente.
- `ChatAttachment` de vídeo no se puede modificar ni borrar (como los demás).
- `send_staff_media` con vídeo (Meta simulado): éxito, fallo de Meta → mensaje `failed`, fichero inválido → no queda ni mensaje ni adjunto, audio con texto sigue rechazado.
- Servir: agente denegado, otra clínica denegada, `AccessLog`, cabeceras `no-store` y `no-referrer`.
- Panel: la burbuja de vídeo no contiene `src` ni `poster` antes de pulsar.
- Retención según lo decidido en §7.2.

## 10. Orden de entrega sugerido

1. Recibir: modelo, validación, `attach_media`, burbuja y visor, ajuste de n8n, pruebas. Es lo que desbloquea ver los vídeos del paciente.
2. Enviar: compositor, `send_staff_media`, `send_media`, timeouts.
3. Documentos (PDF), con descarga en vez de visor en línea.

Todo lo clínico exige `AccessLog` y el agente denegado: aquí ya lo cumple `ChatMediaView`; no hay que abrir ninguna ruta nueva.
