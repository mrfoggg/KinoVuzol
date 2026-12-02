const imageDialog = document.querySelector("[data-image-dialog]");

if (imageDialog) {
  const title = imageDialog.querySelector("h2");
  const largeImage = imageDialog.querySelector("img");
  const incomingImage = imageDialog.querySelector("[data-incoming-image]");
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const viewport = imageDialog.querySelector("[data-image-viewport]");
  const originalLabel = imageDialog.querySelector("[data-image-original]");
  const fitLabel = imageDialog.querySelector("[data-image-fit]");
  const navigation = imageDialog.querySelector("[data-image-navigation]");
  const position = imageDialog.querySelector("[data-image-position]");
  const pin = imageDialog.querySelector("[data-image-pin]");
  const pinLabel = pin.querySelector("[data-image-pin-label]");
  const pinnedLabels = pin.querySelectorAll("[data-image-pinned-label]");
  let thumbnail;
  let frames = [];
  let index = 0;
  let swipe;
  let movement;
  let previewRequest = 0;
  let previewUrl;

  function clearSwipe() {
    swipe = undefined;
    viewport.removeAttribute("data-swipe-dragging");
  }

  function stopMovement() {
    clearSwipe();
    const active = movement;
    movement = undefined;
    for (const animation of active?.animations ?? []) animation.cancel();
    incomingImage.hidden = true;
    incomingImage.removeAttribute("src");
    largeImage.style.transform = "";
  }

  function setOriginalSize(original) {
    stopMovement();
    largeImage.toggleAttribute("data-original", original);
    viewport.toggleAttribute("data-gallery-swipe", !original && frames.length > 1);
    originalLabel.hidden = original;
    fitLabel.hidden = !original;
    viewport.scrollTo(0, 0);
  }

  function imageUrl(button) {
    const url = new URL(button.dataset.imageSrc || button.querySelector("img").src, document.baseURI);
    // Для TMDB загружаем оригинал, заменив сегмент размера в URL миниатюры.
    // For TMDB, load the original by replacing the size segment in the thumbnail URL.
    if (url.origin === "https://image.tmdb.org") {
      url.pathname = url.pathname.replace(/^\/t\/p\/[^/]+\//, "/t/p/original/");
    }
    return url.href;
  }

  function showImage(button) {
    title.textContent = button.dataset.imageName;
    const request = ++previewRequest;
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    previewUrl = undefined;
    const canvas = button.querySelector("[data-episode-trickplay-hover]:not([hidden])")
      || button.querySelector("[data-episode-trickplay-image]:not([hidden])");
    if (canvas && canvas.style.visibility !== "hidden") {
      largeImage.removeAttribute("src");
      // Кодируем только кадр, который пользователь открыл в окне увеличения.
      // Encode only the frame the user opens in the image dialog.
      canvas.toBlob(blob => {
        if (!imageDialog.open || request !== previewRequest) return;
        if (blob) {
          previewUrl = URL.createObjectURL(blob);
          largeImage.src = previewUrl;
        } else if (button.querySelector("img").hasAttribute("src")) {
          largeImage.src = imageUrl(button);
        }
      }, "image/jpeg");
    } else {
      largeImage.src = imageUrl(button);
    }
    updatePinAction(button);
  }

  function updatePinAction(button) {
    const kind = button.dataset.imagePinnable;
    const isCurrent = button.getAttribute("aria-current") === "true";
    pin.hidden = !kind;
    pin.disabled = isCurrent;
    pinLabel.hidden = isCurrent;
    for (const label of pinnedLabels) {
      label.hidden = !isCurrent || label.dataset.imagePinnedLabel !== kind;
    }
  }

  pin.addEventListener("click", () => {
    const frame = frames[index];
    frame.dispatchEvent(new Event("image-pin"));
    updatePinAction(frame);
  });

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-image-preview]");
    if (!button) return;

    thumbnail = button;
    const gallery = button.closest("[data-image-gallery]");
    frames = gallery ? Array.from(gallery.querySelectorAll("[data-image-preview]")) : [];
    index = frames.indexOf(button);
    navigation.hidden = frames.length < 2;
    position.textContent = navigation.hidden ? "" : `${index + 1} / ${frames.length}`;
    showImage(button);
    imageDialog.showModal();
    setOriginalSize(false);
    if (gallery?.hasAttribute("data-episode-gallery")) preloadEpisodeFrames(frames, index);
  });

  async function preloadEpisodeFrames(openedFrames, selectedIndex) {
    // Сначала даём загрузиться выбранному кадру, затем загружаем остальные по очереди.
    // Load the selected frame first, then fetch the remaining frames in order.
    await largeImage.decode().catch(() => {});
    for (let offset = 1; offset < openedFrames.length; offset++) {
      if (!imageDialog.open || frames !== openedFrames) return;
      const image = new Image();
      image.src = imageUrl(openedFrames[(selectedIndex + offset) % openedFrames.length]);
      await image.decode().catch(() => {});
    }
  }

  function selectFrame(nextIndex) {
    index = nextIndex;
    showImage(frames[index]);
    position.textContent = `${index + 1} / ${frames.length}`;
    viewport.scrollTo(0, 0);
  }

  function slideElement(image, from, to, duration) {
    return image.animate(
      [{ transform: `translateX(${from}px)` }, { transform: `translateX(${to}px)` }],
      { duration, easing: "cubic-bezier(.22,.8,.25,1)", fill: "both" },
    );
  }

  function returnToCenter(offset) {
    if (!offset || reducedMotion.matches) {
      largeImage.style.transform = "";
      return;
    }

    const animation = slideElement(largeImage, offset, 0, 190);
    const active = { animations: [animation] };
    movement = active;
    animation.finished.then(() => {
      if (movement === active) stopMovement();
    }, () => {});
  }

  async function stepImage(direction, offset = 0) {
    if (frames.length < 2 || movement) return;

    const nextIndex = (index + direction + frames.length) % frames.length;
    if (!viewport.hasAttribute("data-gallery-swipe") || reducedMotion.matches) {
      largeImage.style.transform = "";
      selectFrame(nextIndex);
      return;
    }

    const active = { animations: [] };
    movement = active;
    incomingImage.src = imageUrl(frames[nextIndex]);
    try {
      await incomingImage.decode();
    } catch {
      if (movement !== active) return;
      stopMovement();
      selectFrame(nextIndex);
      return;
    }
    if (movement !== active) return;

    const distance = direction * viewport.clientWidth;
    incomingImage.hidden = false;
    active.animations = [
      slideElement(largeImage, offset, -distance, 280),
      slideElement(incomingImage, offset + distance, 0, 280),
    ];
    await Promise.allSettled(active.animations.map((animation) => animation.finished));
    if (movement !== active) return;

    selectFrame(nextIndex);
    stopMovement();
  }

  for (const button of navigation.querySelectorAll("[data-image-step]")) {
    button.addEventListener("click", () => stepImage(Number(button.dataset.imageStep)));
  }

  viewport.addEventListener("pointerdown", (event) => {
    const mouseDrag = event.pointerType === "mouse" && event.button === 0;
    if (movement || (!mouseDrag && event.pointerType !== "touch") || !viewport.hasAttribute("data-gallery-swipe")) return;

    if (!event.isPrimary) {
      const offset = swipe?.offset ?? 0;
      clearSwipe();
      returnToCenter(offset);
      return;
    }
    swipe = { pointerId: event.pointerId, x: event.clientX, y: event.clientY, offset: 0 };
    viewport.setPointerCapture(event.pointerId);
    if (mouseDrag) {
      event.preventDefault();
      viewport.setAttribute("data-swipe-dragging", "");
    }
  });

  viewport.addEventListener("pointermove", (event) => {
    if (swipe?.pointerId !== event.pointerId || reducedMotion.matches) return;

    const x = event.clientX - swipe.x;
    const y = event.clientY - swipe.y;
    const limit = viewport.clientWidth * 0.8;
    swipe.offset = Math.abs(x) > Math.abs(y) ? Math.max(-limit, Math.min(limit, x)) : 0;
    largeImage.style.transform = `translateX(${swipe.offset}px)`;
  });

  viewport.addEventListener("pointerup", (event) => {
    if (swipe?.pointerId !== event.pointerId) return;

    const x = event.clientX - swipe.x;
    const y = event.clientY - swipe.y;
    const offset = swipe.offset;
    clearSwipe();
    if (Math.abs(x) < 45 || Math.abs(x) < Math.abs(y) * 1.25) {
      returnToCenter(offset);
      return;
    }

    stepImage(x < 0 ? 1 : -1, offset);
  });

  for (const type of ["pointercancel", "lostpointercapture"]) {
    viewport.addEventListener(type, (event) => {
      if (swipe?.pointerId !== event.pointerId) return;

      const offset = swipe.offset;
      clearSwipe();
      returnToCenter(offset);
    });
  }

  imageDialog.querySelector("[data-image-zoom]").addEventListener("click", () => {
    setOriginalSize(!largeImage.hasAttribute("data-original"));
  });

  imageDialog.querySelector("[data-image-close]").addEventListener("click", () => imageDialog.close());
  imageDialog.addEventListener("click", (event) => {
    if (event.target !== imageDialog) return;

    const { left, right, top, bottom } = imageDialog.getBoundingClientRect();
    if (event.clientX < left || event.clientX >= right || event.clientY < top || event.clientY >= bottom) {
      imageDialog.close();
    }
  });
  imageDialog.addEventListener("close", () => {
    previewRequest++;
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    previewUrl = undefined;
    stopMovement();
    viewport.removeAttribute("data-gallery-swipe");
    largeImage.removeAttribute("src");
    thumbnail.focus({ preventScroll: true });
  });
}
