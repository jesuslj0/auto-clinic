# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

### Running the project

```bash
docker compose up --build    # Start all services (web, db, redis, celery)
docker compose up            # Start without rebuilding
docker compose down          # Stop all services
```

Services started:
- Web (Django/Daphne ASGI): http://localhost:8000
- Admin: http://localhost:8000/admin/
- REST API: http://localhost:8000/api/
- WebSocket: ws://localhost:8000/ws/appointments/ and ws://localhost:8000/ws/chats/ (session auth; clinic comes from the user)
- PostgreSQL: port 5432
- Redis: port 6379
- Celery worker (background tasks)

### Django management

```bash
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver    # Uses config.settings.dev by default
```

### Settings modules

- `config.settings.dev` — development (DEBUG=True, console email backend)
- `config.settings.prod` — production (HTTPS enforcement, HSTS, secure cookies)

## Architecture

### Apps and responsibilities

| App | Purpose |
|-----|---------|
| `core` | Custom `User` model (email-based auth), `Clinic` model, `TimeStampedModel` base. Login security: attempt limiting (`login_guard.py`, `throttling.py`) and 2FA (`TOTPDevice`, `RecoveryCode`, `two_factor.py`) |
| `patients` | Patient records, scoped per clinic. `tax_id` (NIF/NIE/pasaporte, `patients/tax_id.py`) y la dirección (`address`, `postal_code`, `city`) son datos de facturación: opcionales, en `sensitive` de la auditoría, solo en los formularios de alta/edición — **ni en la ficha ni en la API del agente** (excluidos del serializer) |
| `services` | Service catalog per clinic |
| `appointments` | Appointment lifecycle, WebSocket signals, token-based public actions |
| `notifications` | Celery beat tasks for reminder dispatch; WhatsApp reminders/notices; **panel notifications** (`Notification`, `NotificationPreference`, `PushSubscription`, see «Notificaciones del panel») |
| `billing` | `Subscription` (planes de la clínica), base fiscal (`FiscalIssuer`, series, IVA, `Product`, `Refund`, `InvoiceRecord`; ver «Base fiscal de las facturas») y `PatientInvoice`: factura de paciente que agrupa `PerformedProcedure`. Borrador editable; al emitir copia sus líneas (`lines`, con su IVA), congela `total` y el desglose, toma número de la serie de su emisor y no vuelve a mirar los procedimientos. No se corrige: se rectifica (`rectify()`) o, si no debió emitirse, se anula (`void()`). **Emitir y anular son solo de administradores** (`ClinicAdminRequiredMixin`: gastan número de la serie y no se deshacen); el staff prepara borradores, los lee y **cobra** (el cobro no cierra nada y queda a nombre de quien lo registra). Las series cuentan el año en la zona de la clínica (`billing.managers.series_year`), y un cobro no puede fecharse en el futuro ni en un día anterior a la emisión |
| `agent` | WhatsApp bot state: `AgentMemory` (contexto del LLM), `ConversationSession` (hilo), `ChatMessage` (historial append-only, auditado), `ChatAttachment` (foto/nota de voz del paciente, irremplazable), `WorkflowError`, `AgentProfile` (personalidad del agente por clínica) |
| `knowledge` | Clinic knowledge base: `ClinicKnowledgeBase`, `ClinicInfoQuery`, `ClinicInfoCache` |
| `audit` | Append-only audit trail: `ChangeLog` (writes, via signals) and `AccessLog` (reads, instrumented per view) |
| `clinical` | Clinical core: `MedicalHistory`, `Episode`, `Visit`, `ClinicalNote` (SOAP), `Addendum`. Immutable after signing; soft-delete only. Also versioned anamnesis: `QuestionnaireTemplate`, `TemplateVersion`, `Question`, `QuestionnaireResponse` (immutable literal snapshot) , `ClinicalAlert` (per-patient, deactivated never deleted), `Lesion` (foot-map, coded zone + normalized coords) and its follow-up: `LesionObservation` (measurements per visit) + `LesionAttachment` (photo in a private R2 bucket, signed URLs only). `PerformedProcedure` links a visit to the service catalogue with the price frozen. Versioned informed consent: `ConsentTemplate`, `ConsentVersion`, `SignedConsent` (literal `text_copy` + signature in the private bucket) |
| `exports` | Exportación de datos: ZIP de la ficha de un paciente (con PDF) o de toda la clínica, para la copia que pide el paciente o el traspaso a otro programa. `DataExport` (estado, clave en el bucket privado, caducidad), motor en `builder.py`/`schema.py`. Ver «Exportación de datos» |
| `purchases` | Compras: `Supplier` y `PurchaseDocument` (factura, abono, ticket, albarán, presupuesto de un proveedor) y `PurchaseOrder` (pedidos, enlazados a albaranes y facturas). El archivo se lee solo con Claude (Haiku, Sonnet de respaldo; motor traído de facturia en `purchases/extraction/`) y queda **por revisar**: nada cuenta como gasto hasta que una persona lo confirma. `ExtractionRun` guarda modelo, tokens y coste de cada lectura. Ver «Compras y lectura automática» |
| `core.models.SoftDeleteModel` | Reusable soft-delete mixin (`deleted_at`, `objects`/`all_objects`, `can_be_deleted()`) |

### Auditing (mandatory for clinical data)

The project stores health data: special category under GDPR art. 9, part of the
medical record under Ley 41/2002. Two rules apply to every new piece of the
clinical layer:

- **Every clinical model must be registered in the audit trail**, from its
  app's `AppConfig.ready()`: `audit.registry.register(Model, sensitive=[...])`.
  Nothing is audited automatically. Clinical free text goes in `sensitive`, so
  the log records *that* a field changed but never its value.
- **Every view that exposes clinical data must instrument the read**, with
  `AccessLogMixin` (CBV), `AuditedViewSetMixin` (DRF) or `log_access()`.
  Reads emit no signals, so an uninstrumented view leaves no trace.

Bulk ORM operations (`bulk_create`, `queryset.update()`, `queryset.delete()`)
skip signals and are **not** audited — never use them on a registered model.
See `audit/README.md`.

### Clinical layer (`clinical`)

The clinical core (`MedicalHistory`, `Episode`, `Visit`, `ClinicalNote`,
`Addendum`) is the most legally-sensitive part of the project. Rules for anyone
touching it — see `clinical/README.md` for the full picture:

- **Immutable after signing.** A signed `ClinicalNote` accepts no content
  `UPDATE` and no `DELETE`, ever — enforced both in `save()`/`can_be_deleted()`
  and by a PostgreSQL trigger (`clinical/migrations/0002`). The only possible
  change is adding an `Addendum` (append-only). Never weaken this.
- **Anamnesis is versioned, and answers are frozen.** Publishing a
  `TemplateVersion` freezes it and its `Question`s; changing a questionnaire
  means publishing a new version, never editing the old one. A
  `QuestionnaireResponse` stores a literal `snapshot` (question text + answer),
  not FKs to `Question`, so later edits can never rewrite what a patient
  answered. Same two levels (`clinical/migrations/0004`).
- **Informed consent is versioned, and the signed text is copied.** Same two
  levels as the anamnesis: publishing a `ConsentVersion` freezes it (here the
  text itself is frozen — the document *is* the text) and a draft cannot be
  signed. `SignedConsent.text_copy` stores the **full literal text** signed, not
  just the FK to the version, so republishing or restructuring can never rewrite
  what a patient agreed to. `SignedConsent.sign()` is the normal path; the record
  is immutable and never deleted (`clinical/migrations/0011`).
- **A `Lesion` stores its clinical zone and its drawing coordinates
  separately.** `anatomical_zone` is coded (never free text) and survives an SVG
  redesign; `x`/`y` are 0–1 fractions of the SVG, never pixels, and are only for
  rendering. Never derive one from the other. Location is frozen once created.
  `x`/`y` are fractions of the view's **canonical drawing** (`patients/foot_map.py`):
  four drawings, one per view and foot, the other foot is the mirror image
  (`MIRRORED`). The click is un-mirrored on capture and the marker re-mirrored
  on render (`{% foot_point %}`); labels are never mirrored. Keep that rule in
  `foot_map.py` only — the template and the JS read it from there.
- **A lesion is a series, not a datum.** `LesionObservation` holds what was seen
  on each visit (measurements in mm as separate numeric fields — comparing them
  over time is the whole point) and `LesionAttachment` holds that day's photo.
  The visit must belong to the lesion's episode; `lesion`/`visit` are frozen.
  `lesion.evolution()` returns the series oldest-first, explicitly.
- **Clinical photos live in a private bucket, never in `MEDIA_URL`.** The
  `clinical_media` storage (Cloudflare R2, `default_acl=None`,
  `querystring_auth=True`) is separate from public media. Store the **object key
  only, never a URL** — signed URLs are generated per request and expire. Keys
  are UUIDs (`clinical/files.py`), never patient-derived names. Uploads are
  validated by **content** (size → byte signature → Pillow decode), allow-list
  JPEG/PNG/WebP, with a tighter size limit for non-professional sources; this
  happens in `save()`, so every intake path goes through it. An attachment is
  frozen once uploaded, and soft-deleting it keeps the bucket object. Consent
  signatures live in the same private bucket under their own key prefix, with
  the same rules. So does the patient's profile photo (`Patient.photo`,
  `patients/photos.py`, prefix `patient-photos/`): cropped to a 512 px square
  JPEG without metadata, served only via `patients:photo` (AccessLog; private
  browser cache of 240 s, below the 300 s signature, because avatars repaint in
  live lists — URLs carry `?v=<updated_at>`), rendered by
  `patients/_avatar.html` (directory, patient file, chat list and thread),
  excluded from the API — but, unlike clinical photos, replaceable and removable
  (the old object is deleted on commit).
- **Serving any clinical file goes through `signed_url_for(document, user)`**,
  which checks permission and signs in the same function — there is no
  sign-without-checking path. It works for anything exposing `.file` and
  `.patient` (lesion photos, consent signatures). `GET
  /clinico/adjuntos/<public_id>/` and `GET
  /clinico/consentimientos/<public_id>/firma/` share one base view
  (`ProtectedFileRedirectView`), log an `AccessLog` `download_attachment` and
  redirect; the agent is denied explicitly.
- **A performed procedure freezes the catalogue, it does not read it.**
  `PerformedProcedure` copies `frozen_service_name` and `frozen_price` from the
  `Service` on its first `save()` and never re-reads the catalogue — a later
  price rise must not rewrite what last year's procedures cost. The FK to
  `Service` is provenance only (`DO_NOTHING`, `db_constraint=False`, so retiring
  a service neither cascades nor emits an unaudited bulk `UPDATE`). The frozen
  fields, the visit and the service are immutable afterwards; the treated zone is
  coded, never free text.
- **Several services in one visit, each with its own price.** The procedure form (from the appointment
  and from the patient file) takes the first service plus up to 5 extra lines (`extra_lines_formset`,
  prefix `extra`, `MAX_EXTRA_PROCEDURE_LINES`). Each line is its own `PerformedProcedure` with its own
  frozen price: a typed «Importe cobrado» wins over the catalogue even for a fixed-price service, empty
  copies the catalogue, and a variable-price service always needs one (per line). Lines share episode,
  visit and date, and `record_procedures()` saves them in one transaction. The appointment itself still
  has a single `service` (scheduling); multi-service *appointments* are not built.
- **Visit list and detail pages (`clinical:visit-list`, `visit-detail`, `procedure-detail`).** Read-only,
  session-only, all three log `AccessLog` (detail pages in the patient's name; a 404 logs nothing) and are
  scoped to the user's clinic by `visits_for()` / `procedures_for()` (soft-deleted episode/history/visit/
  procedure → 404). The list takes the same filters as the procedure list (current month by default,
  professional, patient, name; `clinical/visit_list.py`); the per-visit note/procedure counts and total are
  **subqueries**, because a `Count`/`Sum` over both child joins at once would multiply the amount. Of a note
  the visit page shows one line (`preview_for`) and its status, never the full text. The procedure page shows
  `frozen_*` only, never the catalogue, and has no edit/delete (a recorded amount is corrected by voiding
  the procedure and recording another). Reached from the sidebar («Visitas»), the history tab, the global
  procedure list and the patient's procedures tab. **«Nueva visita» from the list** is two steps like «Nuevo
  procedimiento»: `clinical:visit-new` (patient picker, shares `ProcedurePatientPickerView` through class
  attributes) → `patients:visit-new` (`VisitStartForm`: open episode or new one with its reason, professional,
  date; the new episode and the visit are saved in one transaction; «Guardar y escribir la nota» goes on to the note).
- **Alerts derive from the anamnesis by `Question.code`, never by text or
  order.** Rules live as data in `clinical/rules.py`; `evaluate_snapshot()` is
  pure (no DB) and `clinical/derivation.py` does the DB work, triggered by an
  explicit call in `QuestionnaireResponse.record()` — not a signal — so the
  panel, the patient form and the n8n path all go through it. The engine must
  never touch `source='manual'` alerts, and corrections deactivate, never
  delete.
- **Nothing is physically deleted.** Every model uses `SoftDeleteModel`; deletion
  is logical and cascades manually (`delete()` overrides). `Addendum` is
  append-only. A `ClinicalAlert` is never deleted either — `deactivate()` sets
  `is_active=False` and keeps the row, so "what was known back then" stays
  answerable.
- **Global procedure list (`clinical:procedure-list`).** All procedures of the
  clinic with filters (period — current month by default —, patient, professional,
  service, billed/unbilled) and totals. It reads clinical data, so it logs
  `AccessLog` (list, or search with `q`), unlike the appointment list. It shows
  and sums `frozen_*`, never the catalogue. The same screen and the dashboard
  warn of **completed appointments with a patient file and no procedure** in the
  last 90 days (`appointments.filters.completed_without_procedure`): work done
  that was never recorded, hence never billed.
- **Course of care in the panel** (`patients/history_views.py`, tab «Historia»).
  Episode → visit → SOAP note (draft → signed) → addendum, all session views.
  The note keeps the SOAP model but is shown as Motivo de consulta / Exploración
  (4 optional subfields) / Diagnóstico / Tratamiento y plan (2 subfields), SOAP letter
  as a small tag, plus an Antecedentes block only on the patient's first note
  (`clinical/soap.py`; `objective`/`plan` are legacy free text, kept; new fields enter
  the signature hash only when non-empty so old seals still verify). Rules: only a user with `professional_profile` signs, in
  their own name; **no view accepts a signed note** (edit/discard/sign again are
  refused); the author of a draft lives in `ChangeLog` (`ClinicalNote` only stores
  `signed_by`); a closed episode takes no new visits or notes; every GET logs
  `AccessLog`, and episode/visit/note are looked up *inside the URL's patient*.
  `appointments:visit-open` opens a visit from an appointment (reuses
  `visit_for_appointment`). See `clinical/README.md`.
- **Manual clinical alerts** (`patients/alert_views.py`, tab «Alertas»): create/edit
  (manual only; the type is frozen)/deactivate/reactivate from the panel, no delete
  route; no duplicate active alert of the same type; `other` is no longer offered by hand
  (the derivation engine can still raise it, old ones stay editable);
  the derivation engine still never touches `source='manual'`.
- **Signing a consent in the panel** (`patients:consent-sign`): current published
  version only, the shown version travels in the form (a republish mid-reading
  rejects the signature), the canvas PNG is decoded, checked for ink and rewritten
  server-side (`clinical/signature.py`), and the write goes through
  `SignedConsent.sign()`. Templates/versions are still managed in the admin.
- **Patient form by link (`/ficha/<token>/`, `clinical/intake.py`).** The only
  clinical-layer route **without a session**: the patient fills the current
  anamnesis and/or signs a consent from their phone, with a link the clinic sends
  by WhatsApp (`PatientFormLink`, issued from the «Documentos» tab,
  `patients:form-link-create`; only for a patient **with a file**). Rules — see
  `clinical/README.md` («Ficha desde el móvil del paciente») for the RGPD review:
  the token is **never stored** (SHA-256 only, shown once), expires (48 h), is
  single-use and revocable; a GET never consumes it and the page shows **nothing
  of the history**; every dead link gives the same 404, unknown tokens are
  throttled per IP; if the file has a birth date it is asked again (5 failures lock
  the link); under 16 the representative's name and relationship are mandatory and
  stored with the signature (`SignedConsent.signer_*`, immutable). Writes go
  through `QuestionnaireResponse.record(source=patient_web)` and
  `SignedConsent.sign()`, atomically in `complete_link()`. The audit actor is the
  link itself (`origin='public'`, `patient_actor`). **The page loads nothing from
  third parties** (own `static/css/intake.css` + `js/intake.js`, strict CSP, no
  `unsafe-inline`): never make `templates/intake/` extend `base.html` or include
  `_head_theme.html` (Google Fonts / CDNs would leak the patient's IP). The privacy
  notice (`_privacy_notice.html`) is a starting draft for the clinic's lawyer; bump
  `PRIVACY_NOTICE_VERSION` when it changes. With the 24 h window
  open the link goes as free text; closed (or never wrote) it goes with the clinic's «envío de cuestionario»
  template (`Purpose.FORM_SHARE`, `agent.outreach.send_form_template()`, a paid send, respects
  `whatsapp_messages_enabled`); with no template marked it is handed over to copy.
- **Off-limits to the n8n token.** This layer has **no REST API** on purpose, so
  the agent's `Api-Key` cannot reach clinical data. `Visit` links *to*
  `Appointment`, never the reverse. The HTTP surface is session-only: the
  attachment views above, the panel views of the two bullets before, and the
  public patient-form page (token-gated, see above). **Any new endpoint over this
  layer must instrument `AccessLog` and stay denied to the agent.**
- **Retention is not fixed in code.** `CLINICAL_RETENTION_YEARS` is a setting with
  a conservative default; there is no automatic purge (pending autonomic law).

### WhatsApp attachments (`agent.ChatAttachment`)

A photo a patient sends (a cut, a nail, a wound) is health data. It follows the
clinical-photo rules, plus a few of its own — see `agent/files.py` and
`agent/media.py`:

- **Same private bucket** (`clinical_media`), own prefix `chat-media/`, UUID key,
  object key stored, never a URL.
- **Validated by content and rewritten without metadata.** Images go through
  `validate_clinical_image(external=True)` and are then re-encoded from pixels
  (EXIF/GPS, XMP, PNG text all dropped; EXIF orientation applied first; ICC,
  transparency and animated frames kept). Audio: allow-list Ogg (Opus/Vorbis)
  and MP3 by byte signature. Size and checksum describe the *stored* file.
- **Irreplaceable.** One attachment per message (`OneToOne`), `save()` of an
  existing row and `delete()` raise, and a PostgreSQL trigger blocks any
  `UPDATE` (`agent/migrations/0009`). `DELETE` only happens through the cascade
  of a deleted conversation or the retention purge (below, voice notes only); the
  bucket object is kept on a cascade and deleted on a purge.
- **Intake:** `POST /api/agent/messages/<id>/media/` (multipart `file`), agent
  `Api-Key` only, inbound image/audio messages only, 201/400/409. n8n downloads
  the binary from Meta in the `WA-Media-Ingest` sub-workflow, which **saves no
  executions** so the photo never stays in n8n.
- **Serving:** `GET /chats/adjuntos/<message_id>/` — staff session of the thread's
  **clinic** (not the patient: people without a file yet must be visible),
  agent denied, `AccessLog` per view, redirect to a signed URL that lives
  `CHAT_MEDIA_URL_EXPIRE` seconds (300) and makes the bucket answer
  `Cache-Control: no-store`. The redirect carries `no-store` and
  `Referrer-Policy: no-referrer`.
- **Never shown by surprise.** The thread renders a blurred placeholder with no
  image data ("Toca para ver"); the photo is only requested when opened in the
  viewer, so each `AccessLog` is a real view. Audio uses `preload="none"`.

**Outbound (staff → patient).** The composer can attach an image (JPEG/PNG ≤ 5 MB,
caption allowed) or an audio file (MP3/Ogg ≤ 16 MB, no text). `agent.services.send_staff_media()`
goes straight to the Cloud API like staff text (no n8n): message + `ChatAttachment` are created in one
transaction (an invalid file leaves nothing), the **stored** bytes are uploaded to Meta
(`whatsapp.upload_media` → `send_media`), and the message ends `sent`/`failed`. `attach_media()`
(the agent's intake) still refuses outbound messages. The agent is **not** told about these: nothing
touches `AgentMemory` or n8n. Delivery receipts arrive through the usual `statuses` forward.

`LesionAttachment.Source.PATIENT_WHATSAPP` already exists: promoting a chat photo
to a lesion is a planned follow-up (same bucket, keep the checksum).

### Login security (`core`)

Three layers, all in `core/` — see the module docstrings for the detail:

- **Attempt limiting** (`login_guard.py` over `throttling.py`, state in the Redis cache).
  Counted **by email and by IP** (IPv6 by /64): 5 failures per email / 20 per IP in
  15 min lock that email/IP for 15 min (`LOGIN_*` settings). The lock is checked
  **before** the password is looked at, and the locked response never validates the
  form (`is_valid()` would check the password). It counts the typed email whether or
  not it exists. Same counters guard `POST /api/auth/token/` (429) — it is another door
  to the same passwords. Failures and locks go to `AccessLog` (`LOGIN_FAILED`,
  `LOGIN_LOCKED`; a lock is logged once, bounced attempts write nothing).
- **The client IP is not the client's to choose.** `audit.context.client_ip()` takes
  `X-Forwarded-For` counted **from the right**, `TRUSTED_PROXY_COUNT` proxies deep
  (prod default 2: Traefik → nginx; dev 0 = `REMOTE_ADDR`). Taking the first entry — as
  it used to — let anyone pick their IP and dodge every per-IP limit. If the proxy chain
  changes, change that number. Counters need a shared cache: `CACHES` is Redis DB 3
  (tests use `LocMemCache`, cleared per test in `tests/conftest.py`).
- **2FA (TOTP, RFC 6238), own code on `pyotp` + `segno`.** Any authenticator app works
  (Google Authenticator included): standard SHA-1 / 6 digits / 30 s — **do not change
  them**, Google Authenticator ignores other parameters. The QR is an inline SVG made
  server-side, so the secret never reaches a third party.
  - **Optional** (decided 2026-11-17): anyone turns it on or off from «Mi cuenta →
    Seguridad», and anyone with a confirmed device always goes through it at login.
    `TWO_FACTOR_REQUIRED_FOR_ROLES` (env var, default `False`) would make it mandatory
    again for clinic admins (`is_clinic_admin`) and anyone with `professional_profile`;
    the rest of this section describes that mode where it says «roles that require it».
  - **There is never a half-open session.** After the password, `login()` is *not*
    called: the user is only «pending» in the session (`start_pending`, 10 min) and
    `login()` runs after the code is good (`complete_login`, which also sets
    `session['two_factor_verified']`). The **first-time setup also happens before
    entering** (`/login/verificacion/configurar/`). Existing users without a factor are
    forced through it at their next login.
  - **`TwoFactorEnforcementMiddleware`** logs out any session of a user who needs 2FA
    and lacks the verified mark (sessions older than the rollout, `force_login`,
    a role just promoted); `/api/` gets a 403 JSON. `ClinicScopedConsumer` applies the
    same rule to WebSockets. `/admin/login/` redirects to our login (it was a door with
    neither limit nor 2FA). Tests turn the requirement off
    (`TWO_FACTOR_REQUIRED_FOR_ROLES = False` in `test.py`); `tests/core/test_two_factor.py`
    turns it back on.
  - **The secret is encrypted** (Fernet, `TWO_FACTOR_ENCRYPTION_KEY`: comma-separated keys,
    first encrypts, all decrypt, so it can be rotated; empty = derived from `SECRET_KEY`,
    fine but rotating `SECRET_KEY` would then break it — **set it in Coolify**). A code
    works once (`last_used_step`, row-locked). `TOTPDevice` is born unconfirmed (QR
    shown) and only counts once a first code is verified.
  - **Recovery codes**: 10, stored as HMAC, shown once, marked used (never deleted).
  - Changing the factor from inside (regenerate codes, change phone, disable) asks for
    **password + code** again and shares the attempt lock. Roles that require it cannot
    disable it. An admin can reset a colleague (`core:two-factor-reset`, button on the
    professional's edit page): it deletes the factor **and closes that user's sessions**
    (useful too if someone enrolled their own device on an account whose owner had not
    yet). An admin cannot reset themselves.
  - Every change goes to `AccessLog` (`TWO_FACTOR_CHANGE`) and both models are in the
    audit registry (`secret` and the hashes `sensitive`, `last_used_step` excluded: it
    changes on every login). Delete device/codes one by one, never `queryset.delete()`.
  - The pages (`registration/two_factor_*.html`) share the glass shell of the login, load
    nothing from the panel and send `Referrer-Policy: same-origin` — **never
    `no-referrer`**: the browser then sends `Origin: null` on the form POST and CSRF
    rejects it (found by testing in a real browser).
  - Known limit: the very first enrolment is protected by the password alone — whoever
    knows the password of an account that has not enrolled yet could enrol *their*
    phone. The admin reset closes that hole after the fact; there is no out-of-band step.
  - Known limit: DRF `Token` tokens (`/api/auth/token/`, already issued ones included)
    are a separate credential and do **not** go through 2FA.

### Multi-tenancy

All domain models reference `clinic_id`. Staff queries are automatically filtered by `user.clinic`. Superusers see all clinics. This isolation is enforced in DRF viewset `get_queryset()` methods.

### Custom user model

`core.User` extends `AbstractUser` with email as the login field (`username` is set equal to email). Users have a `clinic` FK and a `role` field (`ADMIN`/`STAFF`). Set `AUTH_USER_MODEL = 'core.User'` is already configured.

### URLs

Two conventions, on purpose:

- **Web panel (session, HTML) → Spanish.** Only exceptions: `/login/` and
  `/logout/`. Always link with `{% url %}` / `reverse()` by `name` (names stay in
  English), never with literal paths.
- **API, admin, WebSockets, healthz → English**, untouched: `/api/…`
  (router, `@action`s, `api/public/appointments/<token>/<action>/`),
  `/admin/`, `/ws/…`, `/healthz/`. They are the contract with n8n and the
  links already sent to patients; renaming them breaks both.

Panel map (namespace in brackets):

| Prefix | Routes |
|---|---|
| `/` (`core`) | `buscar/`, `login/` (+ `login/verificacion/`, `login/verificacion/configurar/`: 2FA, no session yet), `logout/`, `cuenta/` (datos de acceso + datos profesionales en una pestaña y un formulario; `perfil/` redirige, `horario/`, `personalizacion/`, `notificaciones/`, `contrasena/`, `seguridad/` + `activar/`, `codigos/`, `cambiar-dispositivo/`, `desactivar/`, `restablecer/<user_id>/`), `clinica/` (`editar/`, `integraciones/` → redirect to `/agente/`), `panel/citas/<uuid>/` (`gestionar/`, `accion/`, `resumen/`) |
| `/citas/` (`appointments`) | `crear/`, `listado/`, `cierres/` (+ `<id>/eliminar/`; admins), `<uuid>/editar/`, `<uuid>/procedimiento/`, `<uuid>/visita/`, `mi-perfil/` (redirect) |
| `/profesionales/` (`professionals`) | `crear/`, `<pk>/editar/` — top-level, views live in `appointments` (`appointments/professional_urls.py`) |
| `/pacientes/` (`patients`) | `crear/`, `<id>/` + tabs `historia/` (+ `episodios/…`, `visitas/…` incl. `visitas/nueva/`, `notas/…`), `documentos/` (anamnesis + consentimientos in one tab; the old `anamnesis/` and `consentimientos/` routes return the same tab), `alertas/` (+ `nueva/`, `<id>/editar|desactivar|reactivar/`), `lesiones/`, `consentimientos/firmar/`, `enviar-ficha/`, `enlaces-ficha/<id>/anular/`, `procedimientos/`, `editar/`, `foto/` |
| `/servicios/` (`services`) | `crear/`, `<pk>/editar/`, `<pk>/eliminar/` |
| `/conocimiento/` (`knowledge`) | `crear/`, `<uuid>/editar/`, `<uuid>/eliminar/` |
| `/chats/` (`agent`) | `agente/`, `lista/`, `nueva/`, `adjuntos/<uuid>/`, `<uuid>/` (`mensajes/`, `enviar/`, `plantilla/`, `plantillas-no/`, `escribiendo/`, `modo/`) |
| `/agente/` (`agent_settings`, admins only) | test chat at the root («Chat»), `probar/enviar/`, `personalidad/`, `plantillas/` (+ `nueva/`, `sincronizar/`, `<pk>/` with `enviar/`, `duplicar/`, `eliminar/`), `configuracion/` (Meta credentials + webhook, two forms told apart by a hidden `form` field) — views in `agent/settings_views.py` and `agent/template_views.py` |
| `/notificaciones/` (`notifications`) | `` (listado), `contador/`, `recientes/`, `leer-todas/`, `preferencias/` (redirige a `cuenta/notificaciones/`), `push/suscribir/`, `push/baja/`, `<id>/abrir|leer|descartar/`; además `/sw.js` y `/manifest.webmanifest` en la raíz |
| `/facturacion/` (`billing`) | `nueva/`, `pendientes/`, `<pk>/` (`emitir/`, `anular/`, `rectificar/`, `cobrar/`, `cobros/<id>/devolver/`, `procedimientos/`, `lineas/` (+ `<id>/quitar/`), `emisor/`, `eliminar/`), `datos-fiscales/` (+ `nuevo/`, `<id>/`, `<id>/por-defecto/`; admins), `productos/` (+ `nuevo/`, `<id>/`, `<id>/eliminar/`), `<pk>/pdf/`, `<pk>/enviar/`, `<pk>/enlaces/<id>/anular/`, `desde-visita/<id>/`, `desde-cita/<uuid>/`, `libro/` (+ `csv/`) |
| `/factura/` (`invoice_public`, **public, no session**) | `<token>/` (página con el botón de descarga), `<token>/pdf/` — `billing/public_views.py` |
| `/compras/` (`purchases`) | `` (bandeja: por revisar / confirmados / todos; `?uninvoiced=1` albaranes sin factura), `subir/`, `<id>/` (revisión), `<id>/archivo/`, `<id>/releer/`, `<id>/reabrir/`, `<id>/eliminar/`, `pedidos/` (+ `nuevo/`, `<id>/`, `<id>/editar/`, `<id>/imprimir/`, `<id>/enviado|recibido|reabrir|cancelar|eliminar/`), `libro/` (+ `csv/`; `?year=&part=T1…T4|1…12|`), `proveedores/` (+ `nuevo/`, `<id>/editar/`, `<id>/eliminar/`) |
| `/exportaciones/` (`exports`, admins only) | `` (historial), `paciente/<id>/crear/` (POST), `clinica/crear/` (contraseña + 2FA), `<uuid>/descargar/` |
| `/clinico/` (`clinical`) | `procedimientos/` (listado global) + `nuevo/`, `<id>/` (detalle), `visitas/` (listado global) + `nueva/` (elegir paciente) + `<id>/` (detalle), `adjuntos/<uuid>/`, `consentimientos/<uuid>/firma/` |
| `/ficha/` (`intake`, **public, no session**) | `<token>/` (the patient's form), `gracias/` — views in `clinical/public_views.py` |

### Base fiscal de las facturas a pacientes (`billing`, preparada para Verifactu)

Todo lo que una factura española tiene que llevar, y el registro encadenado que pide Verifactu (sin enviarlo
aún). Reglas:

- **Emisor fiscal (`FiscalIssuer`)**: nombre fiscal, NIF y domicilio; por defecto uno por clínica, creado con los
  datos de la clínica (`default_for`). Puede haber más (un autónomo que factura con su NIF): se elige en el
  borrador. **Sin nombre, NIF, dirección, CP y población no se emite** (`FiscalDataMissing`). «Facturación → Datos
  fiscales», solo admins.
- **Series por emisor (`InvoiceSeries` + `SeriesCounter`)**: ordinaria (`F`) y rectificativas (`R`),
  `{prefijo}-{año}-{00001}`, prefijos únicos por clínica (el segundo emisor toma `F2`/`R2` o los que elija). El
  prefijo de una serie que ya numeró no se cambia. La migración `0007` pasó el contador de `InvoiceSequence` a la
  serie `F`: la numeración siguió sin saltos (`InvoiceSequence` queda como historia).
- **IVA por línea (`billing/taxes.py`)**: los precios son **finales, IVA incluido**; base y cuota se sacan al emitir
  (`split_gross`, la cuota por diferencia: base + cuota = importe). Servicios: `vat_rate`/`vat_exemption`, por defecto
  exento E1 (art. 20.Uno.3º LIVA, asistencia sanitaria); se leen **al emitir** y la factura los congela. `Product`
  (catálogo de venta) e `InvoiceItem` (producto o concepto libre en un borrador). Tipo 0 exige exención; con tipo,
  sin exención. Los tipos de los productos los decide el asesor de la clínica.
- **Al emitir** se congelan además: tipo (`F1` completa si el paciente tiene NIF/NIE/pasaporte; `F2` simplificada si
  no, **solo hasta 400 €** — si no, `RecipientDataRequired`), copia del emisor y del destinatario, desglose por tipo
  (`tax_breakdown`), `base_total`/`vat_total` y la fecha de operación si difiere. Las facturas anteriores a la base
  fiscal (tipo vacío) se leen como estaban.
- **Corregir: rectificativa, no anular-y-reemitir.** `rectify(reason)` emite una `R4` (o `R5` si la original era
  simplificada) por diferencias, con las líneas en negativo, número de la serie `R` y `rectifies` a la original, que
  sigue emitida y queda rectificada (no se cobra ni se debe; en métricas suman cero). Libera los procedimientos.
  `void()` queda para lo que **no debió emitirse** (deja registro de anulación). Ninguna de las dos con dinero
  cobrado: antes se devuelve.
- **Devoluciones (`Refund`, `Payment.refund()`)**: numeradas `D-AAAA-NNNNN`, congeladas, nunca más de lo que entró con
  ese cobro. Cobrado = cobros − devoluciones (también en `with_collection()`). Rectificar y devolver son de admins.
- **Registro encadenado (`InvoiceRecord`, `billing/verifactu.py`)**: cada emisión (alta) y anulación añade un registro
  con la huella SHA-256 del anterior del mismo emisor, con la cadena de campos de la especificación de la AEAT. Solo
  inserción: `save()`/`delete()` y trigger de PostgreSQL (`0007`). `verify_chain()` la comprueba (se ve en Datos
  fiscales). **No se envía a la AEAT**: antes de activarlo hay que contrastar la huella con los ejemplos oficiales,
  añadir el QR, el registro de eventos y la declaración responsable del fabricante.
- **Facturar en un clic (B):** «Facturar (n)» en la visita (`clinical:visit-detail`) y en la cita
  (`dashboard/appointment_manage.html`) crea un borrador con los procedimientos aún sin facturar de esa visita / de
  las visitas de esa cita (`billing/delivery_views.py`). El **detalle del procedimiento** (`clinical:procedure-detail`)
  tiene su bloque «Facturación»: sin facturar → «Facturar este procedimiento» (`billing:invoice-from-procedure`),
  «Facturar toda la visita (n)» o «Añadir a este borrador» (borradores del paciente); en un borrador → ir a él o
  quitarlo; emitida → número, estado de cobro, factura y PDF. Añadir/quitar vuelven a la página de origen con `next`
  validado (`_safe_next`). Enseña también los demás procedimientos de la visita con su estado.
- **PDF (`billing/pdf.py`, WeasyPrint):** sale de lo congelado (`lines`, desglose, copias de emisor y destinatario;
  las facturas anteriores a la base fiscal usan los datos de la clínica). Borrador = marca «BORRADOR — sin
  validez». Plantilla autocontenida y `URLFetcher` solo `data:`, como `exports/pdf.py`. Cada PDF deja `AccessLog`
  (`print`). **QR de Verifactu apagado** (`VERIFACTU_QR_ENABLED=False`): `verifactu.qr_url()` usa
  `ValidarQRNoVerifactu`; encenderlo solo cuando se envíen los registros y tras comprobar la URL vigente.
- **Enlace del paciente (`billing/share.py`, `InvoiceShareLink`, `/factura/<token>/`):** las reglas del enlace de la
  ficha. Token solo como SHA-256 (el claro se enseña una vez), caduca (`INVOICE_LINK_TTL_DAYS`, 14), anulable,
  crear otro anula los vivos de esa factura; solo facturas emitidas (una anulada deja de abrir). La página pública
  reutiliza `intake/base.html` y la CSP de `clinical/public_views.py`: nada de terceros, enseña clínica, número,
  fecha e importe; los servicios solo en el PDF, cuya descarga deja `AccessLog` y cuenta `downloads`. Todo enlace
  muerto da la misma página; tokens desconocidos limitados por IP. Con la ventana de WhatsApp abierta se envía desde
  el hilo (`send_staff_message`); el texto lleva nombre de pila, clínica y número, **nunca servicios ni importe**
  (pasa por Meta). Si no, se copia.
- **Libro de facturas emitidas (`billing/ledger.py`):** emitidas y rectificativas por fecha de expedición, una fila
  por tipo de IVA, anuladas a cero (sin huecos en la numeración); CSV como el de recibidas. «Libros registro» en el
  menú (`section='ledgers'`) con pestañas Emitidas / Recibidas.
- **Pendiente:** envío a la AEAT (Verifactu real), email (no hay SMTP en prod).

### Exportación de datos (`exports`)

La copia de la ficha que pide un paciente (RGPD arts. 15 y 20, Ley 41/2002 art. 18) y el traspaso de toda
la clínica (cambio de software, cierre). Un ZIP con `datos/<entidad>.jsonl`, `adjuntos/`, `manifest.json` (SHA-256 de
todo), un `LEEME.txt` y `verificar_firmas.py` (comprueba el paquete y los sellos de las notas sin la aplicación).
La ficha de un paciente lleva además `paciente.pdf` (WeasyPrint). Detalle y reglas en `exports/README.md`. Lo
imprescindible:

- **Solo panel, solo administradores, sin API REST.** El agente (`Api-Key`) no llega. Pedir y descargar dejan
  `AccessLog` (`EXPORT`). Exportar **la clínica entera** pide contraseña + código 2FA (`core/reauth.py`, mismo
  bloqueo que el login) y **exige 2FA activo**; esa página manda `Referrer-Policy: same-origin`, nunca `no-referrer`.
- **El contenido se decide en `exports/schema.py`**: lista explícita de campos por entidad, más los excluidos con su
  motivo. `tests/exports/test_schema_guard.py` falla si un modelo exportado gana un campo sin decidir. **Si añades un
  campo a un modelo exportado, decide ahí si sale** (y si es un secreto, que no).
- **Lee con `all_objects` (también lo borrado) y filtra por `patient_id`/`clinic_id`**, no por `patient.<relación>`.
  Exporta lo congelado (`frozen_*`, `text_copy`, `snapshot`, `lines`), nunca lo recalculado.
- **El hash de las notas firmadas se calcula también en `exports/assets/verificar_firmas.py`**: si cambia el JSON
  canónico de `clinical/hashing.py`, hay que cambiar el script (un test exige que den lo mismo).
- **El ZIP vive en el bucket privado** (`exports/<2>/<uuid>.zip`, solo la clave en la base) `EXPORT_RETENTION_DAYS` (7)
  días; después se borra el objeto y la fila queda `expired`. Una sola exportación activa por paciente y por clínica
  (constraint parcial).
- **El PDF no sale a la red** (plantilla autocontenida, `URLFetcher` solo `data:`); si falla, la exportación falla.
  La imagen necesita `libpango` y una fuente (están en el `Dockerfile`); los tests de PDF requieren WeasyPrint.
- **Pendiente**: CSV, FHIR, importador y nombre amigable del fichero al descargar.

### Compras y lectura automática (`purchases`)

Facturas, abonos, tickets y albaranes que la clínica recibe de sus proveedores. Se suben (PDF o foto, varios a la
vez), Claude los lee y quedan **por revisar** con el archivo al lado. Reglas:

- **El OCR propone, una persona confirma.** Estados `uploaded → processing → review → confirmed` (`failed` si no se
  pudo leer: se relee o se rellena a mano). No hay autoaprobación. Confirmado no se edita: se reabre (`ChangeLog`).
  Solo factura, abono y ticket cuentan como gasto (`EXPENSE_KINDS`); el albarán y el presupuesto se guardan sin sumar.
- **Motor traído de facturia** (`purchases/extraction/`, mismo diseño: `Extractor` genérico, `messages.parse` con
  salida estructurada, prompt de sistema cacheado). **Haiku 5.5 lee; Sonnet 5.5 entra de respaldo** si Haiku falla o
  rechaza, si la confianza baja de `EXTRACTION_FALLBACK_CONFIDENCE` o si la validación encuentra errores que otro
  modelo podría leer mejor (`model_fixable`: total que no cuadra, dígito de control del NIF…). Los errores pasajeros
  (429, timeout, caída) no van a Sonnet: la tarea `extract_purchase_document` reintenta (1, 2, 4, 8, 16 min) y luego
  deja `failed`. Si se corrige algo del motor que también aplique a facturia, llevarlo allí.
- **Validación determinista** (`purchases/validation.py`), la misma sobre lo leído y sobre lo que guarda la persona:
  cuadre base + IVA + recargo − retención = total, cuota de cada tipo, tipos habituales, fechas, NIF del proveedor
  (dígito de control, `purchases/tax_id.py`), que el emisor no sea la propia clínica (`Clinic.nif`) y duplicados
  (mismo NIF + número en la clínica bloquea la confirmación; mismo archivo, por SHA-256, bloquea la subida).
- **El archivo, como los clínicos:** bucket privado (`clinical_media`), prefijo `purchase-docs/`, clave UUID (el nombre
  original no se guarda: «albaran_maria_garcia.pdf» es un dato personal), solo la clave en la base, servido por
  `purchases:document-file` con URL firmada, `no-store`, `no-referrer` y `AccessLog`. Tipo por contenido; las fotos se
  guardan **sin metadatos** (GPS, teléfono). Sin HEIC (el navegador del iPhone ya sube JPEG).
- **Privacidad.** No es capa clínica, pero un albarán de ortopedia puede llevar el nombre del paciente, y el documento
  viaja a Anthropic. El prompt prohíbe copiar datos de pacientes a otros campos; `lines`, `notes` y `extraction_notes`
  van como `sensitive` en la auditoría; `ExtractionRun` no guarda contenido ni respuesta, solo metadatos. Anthropic
  debe figurar como encargado del tratamiento de la clínica.
- **Acceso:** cualquier usuario con clínica (staff y admins); otra clínica es 404; sin API REST, el agente no llega.
  En la barra lateral, «Facturación» es un grupo desplegable (como «Configuración») con Facturas, Productos, Datos
  fiscales (admins), Compras, Pedidos, Proveedores y Libros registro; cada uno tiene su `section` (`billing`, `purchases`, `purchase_orders`,
  `suppliers`, `ledgers`; y `products`, `fiscal`).
- **Sin `ANTHROPIC_API_KEY`** todo funciona salvo la lectura: el documento queda `failed` y se rellena a mano.
- **Coste:** `ExtractionRun.cost_usd` (estimado con `purchases/extraction/pricing.py`) por clínica, en el admin. Haiku
  cobra más por encima de 100K tokens de entrada: por eso `EXTRACTION_MAX_PAGES` (20).
- **Pedidos y enlaces (`purchases/orders.py`).** `PurchaseOrder` (+ `PurchaseOrderLine`, número `PED-AAAA-NNNN` por
  clínica): borrador (se edita) → enviado → recibido en parte → recibido, o cancelado. **El servidor no envía nada**
  (no hay SMTP en prod): «Imprimir / PDF» es una página suelta sin terceros y «Escribir al proveedor» un `mailto:`
  con el pedido redactado (sin precios); después se marca como enviado. Un albarán (o una factura sin albarán) apunta
  a su pedido (`order`); una factura cubre albaranes (`invoice` del albarán, uno por factura). El OCR lee el pedido
  y los albaranes que cita el documento (`order_reference`, `referenced_delivery_notes`, prompt `ac-v2`) y la revisión
  los propone marcados; **los aplica la persona** al guardar o confirmar. Se comparan con `reference_key()` (sin
  «Albarán nº», «Su pedido», separadores ni el prefijo `PED`; nunca coincidencias parciales). Solo se ofrecen pedidos
  en curso y albaranes sin facturar **del mismo proveedor**. Confirmar un albarán pasa el pedido a «recibido en parte»
  o, con «pedido completo», a «recibido». Aviso si los albaranes de una factura no suman su base. Borrar un documento
  suelta sus enlaces; los cambios de enlace van con `save()` uno a uno (auditados).
- **Recepción por líneas (C3).** En la revisión de un albarán con pedido (el guardado o el que cita), una tabla
  «Qué llega con este albarán»: una cantidad por línea del pedido, propuesta con las líneas leídas (parecido de
  descripción, `suggest_received`) o, si no se leyó ninguna, lo pendiente. Se guarda en `ReceivedLine` pero **solo
  cuenta con el albarán confirmado**; reabrirlo lo descuenta. El estado del pedido se recalcula solo
  (`refresh_order_status`): todo recibido → `received`; algo, o un albarán confirmado sin cantidades → `partial`.
  «Dar el pedido por recibido aunque falte algo» (o el botón «Recibido completo») marca `received_manually`, que se
  respeta. El pedido enseña pedido / recibido / pendiente por línea.
- **Líneas editables.** En la revisión, las líneas del documento son un formset sin modelo (`lines`, guardado en
  `PurchaseDocument.lines`; `tax_rate` y `page` viajan ocultos). Son de consulta: el gasto son los importes de cabecera.
- **Libro registro de facturas recibidas (`purchases/ledger.py`, «Libro de compras»).** Por trimestre, mes o año:
  solo documentos **confirmados** que son gasto (factura, abono, ticket), por fecha de expedición. Una fila por
  factura y tipo de IVA (art. 64 RIVA); el desglose leído solo se usa si cuadra con los totales confirmados, si no
  una fila con los totales; la retención y el total solo en la primera fila. CSV para Excel en español (`;`, coma
  decimal, BOM) y sin inyección de fórmulas (`'` delante de `= + - @`). Avisa de lo del periodo sin confirmar.
- **Pendiente:** ZIP de los archivos del trimestre para la gestoría, XLSX, pagos parciales a proveedores.

### Agent personality (`agent.AgentProfile`)

One per clinic (`AgentProfile.for_clinic()` returns an unsaved default when
missing, so a clinic without one keeps the old tone). It only changes *style*:
name, tone, tú/usted, emojis (all coded choices), a welcome text for new
contacts and capped free `style_notes`. The prompt block is written in Django
(`agent/persona.py`, pure) and served ready-made at `GET /api/agent/profile/`
(clinic `Api-Key` only; the clinic comes from the key). n8n
(`WA-Inbound-Orchestrator`) calls it on every execution — both the
WhatsApp and the panel-test path — in the `Cargar Perfil Agente` node, and pastes
`persona_prompt` at the top of the system message; on failure it falls back to
the default tone. The fixed rules come *after* the block and it says it cannot
override them. Free text is flattened to one quoted line, so it cannot open a
new prompt section. Audited via `audit.registry`.

**AI and privacy notice (fixed, not configurable).** `build_persona_prompt()` always
adds an «AVISO OBLIGATORIO DE IA Y PRIVACIDAD»: in the first message of a conversation
(`ES PRIMER MENSAJE=true`, new or known patient) the agent says it is an AI assistant of
the clinic, that messages are stored and voice notes transcribed — **with no link**. For a
new contact with a `welcome_message`, that first message **opens with the welcome copied
verbatim**, then the AI notice, then the answer. **«Primer mensaje» = primero de cada conversación, no del hilo**: `record_message` (`agent/services.py`), al llegar un mensaje del paciente con la ventana de 24 h cerrada (escribe de cero o contesta a una plantilla), borra `last_response`/`last_message` de `session_data`, y n8n (`is_first_message = !last_response`) vuelve a dar bienvenida + aviso. No se crea otra `ConversationSession` (sigue una por clínica+teléfono). `Clinic.privacy_policy_url` is given only
if the patient asks about privacy/their data (empty = it is told not to invent one). The n8n
prompt (`Agente IA Clinica`) carries the matching exceptions to its «don't mention the
transcription / that you record the conversation» rules and asks for the notice in the
first-message instructions: keep both in step.

**Services.** The block also tells the agent never to list the service catalogue on its own
initiative — not in the greeting/first message, not when someone asks for an appointment or
general info (ask which service they want or the reason in their own words, without interpreting it); the full list only on
explicit request or when the question cannot be answered without it. The welcome + AI notice
must not repeat each other (one short sentence after the welcome). The n8n rules come after and
win: `Agente IA Clinica` repeats the same rule in its `list_services` entry and in
«INSTRUCCIONES PARA PRIMER MENSAJE» — keep them in step.

**Clinical limits (fixed, not configurable).** `build_persona_prompt()` always adds `CLINICAL_BOUNDARY_LINE`
(after `SERVICES_LINE`, before `style_notes`, so nothing the clinic writes can undo it): the agent is a
management tool, never diagnoses, assesses, recommends or adjusts treatment, and sends clinical questions to the
professional; on an apparent emergency it points to 112 / calling the clinic, warns the team with the `pedir_humano`
tool (see «Petición de atención humana») and promises nothing about who will answer or when. 112 is the only number it
may give. `HUMAN_HANDOFF_LINE` (right after it, also fixed) tells it to use that tool when the patient asks for a person.
Tests: `tests/agent/test_persona_limites_clinicos.py`. The n8n prompt must stay in step (new rules win).

### Petición de atención humana (`agent/handoff.py`)

El paciente dice «quiero hablar con un profesional / con la Dra. X», o el mensaje parece una urgencia: el hilo pasa a
**modo humano** y llega un aviso al panel. Un único punto de entrada, `POST /api/agent/sessions/handoff/` (solo `Api-Key`
de clínica; cuerpo `phone`, `reason` = `requested_human` | `urgent`, `professional_name` opcional), que n8n llama desde la
herramienta `pedir_humano` del agente y, como red de seguridad, desde una detección determinista (regex) del
orquestador. El `phone` lo fija n8n con el del remitente real, no el LLM. Reglas:

- **Todo en una transacción y idempotente** (`request_human_handoff`, fila bloqueada): pausa el agente (`agent_paused`,
  la pausa explícita; solo el staff la quita), guarda `handoff_reason`/`handoff_requested_at`/`handoff_professional` en
  `ConversationSession` y avisa. Una segunda petición sin atender no vuelve a avisar, salvo que suba de gravedad.
  Los campos `handoff_*` son de solo lectura en la API: n8n no los escribe.
- **A quién avisa:** si el paciente nombró a alguien y `resolve_professional()` lo reconoce **sin ambigüedad** (activo,
  de la clínica, sin tildes ni tratamiento, todas las palabras presentes), solo a esa persona (`only_user`). Nombre
  desconocido o ambiguo, o sin nombre → todo el personal: nunca se adivina a quién.
- **Privacidad:** categoría `Kind.HANDOFF_REQUESTED`. El push es genérico («Un paciente necesita hablar contigo»); una urgencia lo
  lleva más llamativo, **«🚨 Aviso urgente»** (`notifications.inbox.URGENT_TEXT`: prioridad, no un dato de salud; en el móvil
  no desaparece solo, vibra y va con `Urgency: high`; en el panel, fila y aviso en rojo); el
  nombre, el profesional pedido y el motivo («Posible urgencia: …») van solo en `detail`, que no sale del panel. Ampliar el
  push es una decisión de privacidad.
- **Se ve el porqué:** etiqueta «Urgencia» / «Pide persona» en la lista de chats y banner en la cabecera del hilo
  (motivo, a quién pidió, hace cuánto, si ya se escaló). `broadcast_session` lleva `handoff_reason`.
- **No vuelve sola al agente.** Si pasa el plazo sin atender (`HANDOFF_ESCALATION_MINUTES`: urgencia 10, petición 30),
  `escalate_unanswered_handoffs` (Celery beat, cada 5 min) avisa **una vez** a todo el personal. Atender = escribir en
  el hilo (`record_message`, mensaje `staff`) o devolverlo al agente (interruptor del panel o PATCH `agent_paused=false`);
  ambos llaman a `clear_handoff_fields()`, que además marca como leídos los avisos. Abrir el hilo no cuenta.
- **Fuera de horario (`agent/attention.py`).** `next_attention_start()` calcula cuándo atiende alguien (horario
  semanal de `ProfessionalSchedule` en la zona de la clínica, menos `ProfessionalTimeOff`: vacaciones, festivos,
  bajas; 14 días de horizonte; sin horarios cargados = «en horario», no se inventa nada). Al pedirla se guardan
  `handoff_attend_from` (cuándo hay alguien: **el plazo de escalada y el mensaje al paciente cuentan desde ahí**,
  no desde que entró) y `handoff_remind_at` (cuándo recordárselo a quien debe atenderla: el profesional pedido o
  todo el personal; vacío si ya está en horario). El aviso del momento sale igualmente; a primera hora llega un
  segundo, «Recordatorio: …» (`send_deferred_reminders`). Si el profesional pedido no está pero hay otro de
  guardia, la escalada a todo el personal cuenta desde que abre cualquiera.
- **Mensaje fijo al paciente (`PATIENT_NOTICES`, `send_patient_notices`).** Pasado `HANDOFF_PATIENT_MESSAGE_MINUTES`
  (urgencia 20, petición 60: después de la escalada a todo el personal, que es la primera red) desde que hay alguien y sin atender, **con la ventana de 24 h abierta**, el sistema le
  dice una vez (`handoff_patient_notified_at`): en una urgencia, que sigue avisando al equipo y que si es una
  emergencia llame al 112; en una petición, que su mensaje sigue pendiente y el equipo está avisado. Tú/usted según
  la personalidad; ni servicios, ni importes, ni teléfonos, ni promesas de cuándo. En una petición de persona solo si
  nadie ha leído el hilo (`unread_count`); la urgencia lo lleva siempre. Va como `sender=agent` con
  `raw={'handoff_notice': True}` (`services.send_system_text`): uno de `staff` daría la petición por atendida. No cuenta
  como aviso de IA (`ai_notice_given` lo excluye). Un fallo de envío deja el mensaje `failed` y no se reintenta.
  Todo lo periódico lo hace `process_pending_handoffs` (la tarea de Celery cada 5 min).
- **El aviso no se puede silenciar.** `notifications.inbox.ESSENTIAL` (`handoff_requested`) ignora las preferencias
  del panel y del push, y la pantalla de preferencias la enseña bloqueada. Seguir el hilo pendiente: las peticiones
  van **arriba de la bandeja** (urgencias primero, la que más espera antes) y el contador rojo «esperando a una
  persona» está en la barra lateral y en la cabecera de la bandeja (`clinic_handoff_total`, vivo con el socket:
  los avisos llevan `handoff_pending`).
- Sigue pendiente: un segundo nivel de escalada y un canal que no sea el panel (WhatsApp al móvil de guardia, o email
  cuando haya SMTP).
- Hilos de prueba (`is_test`) no avisan. Tests: `tests/agent/test_handoff.py`.
- **En n8n (`WA-Inbound-Orchestrator`, no vive en este repo):** (1) tool `pedir_humano` (`toolHttpRequest`, conectada a
  `Agente IA Clinica`): el `phone` lo pone el nodo con el del remitente real; el modelo solo da `reason` y
  `professional_name`. (2) Red de seguridad determinista entre `Restaurar Contexto Mensaje` y `Es Mensaje Texto?`:
  `¿Es Urgencia?` y `¿Pide Hablar con Persona?` (IF con regex) → `Pedir Atención Humana (Urgencia|Petición)` →
  `Restaurar Contexto Atención Humana` (un HTTP deja `$json` con la respuesta de la API: hay que restaurar el contexto).
  La regex de urgencia es **conservadora a propósito** («cita urgente» o «servicio de urgencias» no deben pausar al
  agente); el resto lo valora el LLM. El `professional_name` se extrae del texto tras «hablar con»: Django solo lo
  resuelve si reconoce a una persona sin ambigüedad. No pasa por el chat de pruebas del panel. (3) El prompt del agente
  lleva el bloque `ATENCION HUMANA` y el de URGENCIAS apunta a la tool; si el regex ya avisó, el contexto trae
  `handoff_requested` y el agente no vuelve a llamarla. Esta instancia de n8n rechaza el nodo Switch 3.5 con operador
  regex (error «reading 'execute'»): se usan IF 2.3 encadenados.

### WhatsApp templates (`agent.WhatsAppTemplate`)

Outside the 24 h window WhatsApp only allows approved templates. The tab
`/agente/plantillas/` lists, creates and edits them (admins only) and shows the
state Meta gave each one: `draft` → `pending` → `approved` / `rejected` (also
`paused`, `disabled`). Rules:

- **The local state mirrors Meta's.** Only `wa_templates.submit_template()` and
  `sync_templates()` move it; the panel never marks a template approved by hand.
- **Editable only as `draft` or `rejected`.** Fixing a rejected one sends it back to
  `draft`, and resubmitting it *updates* the same template in Meta (`meta_template_id`)
  instead of creating a duplicate name. Once Meta knows it, `name`/`language` are
  frozen (they are its identity there). Anything else is read-only: «Duplicar» makes
  a new draft.
- **Only unsent drafts can be deleted** (`is_deletable`); the rest also live in Meta.
- **Text rules are validated before sending** (`WhatsAppTemplateForm`): variables
  `{{1}}…{{n}}` consecutive, not at the start or end, none in header/footer, one example
  per variable. Components supported: text header, body, footer. Templates imported by
  sync with buttons/media/other categories get `has_unsupported_components` and are
  read-only, so resubmitting never silently drops them.
- **Needs `Clinic.whatsapp_business_account_id`** (the WABA, not the Phone Number ID),
  saved in the «Configuración» tab and digits-only because it goes into the Graph URL.
  Without it the tab still lets staff draft templates.
- Registered in the audit trail. No REST API, nothing n8n can reach.

**Three uses started by staff (not automatic; the Plantillas tab lists them apart, «Mensajes que envía el equipo»):** `form_share`
(«Envío de cuestionario», the patient-form link; its map must include `form_link`, see the patient form above), `invoice_share`
(«Envío de factura») and `conversation_start` («Inicio de conversación»), marked in the same «Usar como…» flow and with
the same switch (no template marked = that send does not exist; the panel says so). Their variable data are a closed
list per use in `agent/template_fields.py` (patient/clinic name, clinic phone/address; invoice number, link, link
expiry): never service, amount or clinical data (the message goes through Meta; the personal link already did in free
text). The logic lives in `agent/outreach.py`: `start_conversation(patient)` (button «Iniciar conversación» in the
patient file, `patients:start-conversation`, only when the patient never wrote; creates the thread, links the patient,
sends as `staff`) and `send_invoice_template()` (the invoice «Enviar por WhatsApp (plantilla)» button, only when the
window is closed or there is no thread; with the window open the free text still goes). A missing datum sends
nothing. Both are paid sends. Tests: `tests/agent/test_outreach_templates.py`.

**Iniciar conversación con quien nunca ha escrito (`agent/conversation_starts.py`).** Con o sin ficha: misma plantilla
(`conversation_start`) y **mismo cupo**. «Nueva conversación» en Chats (`/chats/nueva/`, staff y admins) pide nombre,
teléfono, origen (`ConversationStart.CONTACT_ORIGINS`: ya hablaba, llamó, dejó sus datos; **sin «otro» a propósito**) y
confirmar que acepta. No es para captación: ni importación de listas ni envío masivo. Reglas:

- **Cupo por clínica**: `Clinic.conversation_start_monthly_limit` (100) y `_daily_limit` (25), en la zona de la clínica; solo
  se cambian en el admin de Django. El diario protege los recordatorios: Meta limita los destinatarios cada 24 h.
  Se reserva con la clínica bloqueada (`deliver_start`). Lo `failed` no cuenta. Recordatorios, avisos,
  factura y cuestionario **no** gastan cupo.
- **El selector de plantillas del chat no lo esquiva**: si la persona nunca ha escrito (`last_interaction` vacío),
  `send_thread_template()` va contra el cupo. Si ya escribió, es seguir un hilo y no cuenta.
- **Una por persona** cada 90 días mientras no conteste (`RETRY_AFTER`).
- **Teléfono de un paciente → su ficha y sus preferencias**; archivado, nada; si ya había escrito se abre su hilo sin gastar.
  Un contacto sin ficha no crea paciente: solo `ConversationSession.contact_name`.
- **Baja**: un «NO» que conteste a esa plantilla (`is_opt_out_reply`: lo último del hilo tiene que ser ella; un «no» a un
  recordatorio no lo es) o el botón del chat. Con ficha, `whatsapp_messages_enabled`; sin ella,
  `ConversationSession.templates_opted_out_at`, que pasa a la ficha al vincularla. Mirar siempre `session.templates_opted_out`.
- `ConversationStart` (contador y justificante) está auditado, se exporta y caduca con la purga del hilo. Nombre y baja del
  contacto van fuera de la API del agente. Tests: `tests/agent/test_conversation_starts.py`.
- **Coexistence** (mismo número en la app de WhatsApp Business y en la API) no está construido. Al hacerlo: lo escrito
  desde la app llega por otro webhook (`smb_message_echoes`) y el historial importado no abre la ventana de 24 h, así que
  no debe rellenar `last_interaction` como si fuera un mensaje nuevo; decidir entonces si ese historial exime del cupo.

**A qué contesta el paciente (`agent/replies.py`).** Las plantillas las manda Django y el agente de n8n no las tiene en su
memoria, así que un «sí» suelto no le dice nada. `GET /api/agent/sessions/should-reply/` devuelve `reply_to`: `kind`
(`reminder_24h` | `conversation_start` | vacío), `direct` (contesta a la plantilla misma), `answer` (`yes`/`no` solo si es
inequívoco), `appointments` (varias = preguntar cuál) y `opted_out`. Reglas:

- **SÍ exacto justo detrás de UN recordatorio** → `record_message` lo confirma (`confirm_from_reply`), también con el agente
  en pausa. «Vale», un 👍 o dos recordatorios seguidos no se adivinan: los aclara el agente.
- **NO a un recordatorio nunca cancela solo**: el agente pregunta si cancela o cambia de día, y el personal recibe el aviso
  `Kind.REMINDER_DECLINED` por si no vuelve a contestar. **NO a un inicio de
  conversación** → baja, y no se le insiste.
- La cita sale del recordatorio (`raw.appointment_id`), no de buscar por teléfono: valen las citas sin ficha, las de un
  familiar y las reagendadas; una movida o cancelada después ya no.
- Mensajes seguidos en menos de un minuto («sí», «gracias») cuentan como una respuesta: manda el primero.
- **n8n** (`Preparar Contexto Agente`) convierte `reply_to` en `reply_instructions`, que va en el prompt; si `should-reply` falla
  usa `Verificar Reminder Pendiente` solo como contexto. Una reacción o un botón llegan como texto. Tests:
  `tests/agent/test_replies.py`.

**Sending one to a patient.** With the 24 h window closed (`can_send_free_text` false)
the composer swaps the text box for a template picker (`_composer.html` +
`static/js/chat_template_picker.js`); with it open there is no picker, since a template
is a paid send. `POST /chats/<id>/plantilla/` → `agent.services.send_staff_template()`,
which goes straight to the Cloud API like staff text (no n8n, the agent is not told),
records a `ChatMessage` of type `template` (body = header + filled body + footer, `raw` =
template name/language/values) and ends `sent`/`failed`. Only `is_sendable` templates
(`approved`, no unsupported components) of the thread's own clinic, one non-empty value
per variable (flattened to one line: Meta refuses newlines in variables). Only body
parameters are supported. A session must already exist for the picker; starting a
conversation with a patient who never wrote is the `conversation_start` use above.

### REST API

DRF `ModelViewSet` + `DefaultRouter` at `/api/`. Custom permissions:
- `IsClinicAdminOrReadOnly` — write restricted to clinic admins
- `IsStaffOrAdmin` — staff and above

Filtering via `DjangoFilterBackend`, `SearchFilter`, `OrderingFilter`.

### Front-end theming (light/dark)

Tailwind runs from the Play CDN — there is no build step and no CSS file. The
whole design system lives in `templates/partials/_head_theme.html`, included by
the four root templates (`base.html`, `registration/login.html`, `404.html`,
`500.html`). **Never duplicate `tailwind.config` anywhere else.**

Dark mode is *not* done with a `dark:` variant on every element. It uses a
**semantic palette over CSS variables**: a card is `bg-surface`, not
`bg-white dark:bg-slate-800`. Switching theme reassigns the variables under
`.dark` and the markup is untouched.

When writing new markup, use the tokens, never `slate-*` / `white` directly:

| Purpose | Tokens |
|---|---|
| Backgrounds | `canvas` (page), `surface`, `surface-raised`, `muted`, `muted-strong` |
| Borders | `line`, `line-strong` |
| Text | `content`, `content-muted`, `content-subtle`, `content-faint` |
| Brand | `brand-fg` (text/icons), `brand-soft`, `brand-soft-strong`, `brand-line` |
| Accent | `accent-fg` (text/icons), `accent-soft`, `accent-line` |
| States | `danger`, `success`, `warning`, `info` — each with `-soft` and `-line` |

Exceptions that stay literal: `text-white` on brand-coloured buttons, the
`bg-slate-900/50` modal overlays, and the white backdrop behind clinic logos
(transparent PNGs would vanish in dark mode). Status classes rendered from
Python (`appointments/templatetags/appointment_extras.py`, form widgets in
`appointments/forms.py`) must use tokens too.

**Palette (lila / azul), independent of the mode.** `data-palette="azul"` on `<html>` (absent = lila, the
default), stored in `localStorage` under `ac-palette`, chosen in «Mi cuenta → Personalización»
(`window.acPalette.set()`). It reassigns the `brand-*`, `accent-*` and `tertiary-*` scales, the gradients
(`--brand-gradient`, `--login-gradient`) and the neutrals, with one block for light and another for dark: a
mode-dependent variable set in the first must be repeated in the second. In azul the accent is lila, for
one-off touches only. Never write a brand colour as a literal hex in a template. The patient form
(`intake.css`), the PWA manifest and service colours do not follow the palette.

The theme is stored in `localStorage` under `ac-theme`, defaults to the OS
preference, and is toggled by `partials/_theme_toggle.html` (included once per
sidebar) or set to light/dark/system in «Mi cuenta → Personalización» (`[data-theme-set]`; system = no
stored key). Its state lives in `window.acTheme`, wired up with a delegated click
listener, so the partial can be included any number of times.

### Personalización (`core:account-personalization`)

Tab of «Mi cuenta» for every user, two independent cards. **Tema** (mode, palette) is browser-only
(`localStorage`: the login page needs it before there is a user). **Barra superior** is stored per user in
`core.PanelPreference` (no row = defaults, `for_user()`): greeting (by time of day, «Hola», own text, none; with or
without the first name), date format and what the profile block shows (photo/name/profession, or hidden). The
lazy context processor `core.context_processors.topbar` hands `_topbar.html` the finished texts. Interface taste, so
neither audited nor exported. The profile text only shows where it fits (`md`, and from `xl`); «Solo nombre» falls back
to the photo elsewhere. «Mi cuenta» is `max-w-6xl`; from `xl` every tab lays its blocks out in columns.

### Chat themes (per conversation, browser-only)

Each thread has its own look (by default the app palette, stored key `lila`, labelled «Como la app»; azul, verde, naranja, rosa, grafito),
picked from the palette button in the thread header. It is **purely visual and
personal**: stored in `localStorage` under `ac-chat-theme:<session id>`, never in
the database (so it is not shared between staff or devices, and needs no audit).
The colours live in `_head_theme.html` as `[data-chat-theme="…"]` rules that set
`--chat-bg`, `--chat-agent` and `--chat-staff` (outgoing bubbles: agent / staff,
always white text, tones 600–900 for contrast; the bubble tail uses the same
variable). Bubbles use `.chat-bubble-agent` / `.chat-bubble-staff`, never a literal
colour or an inline `--bubble-tail`. An inline script in `chat_inbox.html` applies the
saved theme before first paint; `chatThemePicker` (`chat_inbox.js`) changes it. The
agent test chat (`agent/settings/test.html`) is not themed.

### Notificaciones del panel (`notifications`)

Avisos al personal de lo que ocurre solo: citas que el agente deja pendientes/reagendadas/canceladas
(o que cancela el paciente), chats y mensajes nuevos, mensajes no entregados, ficha completada por el
paciente y plantillas de WhatsApp revisadas por Meta (solo admins). Un único punto de entrada,
`notifications.inbox.notify(clinic, kind, url=…, object_id=…)`:

- **Una fila por usuario** (`Notification`) para los usuarios activos de la clínica, filtrada por
  `NotificationPreference` (`in_app`/`push` por categoría; sin fila = activo). Sale con
  `transaction.on_commit` y un fallo nunca tumba la petición que lo origina. Mientras haya una sin leer del
  mismo `kind`+`object_id` (p. ej. el mismo chat) se **agrupa** (`count`) en vez de apilar otra.
- **Push genérico, panel con nombre.** `title`/`body` (`inbox.TEXTS`) son genéricos y son lo único que viaja en el
  push (Google/Apple): ni nombre, ni teléfono, ni texto de mensajes. El nombre va en `Notification.detail`
  («María ha cancelado su cita por el agente», «Ficha completada por Javier mediante enlace»), que solo se
  pinta en el panel (lista, campana, toast). **Nunca el contenido de un mensaje**, y **ampliar el push es una
  decisión de privacidad**. No están en `audit.registry` (no son datos clínicos; la retención de 30 días limita
  los nombres guardados) y se permite el bulk (`update`/`delete`).
- **Enganches** (imports locales, `notifications` depende de las demás apps): `appointments.services.notify_staff`
  desde `create_appointment` (`source=AGENT`), `reschedule_appointment` y `cancel_appointment` (actor
  AGENT/PATIENT; STAFF y SYSTEM no), y el PATCH `status` del agente en `AppointmentSerializer.update`;
  `agent.services.record_message` (solo entrantes, no `is_test`; `chat_new` si la sesión se acaba de crear,
  marca `session.just_created`) y `apply_delivery_status` (→ failed); `clinical.intake.complete_link`;
  `agent.wa_templates.sync_templates` (→ approved/rejected). `agent.handoff` (`handoff_requested`: el paciente pide una persona o parece urgente; solo a la persona pedida si se la reconoce, y escalado a todos si nadie atiende, ver «Petición de atención humana»).
- **Tiempo real:** `NotificationConsumer` (`ws/notifications/`, mismo patrón por clínica) solo avisa «hay algo»;
  `static/js/notifications.js` pide `GET /notificaciones/contador/` (filtrado por `request.user`), pinta la
  campana (`[data-notif-unread]`) y lanza un toast con `window.acToast(msg, type, {href, sticky})`. Sondeo
  de 30 s si el socket falla.
- **Vistas** (`/notificaciones/`, namespace `notifications`): listado, `recientes/` (desplegable de la
  campana), `contador/`, `leer-todas/`, `<id>/abrir|leer|descartar/`; las preferencias son la pestaña «Mi cuenta → Notificaciones»
  (`core:account-notifications`, lógica en `notifications/preferences.py`; + alta/baja de
  dispositivo). Cada usuario solo toca las suyas.
- **Web Push + PWA:** `pywebpush`, claves `VAPID_PUBLIC_KEY`/`VAPID_PRIVATE_KEY`/`VAPID_CLAIMS_EMAIL`
  (sin claves = push desactivado, el in-app sigue; generar con `vapid --gen`, ponerlas en Coolify web y celery).
  `/sw.js` y `/manifest.webmanifest` son **vistas de Django** (el SW debe colgar de la raíz, con
  `Service-Worker-Allowed: /` y sin caché; el código vive en `static/js/sw.js`). La suscripción solo acepta
  endpoints `https://`; un 404/410 del servicio de push la borra. En iPhone exige iOS 16.4+ y «Añadir a
  pantalla de inicio».
- **Instalar como app:** `static/js/notifications.js` guarda `beforeinstallprompt` (`window.acInstall`) y `partials/_install_app.html` pinta el botón «Instalar la app» en el pie de la barra lateral (escritorio y móvil), solo mientras se puede instalar (en iPhone, la indicación de «Añadir a pantalla de inicio»); desaparece al instalarla.
- **Retención:** `purge_old_notifications` (beat, 03:45): leídas > 30 días, descartadas > 7.
- Fuera de v1: «cita completada sin procedimiento» (haría falta tarea periódica) y `WorkflowError`.

### Real-time (WebSockets)

`Django Channels 4.1` + `channels-redis` + `Daphne` ASGI server. Both consumers (`AppointmentConsumer`, `agent.consumers.ChatConsumer`) extend `core.consumers.ClinicScopedConsumer`: the clinic is taken from `scope['user']`, **never from the URL**, and the group name comes from `core.realtime.clinic_group_name()` (hashed — `clinic_id` is free text). Consumers are read-only; writes stay as HTTP POSTs. Appointment changes broadcast via a `post_save` signal in `appointments/signals.py`. Chat events are emitted from the services in `agent/realtime.py` (not signals), with `transaction.on_commit`, and carry no message content — the browser fetches the rendered fragment. Every event carries the clinic's `total_unread`.

Browser side: `static/js/chat_live.js` (loaded by `base.html` for users with a clinic) keeps **one** socket per page, reconnects with exponential backoff (1 s → 30 s), treats close codes 4401/4403 as final, falls back to polling every 15 s after 3 failures, and emits `resync` to subscribers whenever events may have been missed. It keeps the sidebar unread badge (`[data-chat-unread]`) and the tab title up to date on every page. `static/js/chat_inbox.js` (Alpine `chatInbox`) fetches `GET /chats/<id>/mensajes/?after=<last id in DOM>` and `GET /chats/lista/`; dedup is by `data-message-id`. Structural changes (agent mode, clinic switch, 24 h window reopening) reload the page — never while a message is being typed.

Delivery receipts (✓ / ✓✓ / blue ✓✓ / failed): n8n forwards Meta's `statuses` to `POST /api/agent/messages/status/` → `agent.services.apply_delivery_status()`, which only moves a status **forward** (Meta does not guarantee order), fills `delivered_at`/`seen_at` once (`read_at` is the *clinic* reading an inbound message, not the patient), saves with `save()` (audited) and emits `chat_message`; the client re-renders that bubble with `?only=<id>`. The mobile menu button carries the same unread badge as the sidebar.

Human mode is enforced in n8n: on the real WhatsApp path the orchestrator calls
`GET /api/agent/sessions/should-reply/` (phone normalized like `record_message`)
after registering the message and ingesting media; if the agent must not reply
it stops there (the message stays in the panel). If it must, it first sends
Meta's typing indicator («escribiendo…», node `Mostrar Escribiendo`). While staff
types in the composer, `POST /chats/<id>/escribiendo/` →
`agent.services.signal_staff_typing()` does the same from Django (throttled to one
call per thread every 20 s, silent on failure). Both mark the patient's last
message as **read** in WhatsApp — Meta offers no typing without read.

### Background tasks (Celery)

Configured in `config/celery.py`. Beat schedule runs:
- `expire_appointment_holds` — every 10 minutes
- `send_whatsapp_reminders_24h` — every 15 minutes (see below)
- `purge_old_conversations` — every night at 03:30 (chat retention, see below)
- `purge_expired_exports` — every night at 04:00 (borra los ZIP de exportación caducados, ver «Exportación de datos»)
- `escalate_unanswered_handoffs` — every 5 minutes (peticiones de atención humana sin atender, ver «Petición de atención humana»)

Broker: Redis DB 1. Result backend: Redis DB 2. Channel layer: Redis DB 0.

**Chat retention (`agent/retention.py`, command `purge_conversations [--dry-run]`).**
`Clinic.conversation_retention_months` (24, 0 = no limit; threads without a clinic use 24)
is enforced nightly. Rules:

- **Criterion = inactivity of the thread** (`last_message_at` older than the deadline), not the
  age of each message: a thread the patient keeps writing in is never trimmed from the top.
- **Messages go, the conversation stays.** `ConversationSession` keeps phone/patient/guardian but
  loses `last_message_preview`, `unread_count`, `session_data` and `appointment_context` (they hold
  thread text; clearing `last_response` also makes the agent give the AI/privacy notice again).
  The phone's `AgentMemory` (LLM context) is deleted too.
- **Photos are out of the purge** (decided 2026-10-29): a message carrying an image `ChatAttachment`
  stays with its photo. Revisit when chat photos can be promoted to `Lesion`. **Voice notes go**,
  and their bucket object is deleted `on_commit` (the cascade of a deleted conversation still keeps
  the object; a purge must not leave the audio in R2).
- **Audited:** each message is deleted with `instance.delete()` (a `ChangeLog` per message, `body`/`raw`
  masked) — never `queryset.delete()` — plus one summary `ChangeLog` per clinic (counts, date range,
  `photos_kept`; no text). Each thread is purged in its own transaction under `select_for_update`
  and re-checked, so a patient who writes meanwhile is skipped.
- The field is in the clinic form («Configuración → Clínica»); the clinic's privacy policy should
  state the same period.

**24 h reminder by WhatsApp (`notifications/whatsapp_reminders.py`).** Django sends it, not
n8n. **Every reminder goes through Django**: the old n8n flows (`WA-Reminder-24h-Scheduler`,
`WA-Reminder-3h-Followup-Scheduler`) are gone from the instance and must not come back (the
24 h one never marked the send, so it would repeat hourly). Rules:

- **Which appointments**: `appointments.reminders.pending_reminder_queryset()`, the same
  function behind `GET /api/appointments/pending-reminders/` (accepted by the clinic, patient
  has not answered, not yet sent), narrowed to 22–24 h before so an outage of up to 2 h loses
  nothing.
- **Which template**: the one the clinic marks «Usar como recordatorio» in Agente → Plantillas
  (`WhatsAppTemplate.purpose = reminder_24h`, one per clinic and purpose). It must be approved, with its
  variables numbered consecutively. **No template marked = that clinic sends no reminders** (it
  is the on/off switch). The text should ask the patient to answer SÍ or NO.
- **What goes in each variable**: `WhatsAppTemplate.variable_map` (`{"1": "patient_first_name", …}`),
  chosen on `/agente/plantillas/<pk>/recordatorio/` from the closed list in
  `appointments/reminder_fields.py`: patient first/full name, clinic name, date, time (clinic
  timezone), professional, clinic address. **The service and any clinical data are left out on
  purpose**: the message goes through Meta, and a service name is health data. Adding a field
  there is a privacy decision. If an appointment lacks the chosen data (e.g. no professional),
  nothing is sent with an empty slot (Meta rejects it): a `failed` note with the reason is left
  in the thread and it counts as an attempt.
- **State it leaves** (other parts depend on it): `reminder_24h_sent`/`_at` on the appointment —
  the n8n orchestrator decides «this "sí" answers the reminder» with
  `reminder_24h_sent=true&reminder_responded=false&status=confirmed`, so do not stop setting it
  — and a `ChatMessage` of type `template` in the thread, sender `agent` (not `staff`: staff
  messages pause the agent, and the patient's reply would go unanswered).
- **Safety**: row lock (`select_for_update(skip_locked)`) against overlapping runs; failures
  leave a visible `failed` message and are retried every tick up to `MAX_ATTEMPTS` (3) for that
  appointment time; a rescheduled appointment resets its flags and is reminded again.
- Pending: the 3 h follow-up, to be built in Django (not in n8n); outside the window it also
  needs a template. The email tasks `dispatch_*_reminders` stay out
  of the schedule on purpose.

**Preferencias de WhatsApp por paciente.** `Patient.whatsapp_reminders_enabled` (recordatorio de 24 h y avisos
de cita) y `whatsapp_messages_enabled` (factura, cuestionario, inicio de conversación y plantillas enviadas desde el chat). Los
marca el personal en la pestaña Perfil (`patients:whatsapp-preference`, POST con el valor deseado) tras preguntar al
paciente; **activados mientras no diga que no** (decidido el 2026-12-22). Solo afectan a plantillas: el texto libre
dentro de la ventana de 24 h no cambia. Se comprueban al enviar (`reminders_opted_out()`, `send_staff_template()`,
`agent/outreach.py`), no solo en pantalla: **toda vía nueva de plantilla tiene que mirarlos**. Una cita sin ficha
respeta la ficha que tenga el teléfono que recibiría el mensaje. Auditados en `ChangeLog`, en la exportación y
**fuera de la API** (fase 2, pendiente: que el agente lo pregunte). Tests: `tests/patients/test_whatsapp_preferences.py`.

**Appointment notices by WhatsApp (`notifications/whatsapp_notices.py`).** Confirmed, changed
and cancelled, sent by Django with an approved template, one per purpose and clinic
(`WhatsAppTemplate.Purpose`: `booking_confirmed`, `booking_changed`, `booking_cancelled`; same
«Usar como…» flow and same switch as the reminder: **no template marked = that notice is off**; the
Plantillas tab lists the four automatic messages with their state). Rules:

- **Only when the clinic acts.** A patient who asked through the agent or the public link already got
  an answer. Hooks live in `appointments/services.py` (`_queue_notice`): `create_appointment` with
  `source=STAFF` (born confirmed — `source`, not `actor`, which is just a label there), `confirm_by_clinic`
  (including a move the agent made), `cancel_appointment` with `actor=STAFF` (`notify=False` silences it:
  `archive_patient` does), `reschedule_appointment` with `actor=STAFF`, and the staff `PATCH` of the
  API in `AppointmentSerializer.update`, and the panel edit screen (below). Hold expiry (`SYSTEM`) and
  patient cancellations never notify.
- **Queued, never inline.** `queue_notice()` uses `transaction.on_commit` + Celery task
  `send_appointment_notice`; if the broker is down it logs and the booking still goes through.
- **No duplicates, no stale messages.** Each event has an `event_id` kept in `ChatMessage.raw`
  (`notice_event`): a sent event is never sent again, failures are capped at `MAX_ATTEMPTS`. Before
  sending, the notice must still be true (not cancelled/moved/past since it was queued). Row lock,
  visible `failed` note in the thread and no empty variable, as in the reminder.
- **Variables:** the same closed list (`appointments/reminder_fields.py`, no service, no clinical
  data), plus `previous_date`/`previous_time` offered **only** in the change notice (`fields_for()`).
  `booked_for_other` greets and writes to the requester, like the reminder.
- **Leaves no mark on the appointment** (no flags): `reminder_24h_sent` and what n8n reads stay untouched.
- Each notice is a paid utility template: recompute WhatsApp costs in `PRICING.md` when a clinic turns them on.

**Editing and rescheduling an appointment from the panel (`appointments:update`, `/citas/<uuid>/editar/`).**
Staff and admins, live appointments only (`pending`/`confirmed`/`rescheduled`); button «Modificar o
reagendar» on the manage page. Everything goes through `services.update_appointment()`:

- Edits service, professional, date/time and notes; **never the patient** (it hangs clinical history).
  Same eligibility as creation (schedule, clinic closure, time off, overlap, service offered), no minimum notice (that
  is an online-booking rule). The row is re-read under lock, so an appointment the patient cancelled
  while the form was open is refused, not overwritten.
- **Keeps the status — it does NOT set `rescheduled`.** That mark tells the clinic what the *agent*
  did behind its back; staff moving a confirmed appointment must not send it back to «to validate».
- A time move forgets what was known about the old time (reminder flags, patient «sí», hold) through
  `_forget_what_was_known_about_the_old_time`, shared with `reschedule_appointment`.
- **Notifies the patient** (`booking_changed`, with the old time) only if the time moved, the box
  «Avisar al paciente» is ticked **and the clinic had already confirmed it** (a `pending` one has nothing
  to correct). Changing only professional/service/notes notifies nobody. The screen says beforehand
  whether the patient will be told (`notice_blocker()`: no WhatsApp, no active template, no phone, not
  confirmed) and the success message says what happened.
- The form shows HH:MM but an appointment can carry seconds: resubmitting the same minute keeps the
  exact `scheduled_at`, so saving a note is never read as a move (it would send a false change notice).
- Another clinic's appointment is a 404. Not clinical data, so no `AccessLog`; changes land in `ChangeLog`.

**Hora de fin y agenda (`appointments/views.py`, `templates/appointments/calendar.html`).**
Alta y edición del panel llevan «Hora de fin» (`end_time`, opcional → `end_at`): vacía = duración del
servicio; rellena manda aunque difiera. `update_appointment(end_at=…)`: sin fin explícito, cambiar el
servicio recalcula la duración, mover solo la hora **conserva** la duración, y no tocar ninguna no cambia
el fin. La agenda es de **media hora por fila** (`SLOT_MINUTES`, mínimo `ROW_MIN_PX` por fila; las filas
se reparten el alto de pantalla y si no caben se hace scroll), el rango se amplía con las citas fuera de
horario, y las tarjetas se colocan por porcentaje de minutos sobre una capa por día. **El color de la
tarjeta es el del servicio** (`Service.color`, hex, asignado de `SERVICE_PALETTE` al crear, editable en el
formulario del servicio); el **estado es solo el punto**. Tarjeta adaptativa: una línea, y servicio + tramo
si dura ≥ 45 min; el detalle va en el `title`.

### Antelación mínima de reserva

`Clinic.min_booking_notice_minutes` (default 120, 0 = sin mínimo). Solo rige la vía
online (`require_online_booking=True`: agente y API); el staff del panel y el admin
quedan exentos. Se aplica en tres sitios de `appointments/services.py`: el motor de
huecos (`_generate_slots(not_before=…)`, tanto el del profesional como el de la
clínica), `create_appointment()` y `validate_appointment_update()` (solo si la hora
realmente se mueve, así que confirmar/cancelar una cita cercana no se bloquea). El
error es `BookingTooSoon` (`booking_too_soon`, 400).

### Cierres de la clínica (`appointments.ClinicClosure`)

Un **cierre** dice que **nadie** atiende (festivo, puente, vacaciones, reunión de equipo, obras); una **ausencia**
(`ProfessionalTimeOff`, «Mi cuenta → Horario») dice que falta **una persona** y el resto sigue. Son cosas distintas y
conviven: no copies un cierre como una ausencia por profesional (el que se dé de alta mañana no la heredaría y habría que
deshacerlas una a una). Reglas:

- **Instantes UTC, como la ausencia**, para cubrir «el 24 entero» y «el martes de 14 a 15». Quien lo teclea habla en hora de
  la clínica; la conversión vive en `ClinicClosureForm` (fecha «Desde», «Hasta» opcional y, si hace falta, horas). **Con horas
  el cierre es de un solo día**: «del 5 al 7 de 14:00 a 15:00» es ambiguo y se rechaza en vez de adivinar. Tope de un año;
  no se admiten periodos ya pasados.
- **Bloquea al agente y al panel por igual.** Vive en `services.ineligibility_reason` (fuente única de elegibilidad, paso 6),
  así que lo respetan el alta, la edición, el PATCH de la API, el admin y la auto-asignación. El staff tampoco puede saltárselo:
  no es una vía, es la clínica la que no abre. Para encajar a alguien hay que quitar el cierre. El motor de huecos
  (`get_professional_availability`, `get_clinic_available_slots`) tampoco lo ofrece. **El contrato con n8n no cambia**
  (`works_this_day`/`available_slots`): un día cerrado sale como un día sin huecos, igual que con una ausencia; decirle al agente
  «está cerrado por festivo» pide tocar su prompt en n8n.
- **`get_clinic_available_slots` ahora resta también las ausencias**, por profesional (la clínica ofrece la unión de lo que
  ofrece cada uno): antes ofrecía horas que `create_appointment` rechazaba después.
- **No toca citas.** Crear un cierre no cancela ni mueve las que ya había dentro: la pantalla las cuenta junto a cada cierre
  (`live_appointments_between`) y la clínica decide qué hacer con cada paciente.
- **Pantalla** `appointments:closures` (`/citas/cierres/`, solo administradores, botón «Cerrar fechas» en la agenda): lista,
  alta y baja de una vez; sin edición (se quita y se vuelve a crear). El de otra clínica es 404. Auditado en `ChangeLog` (el
  borrado va con `instance.delete()`, nunca `queryset.delete()`). Va en la exportación de datos (`clinic_closures`).
- **Agenda:** el cierre se pinta rayado en ámbar («Cerrado · Festivo») y esas casillas no son pulsables; si es de día entero,
  también en la cabecera de la columna, que se mantiene visible. La **ausencia propia** se pinta en gris («Ausencia») en la
  agenda personal. **Nunca el motivo ni la nota de una ausencia**: «Baja» o «Cita médica» son datos de un compañero y la agenda
  la ve todo el personal. Las ausencias ajenas no se pintan; la vista de clínica entera casi no se alcanza (una señal da un
  perfil de profesional a todo usuario con rol y clínica, así que cada cual ve la suya).
- El panel de control (`dashboard.week_occupancy`) descuenta los cierres de las horas ofrecidas, sin contar dos veces lo que
  tape a la vez una ausencia y un cierre.
- **Ausencias: reglas de la pantalla** (`ProfessionalTimeOffForm`). Un periodo que **ya ha acabado** se rechaza («Ese periodo ya ha
  pasado»); se mira el *fin*, no el inicio, porque una baja que empezó ayer y sigue sí se registra hoy. Una fila ya guardada cuyo
  fin no se toca no se vuelve a juzgar (si no, una ausencia antigua en la lista impediría guardar el resto del horario; no se usa
  `changed_data` porque el valor inicial de estos campos es texto en hora local y siempre saldría «cambiado»). Las ausencias, como
  los cierres, **no tocan las citas que ya había dentro**: se avisa con una nota ámbar en la fila («Ya hay N citas reservadas en este
  tramo», con enlace al listado de esos días y de esa persona — `filters.list_url_between`) mientras las haya, y al guardar un
  `messages.warning` que **no se va solo** (`base.html` pinta los `warning` en ámbar y los deja hasta cerrarlos; antes salían en verde
  y a los 4,5 s). El agente ya no ofrece ni reserva dentro de una ausencia (motor de huecos y `ineligibility_reason`).
- Lo que sigue pendiente de los cierres: decirle al agente «está cerrado por festivo» (hoy un día cerrado le llega como un día
  sin huecos; pide un indicador en la respuesta de huecos y una frase en el prompt de n8n, que no vive en este repo).

### Ampliar el horario un solo día (`appointments.ProfessionalExtraHours`)

«Hoy cierro a las 21:00, no a las 20:00», o «este sábado abro»: una **ampliación** de un profesional en una fecha, de una hora a
otra, sin tocar el horario semanal. Es lo contrario de una ausencia (añade atención en vez de quitarla). Decidido el 2026-12-20
(Elena) empezar **solo para las citas que da el personal a mano**. Reglas:

- **El agente no la ve, a propósito.** `ineligibility_reason` solo suma las ampliaciones del día cuando
  `require_online_booking=False` (panel, admin, PATCH del personal); por la vía online el horario es el semanal de siempre. El
  motor de huecos (`get_professional_availability`, `get_clinic_available_slots`) **no** las lee, así que el contrato con n8n no
  cambia: un día sin horario sigue siendo `works_this_day: false` aunque tenga ampliación. **Abrirlo al agente** es cambiar esas
  dos cosas (el motor y la rama de `ineligibility_reason`), idealmente con un interruptor «también para el agente» en el modelo
  (migración pequeña) — no hace falta tocar nada más.
- **Se une al horario del día.** Una ampliación pegada a la jornada forma un solo tramo con ella (`_merge_windows`: 16–20 + 20–21
  = 16–21, así que una cita puede cruzar de una a otra); una suelta no se pega a nada. Si no hay ampliaciones ese día, los tramos
  semanales se usan tal cual (nada cambia para quien no la usa).
- **Un cierre o una ausencia siguen mandando.** La ampliación solo abre el horario: los pasos 6 (cierre), 7 (ausencia) y 8
  (solape) de `ineligibility_reason` se aplican igual.
- **Hora local, sin UTC** (`date` + `start_time`/`end_time`, como `ProfessionalSchedule`). Una fila por tramo; no se pisan dentro
  del mismo día (modelo, y el formset para las filas de un mismo envío) y no hay dos con la misma hora de inicio.
- **Dónde se edita:** la misma pantalla que las ausencias — «Mi cuenta → Horario» (cada uno lo suyo) y la edición del profesional
  (un admin, la de cualquiera) — como tercer formset de `build_schedule_formsets()` (`extra_formset`, prefijo `extra`; fila en
  `_extra_hours_row.html`). Solo se piden días de hoy a un año vista; la lista solo enseña las de hoy en adelante (las pasadas
  siguen en la base y en la auditoría). **El formset solo participa si el envío trae `extra-TOTAL_FORMS`**: un formset enlazado al
  que le falta su formulario de gestión invalida todo el guardado, y así una pantalla abierta de antes del despliegue sigue
  pudiendo guardar el horario.
- **Agenda:** la ampliación amplía el rango de la rejilla, sus casillas son pulsables (las de fuera de la jornada, en tono `info`)
  y la cabecera dice «Ampliado 20:00–21:00»; un día sin horario semanal pero con ampliación tiene columna. Solo se pintan las del
  profesional cuya agenda se ve. Un cierre sigue pintándose por encima.
- **Panel de control:** las horas ampliadas cuentan como horas ofrecidas (si no, una cita dentro de la ampliación dejaría la
  ocupación por encima del 100 %), sin contar dos veces lo que ya cubría el horario y descontando ausencias y cierres.
- **No cuenta para `agent.attention`** (cuándo atiende alguien tras pedir una persona): ese cálculo sigue mirando el horario
  semanal. Si se quisiera, habría que leerla allí.
- Auditado (`note` en `sensitive`), en el admin y en la exportación de datos (`professional_extra_hours`). `seed_demo --undo` borra
  también estas filas y los cierres (usa SQL directo: una fila colgando impediría borrar la clínica de demo).

### Citas sin ficha de paciente

Una cita puede existir antes que el paciente (primera visita desde el panel, o
reserva del agente sin onboarding). `Appointment.patient` queda vacío y la cita
lleva su contacto: `patient_name`, `patient_phone` (E.164) y `contact_email`.
Con ficha esos campos no mandan, se lee de `patient`.

- **Alta:** el panel (`AppointmentForm`, conmutador «Primera visita (sin ficha)»)
  y la API (`patient_name` + `patient_phone` obligatorios si no hay `patient`)
  pasan por `create_appointment()`, que normaliza el teléfono y, si la clínica ya
  tiene un paciente con ese número, enlaza la cita solo (`_resolve_contact`).
- **La ficha nace después:** `create_patient_from_appointment()` (acción
  `create_patient` en `core:dashboard-appointment-action`) crea o vincula sin
  duplicar, y `create_patient()` enlaza las citas huérfanas de ese teléfono
  (`link_orphan_appointments`, una a una con `save()`, solo de su clínica).
- **Barrera clínica:** sin ficha no se puede completar la cita ni registrar
  procedimientos (historia, consentimientos y facturación cuelgan del paciente).
  La capa clínica no se toca.
- **Agente:** el onboarding previo deja de ser obligatorio; `WA-Appointments-Manager`
  manda `first_name`/`last_name`/`email` como contacto en `action=create`.

### Contactos responsables (`patients.Guardian`)

Quien gestiona las citas de otros con su propio teléfono (el hijo que pide por sus
padres). `Guardian` es único por `(clinic, phone)` y se vincula a pacientes con
`PatientGuardian` (+ relación). `Guardian.patient` enlaza su propia ficha si
también es paciente. **Solo logística de citas: nunca ve datos clínicos.**
`Guardian.bookable_patients()` es la regla de a quién puede reservar: sus
vinculados y él mismo (si es paciente), sin archivados y sin nadie más.
`Patient.phone` es opcional (quien se gestiona por un contacto); el hilo de
WhatsApp resuelve primero ficha por teléfono y, si no hay, contacto
(`ConversationSession.guardian`). Un paciente archivado no admite citas nuevas
(`PatientArchived` en `create_appointment`).

**Agente.** `GET /api/agent/sessions/booking-context/?phone=` (solo `Api-Key`)
dice si el número es de un contacto con pacientes a su cargo (`ask_for_whom`) y
cuáles son (`candidates`, solo los suyos). El orquestador de n8n lo pide en el
nodo `Cargar Contexto Reserva` y, si hay que preguntar, el agente pregunta «¿para
quién?» y manda `patient_id` en los params de `tool_clinica`. Django lo hace
cumplir: `GET /api/patients/?phone=…&patient_id=…` solo devuelve la ficha si ese
número puede gestionarla, y `POST /api/appointments/` del agente exige
`requester_phone` y rechaza (400) pacientes que ese número no pueda reservar. El
`phone` de la tool lo fija n8n con el del remitente real, no el LLM.

**Cita para otra persona.** «Quiero pedir cita para mi padre»: el agente **no crea
ninguna ficha** (la ficha médica la abre solo el admin). Reserva con `action=create`
y `for_other=true` en `WA-Appointments-Manager`, que llega a `POST /api/appointments/`
como una **cita sin ficha** con `booked_for_other=true`: `patient_name` es el del
familiar, `patient_phone` el de quien la pide (el familiar puede no tener móvil),
`contact_name` quién la pide (de su ficha o contacto si la clínica ya lo conoce; si
no, el agente lo pregunta y Django devuelve 400 `contact_name`) y
`contact_relationship` lo que ES quien escribe respecto al paciente (su padre →
`child`; su hijo → `parent`), deducido de `patient_is` en `B - Preparar Datos Cita`.
**Ese teléfono no identifica al paciente**, así que una cita `booked_for_other` nunca
se enlaza por teléfono: lo respetan `_resolve_contact`, `link_patient_by_contact` y
`link_orphan_appointments`. Cuando el admin pulsa «Crear ficha»,
`create_patient_from_appointment()` crea la ficha **sin teléfono** y deja a quien
pidió la cita como su contacto responsable (`add_guardian`), con lo que la próxima vez
el agente le preguntará «¿para quién?». Límite conocido: esas citas sin ficha no salen
en `list_upcoming` ni se pueden cancelar/mover desde el agente (esas acciones buscan
por ficha); el prompt le dice que lo gestiona la clínica.

### Token-based public actions

`Appointment` has a UUID `confirmation_token` field. Patients can confirm or cancel without authentication:
- `POST /api/public/appointments/<uuid:token>/confirm/`
- `POST /api/public/appointments/<uuid:token>/cancel/`

### Environment variables

Required in `.env`:
```
SECRET_KEY=
POSTGRES_DB=clinic
POSTGRES_USER=clinic
POSTGRES_PASSWORD=clinic
POSTGRES_HOST=db        # Docker service name
POSTGRES_PORT=5432
REDIS_URL=redis://redis:6379/0
CELERY_BROKER_URL=redis://redis:6379/1
CELERY_RESULT_BACKEND=redis://redis:6379/2
```

Login security (all optional; defaults in `base.py`/`prod.py`):
```
TRUSTED_PROXY_COUNT=2          # proxies in front of Django (prod default 2: Traefik → nginx)
TWO_FACTOR_REQUIRED_FOR_ROLES=False  # True = 2FA mandatory for admins and professionals
TWO_FACTOR_ENCRYPTION_KEY=     # Fernet key(s), comma-separated; set it in prod (see above)
TWO_FACTOR_ISSUER=Auto Clinic  # name shown in the authenticator app
VAPID_PUBLIC_KEY=              # Web Push (notifications); empty = push off
VAPID_PRIVATE_KEY=
VAPID_CLAIMS_EMAIL=            # generic service mailbox, not a person's
CACHE_REDIS_URL=               # default: REDIS_URL on DB 3
EXPORT_RETENTION_DAYS=7        # días que un ZIP de exportación se conserva en el bucket
ANTHROPIC_API_KEY=             # lectura automática de compras; vacío = se rellenan a mano (web y celery)
EXTRACTION_MODEL=claude-haiku-5-5
EXTRACTION_FALLBACK_MODEL=claude-sonnet-5-5
EXTRACTION_FALLBACK_CONFIDENCE=0.80
EXTRACTION_MAX_PAGES=20
PURCHASE_UPLOAD_MAX_MB=15
INVOICE_LINK_TTL_DAYS=14       # días que vive el enlace de factura para el paciente
VERIFACTU_QR_ENABLED=False     # QR de cotejo en el PDF; encender solo con envío real a la AEAT
```

Clinical photo storage (Cloudflare R2, private bucket — the `clinical_media`
backend). **Required in production**: without these, lesion photos, consent
signatures, WhatsApp attachments (`ChatAttachment`) and purchase documents (`purchases`) all fail to upload:
```
R2_ACCESS_KEY_ID=
R2_SECRET_ACCESS_KEY=
R2_BUCKET_NAME=
R2_ENDPOINT_URL=https://<account-id>.r2.cloudflarestorage.com
```
Keep the bucket **private** (no public access, no custom public domain). Optional
overrides: `CLINICAL_MEDIA_URL_EXPIRE` (signed-URL seconds, default 600),
`CLINICAL_ATTACHMENT_MAX_BYTES`, `CLINICAL_ATTACHMENT_MAX_BYTES_EXTERNAL`,
`CHAT_MEDIA_URL_EXPIRE` (WhatsApp attachments, default 300),
`CHAT_AUDIO_MAX_BYTES` (default 16 MB).

### Deploy (GitHub Actions → GHCR → Coolify)

La imagen **se construye fuera del servidor** (un build en el host provocaba picos
de RAM que podían tumbar n8n, que comparte máquina). Coolify solo hace `pull` y
reinicia. Flujo:

1. Push a la rama `prod` (se llega con `git merge main` en `prod`; `main` no
   despliega nada).
2. `.github/workflows/deploy.yml` construye tres imágenes con caché de capas y las
   sube a GHCR con los tags `:prod` y `:<sha>`: `ghcr.io/jesuslj0/auto-clinic`
   (Django; la usan `web`, `celery` y `celery-beat`),
   `ghcr.io/jesuslj0/auto-clinic-nginx` y `ghcr.io/jesuslj0/auto-clinic-backup`
   (copias de la base de datos, ver abajo).
3. El último paso llama a la API de Coolify
   (`/api/v1/deploy?uuid=…`). Coolify relee `docker-compose.prod.yml` de `prod`,
   hace `pull` (`pull_policy: always`) y recrea los contenedores.

Reglas:

- **`docker-compose.prod.yml` no tiene `build:`**: solo `image:`. Si se añade, el
  servidor volvería a construir. `docker-compose.yml` es el de desarrollo y sí
  construye.
- **El recurso de Coolify sigue siendo Docker Compose** (db, redis, nginx con
  labels de Traefik, volúmenes), no «Docker Image». Con **auto-deploy y webhook de
  git desactivados**: el workflow es el único camino de despliegue. Si se
  reactivan, cada push haría además un build en el servidor.
- **Migraciones**: van en el `command` de `web`; `celery` y `celery-beat` no las
  lanzan.
- **Variables**: los secretos reales viven en Coolify (runtime). El build no
  necesita `.env`: `collectstatic` usa el `SECRET_KEY` por defecto de `base.py`.
- **Secrets de GitHub** (*Settings → Secrets → Actions*): `COOLIFY_TOKEN` (API
  token de Coolify), `COOLIFY_URL` (sin barra final) y `COOLIFY_APP_UUID` (último
  tramo de la URL del recurso). `GITHUB_TOKEN` lo pone Actions solo.
- **Pull privado**: el servidor necesita `docker login ghcr.io` hecho como `root`
  en el host (terminal de *Servers → localhost*, no la del contenedor `coolify`)
  con un PAT classic de solo `read:packages`. **El PAT caduca**: cuando lo haga,
  Actions seguirá en verde pero el `pull` fallará con `unauthorized`. Renovar y
  repetir el `docker login`.
- **Rollback**: cada imagen lleva su `sha`. Cambiar `:prod` por `:<sha>` en los
  cinco servicios de `docker-compose.prod.yml`, push a `prod` y redesplegar.
- Los tags `:<sha>` se acumulan en GHCR; limpiarlos de vez en cuando
  (*Packages → Package settings*). En el servidor, *Force Docker Cleanup*
  de Coolify retira las capas antiguas.

### Copias de seguridad de la base de datos (`backup/`)

Servicio `backup` de `docker-compose.prod.yml`, imagen propia sobre `postgres:16-alpine`
(el `pg_dump` ha de ser de la misma versión que `db`; la imagen de Django no lo trae).
Cada noche (`BACKUP_TIME`, 02:30 Madrid): `pg_dump -Fc` → `pg_restore -l` → **cifrado con
age** → subida a Backblaze B2 (`db/AAAA/MM/`, y `monthly/` el día 1). Pasos de puesta en
marcha, restauración y límites en `backup/README.md`. Reglas:

- **Se cifra antes de salir del servidor, con clave pública.** En producción solo está
  `BACKUP_AGE_RECIPIENT` (`age1…`); la clave privada vive fuera, y sin ella las copias no
  se abren. Nunca subir un volcado sin cifrar: son datos de salud.
- **La retención la hace B2** (reglas de ciclo de vida por prefijo), no el servidor. La clave
  de B2 del servidor es solo `listBuckets,listFiles,writeFiles` (sin borrar ni leer); para
  restaurar se usa otra de lectura, en la máquina de quien restaura.
- **Archivos de R2** (fotos, firmas, adjuntos, compras): `backup/files-backup.sh`, tras el volcado, incremental
  hacia **otro bucket de B2** con su propia clave (`B2_FILES_*`), cifrado con age en tubería y sin borrar nunca;
  lo que R2 borra caduca en B2 por ciclo de vida (`chat-media/`, `patient-photos/`). Lee R2 con una clave de solo
  lectura (`R2_BACKUP_*`). Ver `backup/README.md`.
- Variables en Coolify: `B2_KEY_ID`, `B2_APPLICATION_KEY`, `B2_BUCKET`,
  `BACKUP_AGE_RECIPIENT`; opcionales `BACKUP_TIME`, `BACKUP_ON_START` (solo para la primera
  prueba) y `BACKUP_PING_URL` (healthchecks.io: avisa si la copia deja de llegar).

Fallos típicos del último paso del workflow: `401` = token, `403` = API Access
desactivada en Coolify (*Settings*, viene apagada en una instalación nueva), IP fuera de
la lista permitida o token sin permiso `deploy`, `404` = UUID, `405` = llamada con `GET`
(Coolify exige `POST`), error de conexión = `COOLIFY_URL`. `manifest unknown` en Coolify = intentó bajar la imagen
antes de que existiera; relanzar el deploy.

## Key notes

- **Tests: pytest + pytest-django**, configured in `pytest.ini`
  (`DJANGO_SETTINGS_MODULE = config.settings.test`). They live in `tests/`,
  mirroring the app layout (`tests/clinical/`, `tests/audit/`, …), with shared
  fixtures in `tests/conftest.py`. They need a reachable PostgreSQL — `.env`
  points `POSTGRES_HOST` at the Docker service, so from the host run:
  ```bash
  POSTGRES_HOST=localhost pytest              # whole suite
  POSTGRES_HOST=localhost pytest tests/clinical
  ```
- **No linting configuration** — no flake8, black, or isort setup.
- Templates are in Spanish (recent migration from English).
- Static files served by WhiteNoise in production, with **hashed names**
  (`CompressedManifestStaticFilesStorage`, set in `base.py` because the
  Dockerfile's `collectstatic` runs with the default settings — the manifest
  must be built there). Always reference static files with `{% static %}`,
  never a literal `/static/…` path. Tests use plain `StaticFilesStorage`.
