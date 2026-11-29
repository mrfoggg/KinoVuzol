(() => {
  let drag;

  document.addEventListener("pointerdown", (event) => {
    if (drag || event.pointerType !== "mouse" || event.button !== 0) return;

    const image = event.target.closest("[data-pan-image][data-original]");
    const viewport = image?.closest("[data-image-viewport]");
    if (!viewport) return;

    event.preventDefault();
    image.setPointerCapture(event.pointerId);
    image.setAttribute("data-panning", "");
    drag = {
      image, viewport, pointerId: event.pointerId,
      x: event.clientX, y: event.clientY,
      left: viewport.scrollLeft, top: viewport.scrollTop,
    };
  });

  document.addEventListener("pointermove", (event) => {
    if (drag?.pointerId !== event.pointerId) return;

    // Двигаем область прокрутки, чтобы браузер сам ограничивал смещение краями изображения.
    // Scroll the viewport so the browser keeps the movement within the image bounds.
    drag.viewport.scrollLeft = drag.left + drag.x - event.clientX;
    drag.viewport.scrollTop = drag.top + drag.y - event.clientY;
  });

  function finishDrag() {
    const { image, pointerId } = drag;
    drag = undefined;
    image.removeAttribute("data-panning");
    if (image.hasPointerCapture(pointerId)) {
      image.releasePointerCapture(pointerId);
    }
  }

  for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
    document.addEventListener(type, (event) => {
      if (drag?.pointerId === event.pointerId) finishDrag();
    });
  }

  document.addEventListener("close", (event) => {
    if (drag && event.target.contains(drag.image)) finishDrag();
  }, true);
})();
