#!/bin/sh
# Copia incremental de los archivos del bucket privado de R2 (fotos clínicas,
# firmas, adjuntos de WhatsApp, documentos de compras) hacia Backblaze B2.
#
# Cada objeto se cifra con age ANTES de salir del servidor (clave pública, la
# misma que la copia de la base de datos) y se sube como «<clave>.age». Las claves
# de R2 son UUID inmutables, así que basta con subir las que aún no están en B2.
#
# NUNCA borra nada de B2: la clave del servidor no puede. Lo que se borra en R2
# (notas de voz tras la retención, fotos de perfil reemplazadas) caduca en B2 con
# reglas de ciclo de vida por prefijo (ver backup/README.md).
#
# Variables (obligatorias): R2_ACCESS_KEY_ID R2_SECRET_ACCESS_KEY R2_BUCKET_NAME
#   R2_ENDPOINT_URL, B2_FILES_KEY_ID B2_FILES_APPLICATION_KEY B2_FILES_BUCKET,
#   BACKUP_AGE_RECIPIENT
# Opcionales: BACKUP_FILES_EXCLUDE (por defecto «exports/**»: ZIP temporales que
#   se regeneran), BACKUP_FILES_PING_URL (healthchecks.io o similar)
set -eu

: "${R2_ACCESS_KEY_ID:?}" "${R2_SECRET_ACCESS_KEY:?}" "${R2_BUCKET_NAME:?}" "${R2_ENDPOINT_URL:?}"
: "${B2_FILES_KEY_ID:?}" "${B2_FILES_APPLICATION_KEY:?}" "${B2_FILES_BUCKET:?}"
: "${BACKUP_AGE_RECIPIENT:?}"

EXCLUDE="${BACKUP_FILES_EXCLUDE:-exports/**}"
PING="${BACKUP_FILES_PING_URL:-}"

export RCLONE_CONFIG_R2_TYPE=s3
export RCLONE_CONFIG_R2_PROVIDER=Cloudflare
export RCLONE_CONFIG_R2_ACCESS_KEY_ID="$R2_ACCESS_KEY_ID"
export RCLONE_CONFIG_R2_SECRET_ACCESS_KEY="$R2_SECRET_ACCESS_KEY"
export RCLONE_CONFIG_R2_ENDPOINT="$R2_ENDPOINT_URL"
export RCLONE_CONFIG_R2_NO_CHECK_BUCKET=true
export RCLONE_CONFIG_B2_TYPE=b2
export RCLONE_CONFIG_B2_ACCOUNT="$B2_FILES_KEY_ID"
export RCLONE_CONFIG_B2_KEY="$B2_FILES_APPLICATION_KEY"
export RCLONE_B2_NO_CHECK_BUCKET=true

log() { echo "[files] $(date -u +%FT%TZ) $*"; }

ping_url() {
    [ -n "$PING" ] || return 0
    wget -q -T 10 -O /dev/null "$PING$1" 2>/dev/null || log "no se pudo avisar a $PING$1"
}

work="$(mktemp -d)"
cleanup() {
    status=$?
    rm -rf "$work"
    if [ "$status" -ne 0 ]; then
        log "FALLO (código $status)"
        ping_url "/fail"
    fi
}
trap cleanup EXIT

ping_url "/start"

# Dos listados en ficheros (no en tuberías: un fallo de rclone debe abortar, y
# una lista vacía por error nunca debe parecer «todo copiado»).
rclone lsf -R --files-only --exclude "$EXCLUDE" "r2:${R2_BUCKET_NAME}" | sed 's/$/.age/' | sort >"$work/src"
rclone lsf -R --files-only "b2:${B2_FILES_BUCKET}" | sort >"$work/dst"
comm -23 "$work/src" "$work/dst" >"$work/todo"

total="$(wc -l <"$work/src")"
pending="$(wc -l <"$work/todo")"
log "R2: ${total} objetos; por copiar: ${pending}"

ok=0
failed=0
while IFS= read -r dest; do
    key="${dest%.age}"
    # El cifrado va en tubería: el objeto en claro nunca toca el disco.
    if rclone cat "r2:${R2_BUCKET_NAME}/${key}" \
        | age -r "$BACKUP_AGE_RECIPIENT" \
        | rclone rcat "b2:${B2_FILES_BUCKET}/${dest}" --b2-chunk-size 16M; then
        ok=$((ok + 1))
    else
        failed=$((failed + 1))
        log "no se pudo copiar ${key}"
    fi
done <"$work/todo"

log "copiados ${ok}, fallidos ${failed}"
[ "$failed" -eq 0 ]
ping_url ""
