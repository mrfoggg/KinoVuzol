(() => {
  const dialog = document.getElementById("media-video-dialog");
  const title = dialog.querySelector("h2");
  const player = dialog.querySelector("[data-video-player]");
  const external = dialog.querySelector("[data-video-external]");
  let trigger;

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-video-play]");
    if (!button) return;

    trigger = button;
    title.textContent = button.dataset.videoTitle;
    external.href = button.dataset.videoUrl;
    const frame = document.createElement("iframe");
    frame.title = title.textContent;
    frame.className = "h-full w-full border-0";
    frame.allow = "autoplay; encrypted-media; picture-in-picture; fullscreen";
    frame.allowFullscreen = true;
    frame.referrerPolicy = "strict-origin-when-cross-origin";
    frame.src = button.dataset.videoEmbed;
    player.replaceChildren(frame);
    dialog.showModal();
  });

  dialog.addEventListener("close", () => {
    player.replaceChildren();
    trigger.focus({ preventScroll: true });
  });
})();
