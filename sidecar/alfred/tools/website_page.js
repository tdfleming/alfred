// Reads and fills in the open page for Alfred. It runs out of the page's reach, so the page can't
// change its answers. Passwords, codes and card details are never read or filled in.
globalThis.alfredPage ??= (() => {
  const known = new Map();
  const numbers = new WeakMap();
  let next = 1;
  const USABLE =
    "a[href],button,input,select,textarea,summary,[role=button],[role=link],[role=tab]," +
    "[role=menuitem],[role=checkbox],[role=radio],[role=option],[role=combobox],[role=switch]," +
    '[contenteditable=""],[contenteditable=true],[onclick]';
  const SECRET =
    /pass(word|code|phrase)|\bpin\b|otp|one.?time|card.?(number|no)|cc.?(num|csc|exp)|cvv|cvc|security.?code|iban|account.?number|ssn/i;
  const BUTTON_TYPES = /^(submit|button|image|reset)$/;
  const TYPED_IN = /^(INPUT|SELECT|TEXTAREA)$/;

  const clean = (text) => (text || "").replace(/\s+/g, " ").trim();
  const visible = (element) => {
    const box = element.getBoundingClientRect();
    const style = getComputedStyle(element);
    return (
      box.width > 1 &&
      box.height > 1 &&
      style.visibility !== "hidden" &&
      style.display !== "none" &&
      Number(style.opacity) > 0.05
    );
  };
  const numberOf = (element) => {
    if (!numbers.has(element)) {
      numbers.set(element, next);
      known.set(next++, new WeakRef(element));
    }
    return numbers.get(element);
  };
  const find = (number) => {
    const element = known.get(number)?.deref();
    return element?.isConnected ? element : null;
  };

  const labelText = (label) => {
    const copy = label.cloneNode(true);
    copy.querySelectorAll("select,textarea,input").forEach((inner) => inner.remove());
    return copy.textContent;
  };
  const named = (element) => {
    const isInput = TYPED_IN.test(element.tagName);
    const labelledBy = (element.getAttribute("aria-labelledby") || "")
      .split(" ")
      .map((id) => (id && element.getRootNode().getElementById?.(id)?.innerText) || "")
      .join(" ");
    return (
      clean(element.getAttribute("aria-label")) ||
      clean(labelledBy) ||
      clean([...(element.labels || [])].map(labelText).join(" ")) ||
      (element.tagName === "INPUT" && BUTTON_TYPES.test(element.type)
        ? clean(element.value) || clean(element.alt) || element.type
        : "") ||
      (isInput ? "" : clean(element.innerText)) ||
      clean(element.placeholder) ||
      clean(element.title) ||
      clean(element.querySelector?.("img[alt]")?.alt) ||
      clean(element.name) ||
      "(no name)"
    );
  };
  // Quotes would make one name look like two.
  const name = (element) => named(element).replaceAll('"', "'").slice(0, 100);
  const yours = (element) =>
    element.type === "password" ||
    /\bcc-|one-time-code|password/.test(element.autocomplete || "") ||
    (TYPED_IN.test(element.tagName) &&
      /^(text|tel|number|select-one|textarea|)$/.test(element.type || "") &&
      SECRET.test([element.name, element.id, named(element), element.placeholder].join(" ")));
  const kind = (element) => {
    const tag = element.tagName;
    if (tag === "A") return "link";
    if (tag === "SELECT") return "choice";
    if (tag === "TEXTAREA") return "field";
    if (tag === "INPUT") {
      if (BUTTON_TYPES.test(element.type)) return "button";
      return { checkbox: "checkbox", radio: "radio", file: "upload" }[element.type] || "field";
    }
    if (element.isContentEditable) return "field";
    const role = element.getAttribute("role");
    return role || (tag === "SUMMARY" ? "menu" : "button");
  };
  /** Whether pressing this sends a form, rather than only asking the site for a page. */
  const sends = (element) =>
    /^(submit|image)$/.test(element.type) &&
    !!element.form &&
    (element.getAttribute("formmethod") || element.form.method).toLowerCase() === "post";
  const ticked = (element) => element.checked ?? element.getAttribute("aria-checked") === "true";
  const choices = (element) => [...element.options].map((option) => clean(option.text));

  const describe = (element) => {
    const what = kind(element);
    let line = `[${numberOf(element)}] ${what} "${name(element)}"`;
    if (yours(element)) return `${line} (only the user can fill this in)`;
    if (what === "field" && element.value) line += ` = "${element.value.slice(0, 80)}"`;
    if (element.tagName === "SELECT") {
      const all = choices(element);
      const shown = all.slice(0, 25).map((choice) => `"${choice}"`);
      const chosen = clean(element.selectedOptions[0]?.text);
      line += ` = "${chosen}" of ${shown.join(", ")}${all.length > 25 ? ", …" : ""}`;
    }
    if (/^(checkbox|radio|switch)$/.test(what)) line += ticked(element) ? " (on)" : " (off)";
    if (element.required) line += " (required)";
    if (element.disabled || element.getAttribute("aria-disabled") === "true") line += " (disabled)";
    const pressed = element.getAttribute("aria-pressed") || element.getAttribute("aria-selected");
    if (pressed === "true") line += " (chosen)";
    const expanded = element.getAttribute("aria-expanded");
    if (expanded) line += expanded === "true" ? " (open)" : " (closed)";
    return line;
  };

  /** Lists the page's text in reading order, with a number on everything that can be used. */
  const look = (limit) => {
    const lines = [];
    const items = {};
    let line = "";
    const flush = () => {
      if (clean(line)) lines.push(clean(line));
      line = "";
    };
    const use = (element, style) => {
      // A styled checkbox is often hidden behind its label.
      if (!visible(element) && !(element.labels?.length && visible(element.labels[0]))) return;
      items[numberOf(element)] = {
        kind: kind(element),
        name: name(element),
        yours: yours(element),
        sends: sends(element),
      };
      const inText = element.tagName === "A" && style.display.startsWith("inline");
      if (!inText) flush();
      line += ` ${describe(element)} `;
      if (!inText) flush();
    };
    const walk = (node) => {
      if (node.nodeType === Node.TEXT_NODE) {
        const around = node.parentElement || node.getRootNode().host;
        if (around && getComputedStyle(around).visibility !== "hidden") line += node.data;
        return;
      }
      if (node.nodeType !== Node.ELEMENT_NODE) return;
      if (/^(SCRIPT|STYLE|NOSCRIPT|TEMPLATE|SVG)$/i.test(node.tagName)) return;
      const style = getComputedStyle(node);
      if (style.display === "none") return;
      if (node.matches(USABLE) && node.type !== "hidden") {
        use(node, style);
        return;
      }
      if (node.tagName === "IFRAME") {
        const box = node.getBoundingClientRect();
        if (visible(node) && box.width > 80 && box.height > 50) {
          flush();
          let host = "";
          try {
            host = new URL(node.src).hostname;
          } catch {
            // It has no address of its own.
          }
          line = `(An embedded part${host && ` from ${host}`}, which Alfred can't read or use)`;
          flush();
        }
        return;
      }
      if (node.tagName === "LABEL" && node.control) {
        node.querySelectorAll("input,select,textarea").forEach(walk);
        return;
      }
      if (node.tagName === "SLOT" && node.assignedNodes().length) {
        node.assignedNodes().forEach(walk);
        return;
      }
      const block = !style.display.startsWith("inline");
      if (block) flush();
      if (/^H[1-6]$/.test(node.tagName)) line += "# ";
      for (const child of (node.shadowRoot || node).childNodes) walk(child);
      if (block) flush();
    };
    if (document.body) walk(document.body);
    flush();
    return {
      url: location.href,
      title: document.title,
      text: lines.join("\n").slice(0, limit),
      items,
    };
  };

  /** Scrolls to something and returns where to press, unless something else is on top of it. */
  const aim = (number, expected) => {
    const element = find(number);
    if (!element) return { error: "That is no longer on the page. Look at the page again." };
    if (expected && (kind(element) !== expected.kind || name(element) !== expected.name)) {
      return { error: "That has changed since you last looked. Look at the page again." };
    }
    if (element.disabled) return { error: "That is turned off on the page." };
    const target = !visible(element) && element.labels?.length ? element.labels[0] : element;
    target.scrollIntoView({ block: "center", behavior: "instant" });
    const box =
      [...target.getClientRects()].find((part) => part.width > 1 && part.height > 1) ||
      target.getBoundingClientRect();
    const x = box.x + box.width / 2;
    const y = box.y + box.height / 2;
    let hit = document.elementFromPoint(x, y);
    for (let inner; (inner = hit?.shadowRoot?.elementFromPoint(x, y)) && inner !== hit; ) hit = inner;
    const within = (node) => {
      for (; node; node = node.parentNode || node.host) if (node === target) return true;
      return false;
    };
    if (!hit || !(within(hit) || (hit.tagName === "LABEL" && hit.contains(target)))) {
      const cover = hit ? `"${clean(hit.innerText).slice(0, 80) || hit.tagName}"` : "nothing visible";
      return { error: `Something covers it: ${cover}. Close or choose that first.` };
    }
    return { x, y };
  };

  const changed = (element) => {
    element.dispatchEvent(new Event("input", { bubbles: true }));
    element.dispatchEvent(new Event("change", { bubbles: true }));
  };
  /** Types into a field or picks a choice, and returns what the page then holds. */
  const fill = (number, value) => {
    const element = find(number);
    if (!element) return { error: "is no longer on the page" };
    if (yours(element)) return { error: "can only be filled in by the user" };
    if (element.disabled || element.readOnly) return { error: "can't be changed on the page" };
    if (element.tagName === "SELECT") {
      const option = [...element.options].find((item) => clean(item.text) === value);
      if (!option) return { error: "has no such choice" };
      element.value = option.value;
      changed(element);
      return { now: clean(element.selectedOptions[0]?.text) };
    }
    const typed = element.isContentEditable || /^(INPUT|TEXTAREA)$/.test(element.tagName);
    if (!typed || kind(element) !== "field") {
      return { error: "is not a field. Press it with press_on_page first" };
    }
    element.focus();
    if (/^(date|time|month|week|datetime-local|color|range)$/.test(element.type)) {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(element, value);
      changed(element);
    } else {
      if (element.select) element.select();
      else document.execCommand("selectAll");
      // Counts as typing, which pages that keep their own copy of a value need.
      document.execCommand(value ? "insertText" : "delete", false, value);
      element.dispatchEvent(new Event("change", { bubbles: true }));
    }
    return { now: element.isContentEditable ? element.innerText : element.value };
  };
  const focus = (number) => {
    const element = find(number);
    element?.focus();
    return !!element;
  };

  /** Describes everything a form would send, and where. */
  const form = (number) => {
    const element = find(number);
    if (!element) return { error: "That is no longer on the page. Look at the page again." };
    const owner = element.form || element.closest("form");
    const address = (value) => new URL(value || location.href, document.baseURI).href;
    const inside = owner ? [...owner.elements] : [...document.querySelectorAll("input,select,textarea")];
    const fields = inside.filter((item) => TYPED_IN.test(item.tagName) && !BUTTON_TYPES.test(item.type));
    const value = (item) => {
      if (yours(item)) return "";
      if (/^(checkbox|radio)$/.test(item.type)) return item.checked ? "on" : "off";
      if (item.type === "file") return "";
      if (item.tagName === "SELECT") return clean(item.selectedOptions[0]?.text);
      return item.value.slice(0, 2000);
    };
    return {
      page: location.href,
      button: { kind: kind(element), name: name(element) },
      method: owner ? (element.getAttribute("formmethod") || owner.method).toUpperCase() : "",
      to: owner ? address(element.getAttribute("formaction") || owner.getAttribute("action")) : "",
      fields: fields.map((item) => ({
        id: numberOf(item),
        name: name(item),
        key: item.name || "",
        type: item.type,
        hidden: item.type === "hidden" || (!visible(item) && !(item.labels?.[0] && visible(item.labels[0]))),
        yours: yours(item),
        unset: item.tagName === "SELECT" && !item.value,
        required: !!item.required,
        choices: item.tagName === "SELECT" ? choices(item) : [],
        value: value(item),
      })),
    };
  };
  /** Changes whenever the page's text or address does. */
  const size = () => [location.href, document.body?.innerText.length ?? 0, document.readyState];
  const scroll = () => {
    window.scrollTo({ top: document.documentElement.scrollHeight, behavior: "instant" });
    return true;
  };
  /** What the browser would tell the user is wrong with a form. */
  const wrong = (number) => {
    const element = find(number);
    const owner = element?.form || element?.closest("form");
    return [...(owner?.elements || [])]
      .filter((item) => item.willValidate && !item.validity.valid)
      .map((item) => `${name(item)}: ${item.validationMessage}`);
  };

  // Only the user can type into these, so this is how Alfred knows that they have.
  document.addEventListener(
    "input",
    (event) => {
      const element = event.composedPath()[0];
      if (event.isTrusted && element instanceof Element && yours(element)) {
        webkit.messageHandlers.secret.postMessage(true);
      }
    },
    true,
  );
  return { look, aim, fill, focus, form, wrong, size, scroll };
})();
