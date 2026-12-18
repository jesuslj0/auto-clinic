/**
 * Estado de interfaz del mapa del pie (`patients/tabs/_lesiones.html`).
 *
 * Se carga desde `patients/detail.html`, y NO dentro del panel: el panel llega
 * por htmx, que ejecuta sus `<script>` después de que Alpine haya inicializado
 * los nodos nuevos, así que la función no existiría al evaluar el `x-data` (el
 * mapa salía vacío hasta recargar la página).
 */
window.mapaLesiones = function (config) {
    return {
        vista: config.vista,
        pie: config.pie,
        //: Modo de marcado: el siguiente clic sobre el mapa sitúa la lesión.
        captura: false,

        /**
         * ¿Se está viendo el dibujo canónico de la vista reflejado?
         *
         * La regla no se repite aquí: llega resuelta desde
         * `patients/foot_map.py` (`{vista: {pie: bool}}`). Con ella se
         * refleja el grupo del dibujo y se desrefleja el clic.
         */
        get espejo() {
            const porVista = config.espejo[this.vista] || {};
            return Boolean(porVista[this.pie]);
        },

        alternarCaptura() {
            this.captura = !this.captura;
        },

        salirDeCaptura() {
            this.captura = false;
        },

        /**
         * Convierte un clic del ratón en fracciones 0–1 del `viewBox`.
         *
         * Se usa `getScreenCTM()`, la matriz que el propio SVG expone para
         * pasar de píxeles de pantalla a sus unidades internas, y NO la
         * proporción sobre `getBoundingClientRect()`. La razón es que el
         * rectángulo del elemento y el área del dibujo no son lo mismo: con
         * `preserveAspectRatio` (el valor por defecto) el `viewBox` se
         * encaja centrado dentro del elemento y sobran bandas a los lados o
         * arriba y abajo. Dividir por el ancho del rectángulo daría un punto
         * desplazado en cuanto la caja no tuviera exactamente la proporción
         * del dibujo, y además ignoraría cualquier transformación heredada
         * (zoom, `transform` de un contenedor). La matriz lo contempla todo,
         * a cualquier tamaño de pantalla.
         *
         * Lo que se devuelve es la fracción del dibujo **canónico**: si la
         * combinación se ve reflejada, la x se refleja de vuelta
         * (`1 - x`), que es lo que guarda `Lesion.x`. Así el mismo punto
         * anatómico vale lo mismo en los dos pies, y el servidor lo vuelve
         * a reflejar al pintar el marcador (etiqueta `foot_point`).
         */
        fraccionesDelClic(evento) {
            const svg = evento.currentTarget;
            const matriz = svg.getScreenCTM();
            if (!matriz) return null;

            const caja = svg.viewBox.baseVal;
            const punto = new DOMPoint(evento.clientX, evento.clientY)
                .matrixTransform(matriz.inverse());

            // Un clic en las bandas sobrantes cae fuera del dibujo: se
            // recorta al borde en vez de descartarlo, que es lo que el
            // usuario quería decir. El servidor lo revalida igualmente.
            const recortar = (valor) => Math.min(1, Math.max(0, valor));
            const x = recortar((punto.x - caja.x) / caja.width);
            return {
                // Cuatro decimales sobre el `viewBox` es una décima de
                // unidad: más precisión de la que tiene el dedo de nadie.
                x: (this.espejo ? 1 - x : x).toFixed(4),
                y: recortar((punto.y - caja.y) / caja.height).toFixed(4),
            };
        },

        marcarPunto(evento) {
            if (!this.captura) return;
            const punto = this.fraccionesDelClic(evento);
            if (!punto) return;
            this.abrirAlta(punto);
        },

        /**
         * Pide el formulario de alta con lo que hay puesto en el mapa.
         * `punto` puede ser nulo: es la vía sin ratón, y el servidor sitúa
         * entonces la lesión en el centro de la vista.
         */
        abrirAlta(punto) {
            this.captura = false;
            const parametros = new URLSearchParams({
                vista: this.vista,
                pie: this.pie,
            });
            if (punto) {
                parametros.set('x', punto.x);
                parametros.set('y', punto.y);
            }
            htmx.ajax('GET', config.urlAlta + '?' + parametros.toString(), {
                source: this.$el,
                target: '#lesiones-region',
                swap: 'innerHTML',
            });
        },

        /**
         * Abre el detalle de una lesión ya registrada.
         *
         * Con el modo de marcado activo NO hace nada y **deja que el evento
         * siga subiendo** hasta el SVG, que lo convertirá en el punto de la
         * lesión nueva: quien está marcando no quiere abrir la de al lado.
         * Por eso la propagación se detiene aquí dentro y no con un `.stop`
         * en el atributo, que la cortaría siempre.
         *
         * Lo que se pide es la región entera (mapa + panel) y no solo el
         * panel: el marcador seleccionado se resalta y, al cerrar una
         * lesión, su color cambia en la misma respuesta. Una sola región,
         * ninguna contradicción posible.
         */
        abrirDetalle(evento, url, desdeTeclado = false) {
            if (this.captura && !desdeTeclado) return;
            this.captura = false;
            evento.stopPropagation();
            htmx.ajax('GET', url, {
                source: this.$el,
                target: '#lesiones-region',
                swap: 'innerHTML',
            });
        },
    };
};
