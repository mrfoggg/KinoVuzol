(() => {
  let drag;
  let suppressClickFor;

  document.addEventListener("pointerdown", (event) => {
    if (event.pointerType !== "mouse" || event.button !== 0 || drag) return;

    suppressClickFor = undefined;
    const rail = event.target.closest("[data-dashboard-rail], [data-episode-gallery-rail], [data-season-navigation-rail]");
    if (!rail || rail.scrollWidth <= rail.clientWidth) return;
    drag = { rail, pointerId: event.pointerId, x: event.clientX, left: rail.scrollLeft, started: false };
  });

  document.addEventListener("pointermove", (event) => {
    if (drag?.pointerId !== event.pointerId) return;
    const { rail } = drag;
    if (!rail.isConnected) {
      drag = undefined;
      return;
    }

    const distance = event.clientX - drag.x;
    if (!drag.started) {
      // Небольшой порог позволяет отличить обычный клик от перетаскивания.
      // A small threshold distinguishes ordinary clicks from dragging.
      if (Math.abs(distance) < 6) return;
      rail.setPointerCapture(event.pointerId);
      rail.setAttribute("data-rail-dragging", "");
      drag.started = true;
      suppressClickFor = rail;
    }
    rail.scrollLeft = drag.left - distance;
  });

  for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
    document.addEventListener(type, (event) => {
      if (drag?.pointerId !== event.pointerId) return;
      drag.rail.removeAttribute("data-rail-dragging");
      drag = undefined;
    });
  }

  document.addEventListener("click", (event) => {
    if (!event.detail || !suppressClickFor?.contains(event.target)) return;
    suppressClickFor = undefined;
    event.preventDefault();
    event.stopPropagation();
  }, true);

  document.addEventListener("dragstart", (event) => {
    if (drag?.rail.contains(event.target)) event.preventDefault();
  });
})();
