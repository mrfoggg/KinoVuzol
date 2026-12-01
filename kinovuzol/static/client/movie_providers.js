(() => {
  let bindings;
  const refreshScrollKey = `kino:refresh-scroll:${location.pathname}${location.search}`;

  try {
    const savedPosition = sessionStorage.getItem(refreshScrollKey);
    if (savedPosition !== null) {
      sessionStorage.removeItem(refreshScrollKey);
      const top = Number(savedPosition);
      if (Number.isFinite(top) && top >= 0) {
        requestAnimationFrame(() => window.scrollTo({ top, behavior: "instant" }));
      }
    }
  } catch {
    // Страница работает и с отключённым хранилищем браузера.
    // The page still works when browser storage is disabled.
  }

  document.addEventListener("submit", (event) => {
    const action = event.submitter?.value;
    const refresh = action === "refresh" && event.target.matches("[data-movie-providers]");
    const comment = action === "save_media_comment" && event.target.matches("[data-media-comment-form]");
    if (!refresh && !comment) return;
    try {
      sessionStorage.setItem(refreshScrollKey, String(window.scrollY));
    } catch {
      // Пропускаем сохранение, если браузер блокирует хранилище.
      // Skip saving the scroll position if the browser blocks storage.
    }
  });

  document.addEventListener("click", (event) => {
    const refresh = event.target.closest("[data-season-refresh]");
    if (!refresh) return;

    event.preventDefault();
    document.getElementById(refresh.getAttribute("aria-controls")).showModal();
  });

  document.addEventListener("submit", (event) => {
    const dialog = event.target.closest("#season-refresh-dialog");
    const choice = event.submitter?.value;
    if (!dialog || !["basic", "media"].includes(choice)) return;

    event.preventDefault();
    const refresh = document.querySelector("[data-season-refresh]");
    dialog.close();
    if (refresh.disabled) return;

    refresh.form.elements.namedItem("refresh_episode_media").value = choice === "media" ? "1" : "0";
    refresh.form.requestSubmit(refresh);
  });

  function setup() {
    bindings?.abort();
    bindings = new AbortController();
    const { signal } = bindings;
    const providerForm = document.querySelector("[data-movie-providers]");
    const providerToolbar = document.querySelector("[data-movie-provider-toolbar]");
    const globalControl = providerToolbar?.querySelector("[data-global-control]");

    const providerStatus = providerToolbar?.querySelector("[data-provider-status]");

    providerStatus?.addEventListener("click", () => {
      const expanded = providerStatus.getAttribute("aria-expanded") === "true";
      providerStatus.setAttribute("aria-expanded", String(!expanded));
      providerStatus.title = expanded ? providerStatus.dataset.expandLabel : providerStatus.dataset.collapseLabel;
    });

    if (globalControl) {
      const fields = Array.from(providerForm.querySelectorAll("[data-movie-field]"), (field) => ({
        choices: Array.from(providerForm.querySelectorAll(`[data-provider-choice][name="${field.dataset.movieField}"]`)),
        values: Array.from(field.querySelectorAll("[data-provider-value]")),
        empty: field.querySelector("[data-no-selection]"),
      }));
      const coverImages = Array.from(providerForm.querySelectorAll('[data-movie-cover="poster"]'), (element) => ({
        element,
        image: element.matches("img") ? element : element.querySelector("img"),
        field: providerForm.querySelector(`[data-movie-field="${element.dataset.movieCover}"]`),
      }));
      const coverFields = Array.from(providerForm.querySelectorAll("[data-cover-provider]"), (field) => ({
        choices: Array.from(field.querySelectorAll('input[type="radio"]')),
        output: providerForm.querySelector(`[data-cover-text="${field.dataset.coverProvider}"]`),
        source: providerForm.querySelector(`[data-cover-source="${field.dataset.coverProvider}"]`),
        empty: providerForm.querySelector(`[data-cover-empty="${field.dataset.coverProvider}"]`),
        defaultProvider: field.dataset.defaultProvider,
      }));
      const coverPoster = providerForm.querySelector('[data-movie-cover="poster"]');
      const primaryPosters = new Map(Array.from(providerForm.querySelectorAll("[data-primary-poster]"), (input) => [
        input.dataset.primaryPoster, { input, initial: input.value },
      ]));
      const posterFrames = Array.from(document.querySelectorAll("#movie-poster-gallery [data-poster-provider]"));
      const posterProviderChoices = Array.from(providerForm.querySelectorAll('input[data-provider-choice][name="poster"]'));
      const fieldChoices = fields.flatMap(({ choices }) => choices);
      const singleFields = [
        ...fields.filter(({ choices }) => choices[0]?.type === "radio"),
        ...coverFields,
      ];
      const globalChoices = Array.from(globalControl.querySelectorAll("[data-global-provider]"), (control) => ({
        control,
        choices: fieldChoices.filter((choice) => choice.type === "checkbox" && choice.value === control.value),
        singleChoices: singleFields.flatMap(({ choices }) => {
          const choice = choices.find((option) => option.value === control.value);
          return choice ? [{ choice, alternatives: choices }] : [];
        }),
      }));
      const saveButton = providerToolbar.querySelector("[data-save-providers]");
      const savedMode = providerToolbar.querySelector("[data-saved-mode]");
      const previewMode = providerToolbar.querySelector("[data-preview-mode]");
      const saveRefreshPreview = providerForm.querySelector("[data-save-refresh-preview]");

      const backgrounds = setupMovieBackgrounds(providerForm, updateProviderPreview);
      const logos = setupMovieLogos(providerForm, updateProviderPreview);

      function updateProviderPreview() {
        let changed = false;
        for (const { choices, values, empty } of fields) {
          const selected = new Set(choices.filter((choice) => choice.checked).map((choice) => choice.value));
          for (const value of values) {
            value.hidden = !selected.has(value.dataset.providerValue);
          }
          if (empty) empty.hidden = selected.size > 0;
          changed ||= choices.some((choice) => choice.checked !== choice.defaultChecked);
        }
        for (const { choices, output, source, empty } of coverFields) {
          const selected = choices.find((choice) => choice.checked);
          const value = selected?.dataset.coverValue || "";
          output.textContent = value || output.dataset.fallbackTitle || "";
          output.hidden = !output.textContent;
          if (empty) empty.hidden = !selected?.value || Boolean(value);
          if (source) {
            source.textContent = selected?.dataset.coverLabel || "";
            source.hidden = !source.textContent;
          }
          if (output.dataset.coverText === "title") {
            document.title = `${output.textContent} · KinoVuzol`;
            coverPoster.dataset.imageName = output.textContent;
          }
          changed ||= choices.some((choice) => choice.checked !== choice.defaultChecked);
        }
        for (const { control, choices, singleChoices } of globalChoices) {
          const states = [...choices.map((choice) => choice.checked), ...singleChoices.map(({ choice }) => choice.checked)];
          control.checked = states.every(Boolean);
          control.indeterminate = !control.checked && states.some(Boolean);
        }
        const posterProvider = posterProviderChoices.find((choice) => choice.checked)?.value;
        let chosenPoster;
        for (const frame of posterFrames) {
          const code = frame.dataset.posterProvider;
          const isCurrent = code === posterProvider && frame.dataset.posterValue === primaryPosters.get(code)?.input.value;
          if (isCurrent) {
            frame.setAttribute("aria-current", "true");
            chosenPoster = frame.querySelector("img").getAttribute("src");
          } else {
            frame.removeAttribute("aria-current");
          }
        }
        changed ||= Array.from(primaryPosters.values()).some(({ input, initial }) => input.value !== initial);
        for (const { element, image, field } of coverImages) {
          const url = chosenPoster || field?.querySelector("[data-cover-url]:not([hidden])")?.dataset.coverUrl;
          element.hidden = !url;
          if (url && image.getAttribute("src") !== url) {
            image.setAttribute("src", url);
          }
        }
        changed = backgrounds?.sync() || changed;
        changed = logos?.sync() || changed;
        saveRefreshPreview.value = changed ? "1" : "0";
        saveButton.hidden = !changed;
        savedMode.hidden = changed;
        previewMode.hidden = !changed;
      }

      for (const { control, choices, singleChoices } of globalChoices) {
        control.addEventListener("change", () => {
          for (const choice of choices) {
            choice.checked = control.checked;
          }
          const activeProviders = globalChoices.filter((entry) => entry.control !== control && (
            entry.choices.some((choice) => choice.checked)
            || entry.singleChoices.some(({ choice }) => choice.checked)
          )).map((entry) => entry.control.value);

          for (const { choice, alternatives } of singleChoices) {
            if (control.checked) {
              choice.checked = true;
            } else if (choice.checked) {
              // Если другой провайдер ещё включён, используем его вместо отключённого.
              // Fall back to another provider when it is still enabled.
              const fallback = activeProviders
                .map((code) => alternatives.find((option) => option.value === code))
                .find(Boolean);
              const replacement = fallback || alternatives.find((option) => option.value === "");
              if (replacement) {
                replacement.checked = true;
              } else {
                choice.checked = false;
              }
            }
          }
          updateProviderPreview();
        });
      }

      globalControl.querySelector("[data-preview-defaults]").addEventListener("click", () => {
        for (const choice of fieldChoices) {
          choice.checked = choice.hasAttribute("data-default-provider");
        }
        for (const { choices, defaultProvider } of coverFields) {
          choices.find((choice) => choice.value === defaultProvider).checked = true;
        }
        backgrounds?.reset();
        logos?.reset();
        for (const { input } of primaryPosters.values()) {
          input.value = "";
        }
        updateProviderPreview();
      });

      providerForm.addEventListener("change", (event) => {
        if (event.target.matches("[data-provider-choice], [data-cover-provider] input")) {
          updateProviderPreview();
        }
      });
      providerForm.addEventListener("submit", (event) => {
        if (!["refresh", "save"].includes(event.submitter?.value)) return;
        backgrounds?.commitPreview();
        logos?.commitPreview();
        updateProviderPreview();
      });
      for (const frame of posterFrames) {
        frame.addEventListener("image-pin", () => {
          const code = frame.dataset.posterProvider;
          primaryPosters.get(code).input.value = frame.dataset.posterValue;
          posterProviderChoices.find((choice) => choice.value === code).checked = true;
          updateProviderPreview();
        });
      }
      globalControl.hidden = false;
      updateProviderPreview();
    }

    function setupMovieLogos(form, updatePreferences) {
      const frame = form.querySelector('[data-cover-menu-frame="logo"]');
      if (!frame) return;

      const images = JSON.parse(frame.querySelector("#movie-cover-logos").textContent);
      const image = frame.querySelector('[data-movie-cover="logo_images"]');
      const arrows = Array.from(frame.querySelectorAll("[data-logo-step]"));
      const pin = frame.querySelector("[data-pin-logo]");
      const pinLabel = pin.querySelector("[data-logo-pin-label]");
      const primaryLabel = pin.querySelector("[data-logo-primary-label]");
      const choices = Array.from(frame.querySelectorAll("[data-provider-choice]"));
      const primaryInputs = Array.from(frame.querySelectorAll("[data-primary-logo]"), (input) => ({
        input, initial: input.value,
      }));
      let provider;
      let index = 0;
      let previewed = false;

      function currentPrimary() {
        return primaryInputs.find(({ input }) => input.dataset.primaryLogo === provider)?.input;
      }

      function renderLogo() {
        const gallery = images[provider] || [];
        const url = gallery[index];
        image.hidden = !url;
        if (url && image.getAttribute("src") !== url) image.setAttribute("src", url);
        for (const arrow of arrows) arrow.disabled = gallery.length < 2;

        const isPrimary = Boolean(url && currentPrimary()?.value === url);
        pin.disabled = !url || isPrimary;
        pin.toggleAttribute("data-primary", isPrimary);
        pin.title = (isPrimary ? primaryLabel : pinLabel).textContent;
        pinLabel.hidden = isPrimary;
        primaryLabel.hidden = !isPrimary;
      }

      for (const arrow of arrows) {
        arrow.addEventListener("click", () => {
          const count = images[provider].length;
          index = (index + Number(arrow.dataset.logoStep) + count) % count;
          previewed = true;
          updatePreferences();
        });
      }

      pin.addEventListener("click", () => {
        previewed = false;
        currentPrimary().value = images[provider][index];
        updatePreferences();
      });

      return {
        sync() {
          const selected = choices.find((choice) => choice.checked)?.value;
          if (provider !== selected) {
            provider = selected;
            previewed = false;
            index = provider ? Math.max(0, images[provider].indexOf(currentPrimary()?.value)) : 0;
          }
          renderLogo();
          return previewed || primaryInputs.some(({ input, initial }) => input.value !== initial);
        },
        commitPreview() {
          if (previewed && currentPrimary()) currentPrimary().value = images[provider][index];
          previewed = false;
        },
        reset() {
          for (const { input } of primaryInputs) input.value = "";
          provider = undefined;
          index = 0;
          previewed = false;
        },
      };
    }

    function setupMovieBackgrounds(form, updatePreferences) {
      const controls = form.querySelector("[data-background-controls]");
      if (!controls) return;

      const images = JSON.parse(form.querySelector("#movie-cover-landscapes").textContent);
      const background = form.querySelector("[data-cover-background]");
      const primary = form.querySelector("[data-primary-landscape]");
      const savedPrimary = primary.value;
      const providers = Array.from(controls.querySelectorAll("[data-background-provider]"));
      let activeProvider = providers.find((option) => option.checked);
      const navigation = controls.querySelector("[data-background-navigation]");
      const position = controls.querySelector("[data-background-position]");
      const pin = controls.querySelector("[data-pin-background]");
      const pinLabel = pin.querySelector("[data-pin-label]");
      const pinnedLabel = pin.querySelector("[data-pinned-label]");
      const arrows = Array.from(controls.querySelectorAll("[data-background-step]"));
      const choices = Array.from(form.querySelectorAll('[data-movie-field="landscape_images"] [data-provider-choice]'));
      const backgroundFrames = Array.from(document.querySelectorAll("[data-background-frame-provider]"));
      let lastSelection;
      let index = 0;
      let previewed = false;

      function renderBackground() {
        const gallery = images[activeProvider.value] || [];
        const image = gallery[index];
        background.hidden = !image;
        navigation.hidden = !image;
        pin.hidden = !image;
        if (!image) return;

        if (background.getAttribute("src") !== image.thumbnail) {
          background.setAttribute("src", image.thumbnail);
        }
        position.textContent = `${index + 1} / ${gallery.length}`;
        for (const arrow of arrows) arrow.disabled = gallery.length < 2;
        const isPrimary = primary.value === image.url;
        pin.disabled = isPrimary;
        pin.title = (isPrimary ? pinnedLabel : pinLabel).textContent;
        pinLabel.hidden = isPrimary;
        pinnedLabel.hidden = !isPrimary;
      }

      controls.addEventListener("change", (event) => {
        if (!event.target.matches("[data-background-provider]")) return;

        activeProvider = event.target;
        if (!activeProvider.value) {
          for (const choice of choices) choice.checked = false;
          updatePreferences();
        }
        index = 0;
        previewed = Boolean(activeProvider.value);
        updatePreferences();
      });

      for (const arrow of arrows) {
        arrow.addEventListener("click", () => {
          const count = images[activeProvider.value].length;
          index = (index + Number(arrow.dataset.backgroundStep) + count) % count;
          previewed = true;
          updatePreferences();
        });
      }

      function pinBackground(code, url) {
        previewed = false;
        primary.value = url;
        choices.find((choice) => choice.value === code).checked = true;
        lastSelection = undefined;
        updatePreferences();
      }

      pin.addEventListener("click", () => {
        pinBackground(activeProvider.value, images[activeProvider.value][index].url);
      });
      for (const frame of backgroundFrames) {
        frame.addEventListener("image-pin", () => {
          pinBackground(frame.dataset.backgroundFrameProvider, frame.dataset.imageSrc);
        });
      }

      controls.hidden = false;
      return {
        sync() {
          const selected = choices.filter((choice) => choice.checked).map((choice) => choice.value);
          const selection = selected.join(",");
          const pinnedProvider = selected.find((code) => images[code].some((image) => image.url === primary.value));
          if (selection !== lastSelection) {
            lastSelection = selection;
            previewed = false;
            const code = pinnedProvider || selected[0] || "";
            activeProvider = providers.find((option) => option.value === code);
            activeProvider.checked = true;
            index = pinnedProvider ? images[pinnedProvider].findIndex((image) => image.url === primary.value) : 0;
          }
          for (const frame of backgroundFrames) {
            const isPrimary = frame.dataset.backgroundFrameProvider === pinnedProvider && frame.dataset.imageSrc === primary.value;
            if (isPrimary) {
              frame.setAttribute("aria-current", "true");
            } else {
              frame.removeAttribute("aria-current");
            }
          }
          renderBackground();
          return previewed || primary.value !== savedPrimary;
        },
        commitPreview() {
          const image = images[activeProvider.value]?.[index];
          if (previewed && image) pinBackground(activeProvider.value, image.url);
        },
        reset() {
          primary.value = "";
          lastSelection = undefined;
          previewed = false;
        },
      };
    }


    for (const frame of providerForm?.querySelectorAll("[data-cover-menu-frame]") ?? []) {
      const toggle = frame.querySelector("[data-cover-menu-toggle]");
      if (!toggle) continue;

      const menu = frame.querySelector("[data-cover-menu]");
      const options = menu.querySelector("[data-cover-menu-options]");
      let hoveringMenu = false;

      function setCoverMenuOpen(open) {
        options.inert = !open;
        toggle.setAttribute("aria-expanded", String(open));
      }

      function closeCoverMenu() {
        if (options.contains(document.activeElement)) toggle.focus({ preventScroll: true });
        setCoverMenuOpen(false);
      }

      function updateMenuHover(event) {
        if (event.pointerType !== "mouse") return;

        const { left, right, top, bottom } = menu.getBoundingClientRect();
        const inMenu = event.clientX >= left && event.clientX < right
          && event.clientY >= top && event.clientY < bottom;
        if (inMenu === hoveringMenu) return;

        hoveringMenu = inMenu;
        if (inMenu || !options.contains(document.activeElement)) setCoverMenuOpen(inMenu);
      }

      frame.addEventListener("pointerenter", updateMenuHover);
      frame.addEventListener("pointermove", updateMenuHover);
      frame.addEventListener("pointerleave", (event) => {
        if (event.pointerType !== "mouse") return;

        hoveringMenu = false;
        if (!options.contains(document.activeElement)) setCoverMenuOpen(false);
      });
      toggle.addEventListener("focus", () => {
        if (!window.matchMedia("(any-pointer: coarse)").matches) setCoverMenuOpen(true);
      });
      toggle.addEventListener("click", () => setCoverMenuOpen(options.inert));
      options.addEventListener("change", closeCoverMenu);
      options.addEventListener("click", (event) => {
        if (event.target.matches('input[type="radio"]')) {
          requestAnimationFrame(closeCoverMenu);
        }
      });
      document.addEventListener("click", (event) => {
        if (!options.inert && !menu.contains(event.target)) closeCoverMenu();
      }, { signal });
      document.addEventListener("keydown", (event) => {
        if (event.key !== "Escape" || options.inert) return;
        closeCoverMenu();
      }, { signal });
    }
  }

  setup();
  document.addEventListener("media-detail-rendered", setup);
})();
