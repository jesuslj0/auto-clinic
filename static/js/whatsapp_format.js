/*
 * Formato de WhatsApp para el chat de pruebas: `window.acWhatsAppFormat(texto)` devuelve
 * HTML seguro (se escapa primero). Es el mismo criterio que el filtro `whatsapp_format` de
 * Django (agent/templatetags/agent_extras.py), que pinta el hilo real: si cambia uno,
 * cambia el otro. *negrita*, _cursiva_, ~tachado~, `código`, ```bloque``` y enlaces http(s).
 */
(() => {
    const W = '[\\p{L}\\p{N}_]';
    const TOKEN = /```([\s\S]+?)```|`([^`\n]+)`|(https?:\/\/[^\s<>"]+)/gu;
    const STYLES = [
        [new RegExp(`(?<![\\p{L}\\p{N}_*])\\*(?!\\s)(.+?)(?<!\\s)\\*(?![\\p{L}\\p{N}_*])`, 'gu'), 'strong'],
        [new RegExp(`(?<![\\p{L}\\p{N}_])_(?!\\s)(.+?)(?<!\\s)_(?![\\p{L}\\p{N}_])`, 'gu'), 'em'],
        [new RegExp(`(?<![\\p{L}\\p{N}_~])~(?!\\s)(.+?)(?<!\\s)~(?![\\p{L}\\p{N}_~])`, 'gu'), 's'],
    ];
    const URL_TRAILING = /[.,;:!?)'»]+$/;

    const escapeHtml = (s) => s
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;').replace(/'/g, '&#x27;');

    const inline = (segment) => {
        let html = escapeHtml(segment);
        for (const [pattern, tag] of STYLES) html = html.replace(pattern, `<${tag}>$1</${tag}>`);
        return html;
    };

    window.acWhatsAppFormat = (value) => {
        const text = String(value == null ? '' : value);
        let out = '';
        let position = 0;
        for (const m of text.matchAll(TOKEN)) {
            out += inline(text.slice(position, m.index));
            position = m.index + m[0].length;
            if (m[1] !== undefined) {
                out += '<span class="block whitespace-pre-wrap rounded-md bg-black/20 px-2 py-1 font-mono text-[13px]">'
                    + escapeHtml(m[1].replace(/^\n+|\n+$/g, '')) + '</span>';
            } else if (m[2] !== undefined) {
                out += '<span class="rounded bg-black/20 px-1 font-mono text-[13px]">' + escapeHtml(m[2]) + '</span>';
            } else {
                const trimmed = m[3].replace(URL_TRAILING, '');
                if (trimmed.length > 'https://'.length) {
                    out += `<a href="${escapeHtml(trimmed)}" target="_blank" rel="noopener noreferrer nofollow" class="underline break-all">${escapeHtml(trimmed)}</a>`
                        + inline(m[3].slice(trimmed.length));
                } else {
                    out += inline(m[3]);
                }
            }
        }
        return out + inline(text.slice(position));
    };
})();
