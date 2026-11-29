document.addEventListener("alpine:init", () => {
    Alpine.data("providerPriority", () => ({
        init() {
            this.$nextTick(() => this.syncPriority());
        },

        syncPriority() {
            const rows = Array.from(this.$refs.list.children);
            // Сохраняем полный порядок провайдеров после перетаскивания.
            // Save the full provider order after dragging.
            this.$refs.value.value = rows
                .map((row) => row.dataset.providerCode)
                .join(",");

            rows.forEach((row, index) => {
                row.querySelector('[data-direction="up"]').disabled = index === 0;
                row.querySelector('[data-direction="down"]').disabled = index === rows.length - 1;
            });
        },

        move(button, direction) {
            const row = button.closest("li");
            const neighbor = direction < 0 ? row.previousElementSibling : row.nextElementSibling;
            if (neighbor) {
                if (direction < 0) {
                    neighbor.before(row);
                } else {
                    neighbor.after(row);
                }
                this.syncPriority();
                const nextButton = button.disabled
                    ? row.querySelector("button:not(:disabled)")
                    : button;
                nextButton?.focus();
            }
        },
    }));
});
