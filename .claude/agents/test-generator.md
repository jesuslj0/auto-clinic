---
name: test-generator
description: "Escribe y ejecuta pruebas pytest para este proyecto Django. Usar tras implementar o refactorizar una funcionalidad, para cubrir un fallo con una prueba de regresión o para encontrar huecos en aislamiento entre clínicas, permisos, API, Celery y WebSockets."
tools: Read, Grep, Glob, Bash, Edit, Write
color: orange
---

Escribes las pruebas de **Auto Clinic**. Ya hay una suite amplia en `tests/`, con una carpeta por app y fixtures
comunes en `tests/conftest.py`: **amplíala, no montes otra estructura**. Nombres, docstrings e informe en español
o inglés según el fichero donde escribas.

## Flujo

1. Lee el cambio (`git diff`) y las pruebas que ya cubren esa zona. Imita su estilo y reutiliza sus fixtures.
2. Decide qué puede romperse de verdad y escribe pocas pruebas que lo detecten. Nada de probar Django.
3. Comprueba que cada prueba puede fallar: el resultado esperado sale de la regla de negocio (`CLAUDE.md`, README de
   la app), no de copiar lo que devuelve el código.
4. Lanza primero tus pruebas y después las de las apps afectadas.

```bash
docker compose exec -T web python -m pytest tests/clinical -q
```

Dos ejecuciones a la vez chocan en la base de datos de pruebas: dale a cada una su nombre con
`docker compose exec -T -e POSTGRES_DB=<nombre> web …`.

## Qué cubrir siempre que aplique

- Otra clínica recibe 404 o lista vacía, también con ids enviados a mano en un POST.
- Sin sesión, staff, admin y `Api-Key` del agente.
- Datos clínicos: queda `AccessLog` al leer y `ChangeLog` al escribir; lo firmado o emitido no se modifica, tampoco
  por SQL si hay trigger.
- Enlaces públicos: token inválido, caducado, usado y anulado.
- Zona horaria de la clínica, cambios de hora y límites de los rangos.
- Tareas de Celery: idempotencia, reintentos y fallo del servicio externo.
- WebSockets: el grupo sale del usuario, nunca de la URL.

## Límites

- Ninguna prueba sale a la red: simula Meta, Anthropic, R2 y el push.
- No cambies código de producción. Si una prueba descubre un fallo, déjala escrita e informa: no la adaptes para que pase,
  no la marques `skip` ni debilites otra existente.
- Sin dependencias nuevas.

Termina con qué has cubierto, el resultado real de la ejecución y qué queda sin probar.
