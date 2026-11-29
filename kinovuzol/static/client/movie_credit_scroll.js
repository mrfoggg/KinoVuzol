(() => {
  let bindings;

  function setup() {
    bindings?.abort();
    const captionPopup = document.querySelector("[data-credit-caption-popup]");
    if (!captionPopup) return;
    bindings = new AbortController();
    const { signal } = bindings;
    let drag;
    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

    let activeCaption;
    let captionFrame;

    function hideCaption() {
      if (!activeCaption) return;

      cancelAnimationFrame(captionFrame);
      captionPopup.hidden = true;
      activeCaption = undefined;
    }

    function positionCaption() {
      const bounds = activeCaption.getBoundingClientRect();
      captionPopup.style.width = `${bounds.width}px`;
      const rightLimit = document.documentElement.clientWidth - bounds.width - 8;
      captionPopup.style.left = `${Math.max(8, Math.min(bounds.left, rightLimit))}px`;
      const lowerLimit = window.innerHeight - captionPopup.offsetHeight - 8;
      captionPopup.style.top = `${Math.max(8, Math.min(bounds.top, lowerLimit))}px`;
    }

    function followCaption() {
      if (!activeCaption) return;
      positionCaption();
      if (activeCaption.parentElement.getAnimations().some((animation) => animation.pending || animation.playState === "running")) {
        captionFrame = requestAnimationFrame(followCaption);
      }
    }

    function showCaption(card) {
      if (drag?.started) return;

      const caption = card.querySelector(".movie-credit-caption");
      const isTruncated = Array.from(caption.children).some((part) => (
        part.scrollHeight > part.clientHeight + 1 || part.scrollWidth > part.clientWidth + 1
      ));
      if (!caption.querySelector(".movie-credit-role") && !isTruncated) {
        hideCaption();
        return;
      }

      cancelAnimationFrame(captionFrame);
      activeCaption = caption;
      captionPopup.replaceChildren(...Array.from(caption.children, (part) => part.cloneNode(true)));
      captionPopup.hidden = false;
      positionCaption();
      captionFrame = requestAnimationFrame(followCaption);
    }

    function updateCaptionOnScroll() {
      if (!activeCaption) return;

      const card = activeCaption.parentElement;
      const rail = card.closest("[data-credit-viewport]").getBoundingClientRect();
      const bounds = activeCaption.getBoundingClientRect();
      if (
        !(card.matches(":hover") || card.contains(document.activeElement))
        || bounds.right <= rail.left || bounds.left >= rail.right
        || bounds.bottom <= 0 || bounds.top >= window.innerHeight
      ) {
        hideCaption();
        return;
      }

      // Прокрутка при увеличении карточки может сдвинуть подсказку под курсором.
      // Reposition the tooltip if scrolling shifts the hovered card during scaling.
      positionCaption();
    }

    document.addEventListener("scroll", updateCaptionOnScroll, { capture: true, passive: true, signal });
    window.addEventListener("resize", hideCaption, { signal });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") hideCaption();
    }, { signal });
    signal.addEventListener("abort", hideCaption, { once: true });

    for (const rail of document.querySelectorAll("[data-credit-rail]")) {
      const viewport = rail.querySelector("[data-credit-viewport]");
      const arrows = Array.from(rail.querySelectorAll("[data-credit-scroll]"));
      let suppressClick = false;

      for (const card of viewport.querySelectorAll(".movie-credit-card")) {
        card.addEventListener("pointerenter", (event) => {
          if (event.pointerType === "mouse") showCaption(card);
        });
        card.addEventListener("pointerleave", () => {
          if (!card.contains(document.activeElement)) hideCaption();
        });
        card.addEventListener("focusin", () => showCaption(card));
        card.addEventListener("focusout", (event) => {
          if (!card.contains(event.relatedTarget) && !card.matches(":hover")) hideCaption();
        });
      }

      function updateArrows() {
        const maxScroll = viewport.scrollWidth - viewport.clientWidth;
        arrows[0].disabled = viewport.scrollLeft <= 1;
        arrows[1].disabled = viewport.scrollLeft >= maxScroll - 1;
      }

      for (const arrow of arrows) {
        arrow.addEventListener("click", () => {
          viewport.scrollBy({
            left: Number(arrow.dataset.creditScroll) * viewport.clientWidth,
            behavior: reducedMotion.matches ? "instant" : "smooth",
          });
        });
      }

      viewport.addEventListener("scroll", updateArrows, { passive: true });
      const observer = new ResizeObserver(updateArrows);
      observer.observe(viewport);
      signal.addEventListener("abort", () => observer.disconnect(), { once: true });
      rail.querySelector("[data-credit-arrows]").hidden = false;
      updateArrows();

      viewport.addEventListener("pointerdown", (event) => {
        if (event.pointerType !== "mouse" || event.button !== 0 || drag) return;

        suppressClick = false;
        if (viewport.scrollWidth <= viewport.clientWidth) return;

        drag = {
          viewport, pointerId: event.pointerId, x: event.clientX,
          left: viewport.scrollLeft, started: false,
          suppressClick() { suppressClick = true; },
        };
      });
      viewport.addEventListener("click", (event) => {
        if (!suppressClick || event.detail === 0) return;

        suppressClick = false;
        event.preventDefault();
        event.stopPropagation();
      }, true);
    }

    document.addEventListener("pointermove", (event) => {
      if (drag?.pointerId !== event.pointerId) return;

      const distance = event.clientX - drag.x;
      if (!drag.started) {
        // Сначала ждём небольшого сдвига, чтобы обычный клик по фото открывал попап.
        // Wait for a small movement so an ordinary click on a photo still opens the preview.
        if (Math.abs(distance) < 6) return;
        drag.started = true;
        hideCaption();
        drag.viewport.setPointerCapture(event.pointerId);
        drag.viewport.setAttribute("data-credit-dragging", "");
        drag.suppressClick();
      }
      drag.viewport.scrollLeft = drag.left - distance;
    }, { signal });

    for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
      document.addEventListener(type, (event) => {
        if (drag?.pointerId !== event.pointerId) return;

        drag.viewport.removeAttribute("data-credit-dragging");
        drag = undefined;
      }, { signal });
    }
  }

  setup();
  document.addEventListener("media-detail-rendered", setup);
})();
