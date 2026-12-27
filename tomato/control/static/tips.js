// Shows the explanation in an element's data-tip. Mouse: hover. Keyboard: move to it with Tab,
// Escape hides it. Touch: tap a word, or hold a button or link, which a tap would press.
(() => {
  const box = document.createElement("div");
  box.id = "explain";
  box.setAttribute("role", "tooltip");
  box.popover = "manual"; // the top layer, so it also shows above an open dialog
  document.body.append(box);

  const PRESSABLE = "a, button, summary";
  let target = null; // what is explained
  let described = null; // the element that has the focus, or the target
  let timer;
  let byKeyboard = false;
  let byTouch = false;
  let held = false;

  const tipped = (node) => node?.closest?.("[data-tip]");

  function place() {
    if (!target) return;
    const at = target.getClientRects()[0];
    if (!at || at.bottom < 0 || at.top > innerHeight) return hide();
    const { offsetWidth: width, offsetHeight: height } = box;
    const above = at.top - height - 8;
    box.style.left = `${Math.max(8, Math.min(at.left, document.documentElement.clientWidth - width - 8))}px`;
    box.style.top = `${above >= 8 ? above : Math.min(at.bottom + 8, innerHeight - height - 8)}px`;
  }

  function hide() {
    clearTimeout(timer);
    if (!target) return;
    described.removeAttribute("aria-describedby");
    target = described = null;
    box.hidePopover();
  }

  function show(element, focused = element) {
    if (target === element) return;
    hide();
    if (!element.isConnected) return;
    target = element;
    described = focused;
    box.textContent = element.dataset.tip;
    described.setAttribute("aria-describedby", box.id);
    box.showPopover();
    place();
  }

  document.addEventListener("pointerover", (e) => {
    if (e.pointerType === "touch") return;
    const element = tipped(e.target);
    if (!element || element === target) return;
    clearTimeout(timer);
    timer = setTimeout(show, 200, element);
  });
  document.addEventListener("pointerout", (e) => {
    if (e.pointerType === "touch") return;
    const element = tipped(e.target);
    if (element && !element.contains(e.relatedTarget)) hide();
  });

  document.addEventListener("pointerdown", (e) => {
    byKeyboard = held = false;
    byTouch = e.pointerType === "touch";
    clearTimeout(timer);
    const element = tipped(e.target);
    if (!byTouch) return hide();
    if (element?.closest(PRESSABLE)) {
      hide();
      timer = setTimeout(() => {
        held = true;
        show(element);
      }, 450);
    }
  });
  for (const end of ["pointerup", "pointercancel"]) {
    document.addEventListener(end, () => byTouch && clearTimeout(timer));
  }
  // A hold must not also open the browser's own menu, or press the button when it ends.
  document.addEventListener("contextmenu", (e) => {
    if (byTouch && tipped(e.target)?.closest(PRESSABLE)) e.preventDefault();
  });
  // Pressing a word does not focus it: the dashboard waits with its updates while it has the focus.
  document.addEventListener("mousedown", (e) => {
    if (e.target.closest(".term")) e.preventDefault();
  });
  document.addEventListener("click", (e) => {
    if (!byTouch) return;
    if (held) {
      held = false;
      e.preventDefault();
      e.stopPropagation();
      return;
    }
    const element = tipped(e.target);
    const label = e.target.closest("label");
    if (element && !element.closest(PRESSABLE)) {
      // The text beside a checkbox still ticks it. Other labels would open the keyboard.
      if (!label?.querySelector("[type=checkbox]")) e.preventDefault();
      if (element === target) hide();
      else show(element);
    } else if (!label?.contains(target)) {
      hide();
    }
  }, true);

  document.addEventListener("keydown", (e) => {
    byKeyboard = true;
    if (e.key === "Escape" && target) {
      e.preventDefault(); // an open dialog stays open
      hide();
    }
  });
  document.addEventListener("focusin", (e) => {
    if (!byKeyboard) return;
    // A form field is explained by the word in its label.
    const element = tipped(e.target) ?? e.target.closest("label")?.querySelector("[data-tip]");
    if (element) show(element, e.target);
  });
  document.addEventListener("focusout", hide);
  addEventListener("scroll", place, { capture: true, passive: true });
  addEventListener("resize", hide);
  new MutationObserver(() => target && !target.isConnected && hide()).observe(document.body, { childList: true, subtree: true });
})();
