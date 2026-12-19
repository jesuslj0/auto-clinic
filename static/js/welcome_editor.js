/*
 * Editor de la presentación del agente (componente Alpine `welcomeEditor`).
 *
 * El texto se guarda tal cual y viaja a WhatsApp, que entiende su propio formato:
 * *negrita*, _cursiva_, ~tachado~. Esto solo ayuda a escribirlo (botones, emojis) y
 * enseña cómo lo verá el paciente. Lo que se guarda es siempre el texto del textarea.
 */
document.addEventListener('alpine:init', () => {
    const EMOJIS = [
        '👋', '😊', '🙂', '😉', '🙏', '👍', '✅', '❤️', '💙', '✨',
        '🦶', '👣', '🩺', '🏥', '📅', '⏰', '🕐', '📍', '📞', '📲',
        '💬', '🤖', '🔔', 'ℹ️', '⚠️', '🚨', '🌟', '😷',
    ];

    const escapeHtml = (s) => s
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

    // Como WhatsApp: la marca abre pegada a una palabra y cierra pegada a otra.
    const style = (html, mark, tag) => html.replace(
        new RegExp(`(^|[\\s(¡¿])\\${mark}([^\\s${mark}](?:[^${mark}\\n]*[^\\s${mark}])?)\\${mark}(?=$|[\\s.,;:!?)])`, 'g'),
        `$1<${tag}>$2</${tag}>`,
    );

    Alpine.data('welcomeEditor', () => ({
        text: '',
        emojis: EMOJIS,
        emojiOpen: false,

        init() {
            this.text = this.$refs.field.value;
        },

        get count() {
            return this.text.length;
        },

        // Texto → HTML seguro (se escapa primero) con el formato de WhatsApp aplicado.
        get preview() {
            let html = escapeHtml(this.text);
            html = style(html, '*', 'strong');
            html = style(html, '_', 'em');
            html = style(html, '~', 's');
            return html.replace(/\n/g, '<br>');
        },

        // Rodea la selección con la marca (o la quita si ya está rodeada). Sin selección,
        // deja la marca doble y el cursor en medio.
        wrap(mark) {
            const field = this.$refs.field;
            const { selectionStart: start, selectionEnd: end, value } = field;
            const selected = value.slice(start, end);
            if (selected.length > 1 && selected.startsWith(mark) && selected.endsWith(mark)) {
                field.setRangeText(selected.slice(1, -1), start, end, 'select');
            } else {
                field.setRangeText(mark + selected + mark, start, end, 'preserve');
                const caret = selected ? end + 2 : start + 1;
                field.setSelectionRange(selected ? start : caret, caret);
            }
            this.changed();
        },

        addEmoji(emoji) {
            const field = this.$refs.field;
            field.setRangeText(emoji, field.selectionStart, field.selectionEnd, 'end');
            this.emojiOpen = false;
            this.changed();
        },

        // Avisa a Alpine y al formulario («Cambios sin guardar») de un cambio hecho por código.
        changed() {
            const field = this.$refs.field;
            field.focus();
            field.dispatchEvent(new Event('input', { bubbles: true }));
        },
    }));
});
