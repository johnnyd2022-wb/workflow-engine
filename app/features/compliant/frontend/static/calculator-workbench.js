(function (root) {
  "use strict";
  const { tools, groups, calculate } = root.ProducerTools;
  const paths = {
    d: "M10 3h4M11 3v6L4 19q-1 2 2 2h12q3 0 2-2L13 9V3M8 14q3-2 5 0t4 0",
    w: "M7 3h10l1 6a6 6 0 0 1-12 0zM6 9h12M12 15v6m-4 0h8",
    b: "M12 22V5M12 9Q6 9 6 4q6 0 6 5M12 14Q6 14 6 9q6 0 6 5M12 19Q6 19 6 14q6 0 6 5M12 9q6 0 6-5-6 0-6 5M12 14q6 0 6-5-6 0-6 5M12 19q6 0 6-5-6 0-6 5M12 6V2",
    p: "M3 7l9-5 9 5v10l-9 5-9-5zM3 7l9 5 9-5m-9 5v10M7.5 4.5l9 5V14",
    c: "M5 3h14v19l-3-2-4 2-4-2-3 2zM8 7h8m-8 4h8m-8 4h3",
    star: "M12 2l3.1 6.4 7 1-5 4.9 1.2 7L12 18l-6.3 3.3 1.2-7-5-4.9 7-1z",
    search: "M17 10a7 7 0 1 0-14 0 7 7 0 0 0 14 0m-2 5 6 6",
    back: "M20 12H4m7 7-7-7 7-7",
    arrow: "M4 12h16m-7-7 7 7-7 7",
    copy: "M9 8h11v13H9zM5 16H3V3h11v2",
    print: "M7 8V3h10v5M7 17H3V8h18v9h-4M7 13h10v8H7z",
    reset: "M4 11a8 8 0 1 1 1 6M4 4v7h7",
    tick: "M4 12l5 5L20 6",
    clock: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l4 2",
  };
  const icon = (key) =>
    '<svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="' +
    paths[key] +
    '"/></svg>';
  const esc = (t) =>
    String(t)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");
  const find = (id) => tools.find((t) => t.id === id);
  const url = (id, app) =>
    root.offlinePreview
      ? "#" + (id || "all")
      : app
        ? "/core/tools" + (id ? "?tool=" + id : "")
        : "/calculators/" + (id ? id + "/" : "");
  const star = (t) =>
    `<button type="button" class="pc-star" data-pin="${t.id}" aria-label="Save ${esc(t.title)} to favourites" aria-pressed="false">${icon("star")}</button>`;
  function card(t, app) {
    const key = t.categories[0];
    return `<article class="pc-card" data-id="${t.id}"><a href="${url(t.id, app)}"><span class="pc-icon pc-${key}">${icon(key)}</span><strong>${esc(t.title)}</strong><span>${esc(t.description)}</span></a>${star(t)}</article>`;
  }
  function hub(app) {
    return `<div class="pc-banner pc-wave"><div class="pc-kicker">PRODUCER TOOLS</div>
 <h1>Calculators</h1><p>From your first reading to the last bottle.</p>
 <label class="pc-search">${icon("search")}<input aria-label="Find a calculator" type="search" placeholder="Search by name or task" autocomplete="off"></label></div>
 <div class="pc-filters" role="group" aria-label="Filter calculators">${Object.entries(
   { all: "All tools", ...groups, star: "Favourites" },
 )
   .map(
     ([key, name]) =>
       `<button type="button" aria-pressed="${key === "all"}" data-group="${key}">${key === "all" ? "" : icon(key)}${name}</button>`,
   )
   .join("")}</div>
 <div class="pc-recent" hidden></div>
 <h2 class="pc-total" aria-live="polite">All calculators <small>${tools.length}</small></h2>
 <div class="pc-grid">${tools.map((t) => card(t, app)).join("")}</div>
 <p class="pc-empty" hidden></p>`;
  }
  // Shift decimal exponents instead of multiplying by approximate binary fractions.
  // The same volume must produce the same cent rounding in every display unit.
  const unitPowers = { L: 0, mL: -3, hL: 2 };
  function convertVolume(value, from, to) {
    if (from === to || !Number.isFinite(value)) return value;
    const [coefficient, power = "0"] = String(value).split("e");
    return Number(
      coefficient + "e" + (Number(power) + unitPowers[from] - unitPowers[to]),
    );
  }
  function field(f, i) {
    const units = Object.hasOwn(unitPowers, f.unit)
      ? `<select data-unit="${i}" aria-label="${esc(f.label)} unit">${Object.keys(
          unitPowers,
        )
          .map((u) => `<option ${u === f.unit ? "selected" : ""}>${u}</option>`)
          .join("")}</select>`
      : `<span>${esc(f.unit)}</span>`;
    return `<div class="pc-field"><label for="pc-n${i}">${esc(f.label)}</label><div><input id="pc-n${i}" data-n="${i}" type="number" step="${f.integer ? 1 : "any"}" inputmode="${f.integer ? "numeric" : "decimal"}" required value="${f.value ?? ""}" placeholder="${f.value === null ? "Enter rate" : ""}" aria-describedby="pc-status">${units}</div></div>`;
  }
  function modeSelector(t) {
    if (t.modes.length < 2) return "";
    const options = t.modes.map((m, i) => `<option value="${i}">${esc(m.label)}</option>`);
    const firstTemperature = t.modes.findIndex(m => m.fields.some(f => f.unit === "°C"));
    const label = firstTemperature > 0 ? "Calculation"
      : t.id === "bottle-yield" ? "Apply loss"
      : ["gravity", "yield-loss", "harvest-yield", "excise"].includes(t.id) ? "Calculate by"
      : "Solve for";
    const groups = firstTemperature > 0
      ? `<optgroup label="Solve at 20 °C">${options.slice(0, firstTemperature).join("")}</optgroup>
         <optgroup label="Temperature correction · 0–40 °C">${options.slice(firstTemperature).join("")}</optgroup>`
      : options.join("");
    return `<div class="pc-field"><label for="pc-mode">${label}</label><select id="pc-mode">${groups}</select></div>`;
  }
  function page(t, app) {
    if (!t) return hub(app);
    const related = tools
      .filter((x) => x !== t && x.categories.includes(t.categories[0]))
      .slice(0, 3);
    return `<div class="pc-trail"><a href="${url("", app)}">${icon("back")} All calculators</a><span>/</span>${groups[t.categories[0]]}</div>
 <div class="pc-name"><h1>${esc(t.title)}</h1>${star(t)}</div>
 <p class="pc-lead">${esc(t.description)}</p>
 <div class="pc-work"><section class="pc-inputs"><div class="pc-head"><h2>Your numbers</h2><button type="button" data-reset>${icon("reset")} Reset</button></div>
 ${modeSelector(t)}
 <div class="pc-fields">${t.modes[0].fields.map(field).join("")}</div>
 ${t.id === "excise" ? '<div class="pc-field"><label for="pc-date">Rate date · entered by you</label><input id="pc-date" type="date" required></div>' : ""}
 <div class="pc-steps" hidden><button type="button" data-step="1">+ Add step</button><button type="button" data-step="-1">Remove last</button></div>
 <p id="pc-status" role="status"></p></section>
 <section class="pc-result"><div class="pc-output" aria-live="polite" aria-atomic="true"></div>
 <div class="pc-actions"><button type="button" data-copy>${icon("copy")} Copy result</button><button type="button" data-print>${icon("print")} Print / PDF</button></div></section></div>
 <details class="pc-method" ${t.id === "excise" ? "open" : ""}><summary>How this works</summary><p>${esc(t.method)} ${t.source ? `<a href="${t.source}" target="_blank" rel="noopener noreferrer">${t.id === "excise" ? "Check with NZ Customs" : "View reference"} ↗</a>` : ""}</p></details>
 <div class="pc-related"><h2>Related calculators</h2><div class="pc-grid">${related.map((x) => card(x, app)).join("")}</div></div>`;
  }
  const key = "bize.calculators.";
  function read(name) {
    try {
      const ids = JSON.parse(localStorage.getItem(key + name));
      return Array.isArray(ids) ? ids.filter(find) : [];
    } catch {
      return [];
    }
  }
  function write(name, ids) {
    try {
      localStorage.setItem(key + name, JSON.stringify(ids));
      return true;
    } catch {
      return false;
    }
  }
  // Only the static catalogue templates are rendered as HTML. Live results,
  // browser preferences and field edits enter the DOM as text or properties.
  function element(tag, ...children) {
    const node = document.createElement(tag);
    node.append(...children);
    return node;
  }
  function symbol(key) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    for (const [name, value] of Object.entries({
      "aria-hidden": "true",
      width: 20,
      height: 20,
      viewBox: "0 0 24 24",
      fill: "none",
      stroke: "currentColor",
      "stroke-width": 1.75,
      "stroke-linecap": "round",
      "stroke-linejoin": "round",
    }))
      svg.setAttribute(name, value);
    const path = document.createElementNS(ns, "path");
    path.setAttribute("d", paths[key]);
    svg.append(path);
    return svg;
  }
  function bind(shell, tool, app) {
    const storage = element("p", "Your browser has blocked saving favourites.");
    storage.className = "pc-storage";
    storage.hidden = true;
    shell.append(storage);
    const $ = (s) => shell.querySelector(s);
    const all = (s) => Array.from(shell.querySelectorAll(s));
    let pins = read("pins"),
      group = "all";
    const recent = read("recent");
    function mark() {
      for (const btn of all("[data-pin]")) {
        const saved = pins.includes(btn.dataset.pin);
        btn.setAttribute("aria-pressed", saved);
        btn.setAttribute(
          "aria-label",
          (saved ? "Remove " : "Save ") +
            find(btn.dataset.pin).title +
            (saved ? " from favourites" : " to favourites"),
        );
      }
    }
    mark();
    for (const btn of all("[data-pin]"))
      btn.onclick = () => {
        const id = btn.dataset.pin;
        pins = pins.includes(id) ? pins.filter((x) => x !== id) : [id, ...pins];
        if (!write("pins", pins)) $(".pc-storage").hidden = false;
        mark();
        if (!tool) filter();
      };
    const terms = {
      dilution: "proofing down water temperature alcoholmeter",
      gravity: "plato baumé baume sg brix",
      "fermentation-abv": "og fg original final",
      bitterness: "ibu hops",
      "absolute-alcohol": "lal lpa temperature alcoholmeter alcoholometer correction",
      "bottle-yield": "packaging cans pack out",
      "beer-colour": "color srm ebc",
      "sugar-acid": "ratio acidity",
      excise: "tax customs duty",
    };
    function filter() {
      const q = $(".pc-search input").value.toLowerCase().trim();
      let n = 0;
      for (const c of all("[data-id]")) {
        const t = find(c.dataset.id);
        const match =
          group === "all" ||
          (group === "star"
            ? pins.includes(t.id)
            : t.categories.includes(group));
        const text = [
          t.title,
          t.description,
          terms[t.id] || "",
          ...t.modes.flatMap((m) =>
            m.fields.map((f) => f.label + " " + f.unit),
          ),
        ]
          .join(" ")
          .toLowerCase();
        c.hidden = !(match && q.split(/\s+/).every((w) => text.includes(w)));
        if (!c.hidden) n++;
      }
      const heading = q
        ? "Search results"
        : groups[group] ||
          (group === "star" ? "Favourites" : "All calculators");
      $(".pc-total").replaceChildren(heading, " ", element("small", String(n)));
      $(".pc-recent").hidden = !!q || group !== "all" || !recent.length;
      $(".pc-empty").hidden = n > 0;
      $(".pc-empty").textContent =
        group === "star" && !pins.length
          ? "Choose the star on a calculator to keep it here."
          : "Try a shorter search or choose All tools.";
    }
    if (!tool) {
      $(".pc-recent").replaceChildren(
        symbol("clock"),
        " Recently used ",
        ...recent.map((id) => {
          const link = element("a", find(id).title);
          link.href = url(id, app);
          return link;
        }),
      );
      for (const chip of all("[data-group]"))
        chip.onclick = () => {
          group = chip.dataset.group;
          all("[data-group]").forEach((b) =>
            b.setAttribute("aria-pressed", b === chip),
          );
          filter();
        };
      $(".pc-search input").oninput = filter;
      filter();
      return;
    }
    write(
      "recent",
      [tool.id, ...recent.filter((x) => x !== tool.id)].slice(0, 3),
    );
    let m,
      summary,
      userEdited = false;
    const date = $("#pc-date"),
      choice = $("#pc-mode");
    const fields = $(".pc-fields");
    function refresh() {
      const status = $("#pc-status"),
        out = $(".pc-output");
      $(".pc-result textarea")?.remove();
      $("[data-copy]").replaceChildren(symbol("copy"), " Copy result");
      let result,
        note,
        description = [];
      try {
        const values = all("[data-n]").map((el, i) => {
          const f = m.fields[i],
            unit = $('[data-unit="' + i + '"]')?.value || f.unit;
          description.push(f.label + " = " + el.value + " " + unit);
          return convertVolume(el.valueAsNumber, unit, f.unit);
        });
        if (date) {
          assertDate(date);
          description.push("Rate effective " + date.value);
        }
        const rows = calculate(m, values);
        note = root.ProducerTools.resultNote(
          tool.id,
          values,
          Number(choice?.value || 0),
        );
        result = rows.map(({ label, value, unit, digits, fixed }) => {
          const formatted = new Intl.NumberFormat("en-NZ", {
            maximumFractionDigits: digits,
            minimumFractionDigits: fixed ? digits : unit === "NZ$" ? 2 : 0,
          }).format(value);
          const display =
            value !== 0 && Math.abs(value) < 10 ** -digits
              ? value.toExponential(2)
              : formatted;
          return { label, value: display, unit };
        });
        status.textContent = userEdited
          ? "Updated as you type."
          : "Example values · Change any number to start.";
        status.classList.remove("pc-error");
      } catch (e) {
        status.textContent = e.message;
        status.classList.add("pc-error");
      }
      const first = result?.[0] || {
        label: "Your result",
        value: "—",
        unit: "",
      };
      const answer = element(
        "div",
        element("span", first.label),
        element("strong", first.value, " ", element("small", first.unit)),
      );
      answer.className = "pc-wave pc-answer";
      out.replaceChildren(answer);
      if (result) {
        const list = element("dl");
        for (const row of result.slice(1)) {
          list.append(
            element(
              "div",
              element("dt", row.label),
              element("dd", row.value, " ", row.unit),
            ),
          );
        }
        out.append(list);
        if (note) {
          const context = element("p", note);
          context.className = "pc-context";
          out.append(context);
        }
      } else
        out.append(element("p", "Complete your inputs to see the result."));
      for (const b of all(".pc-actions button")) b.disabled = !result;
      summary = result
        ? [
            tool.title + (userEdited ? "" : " (example)"),
            m.label,
            ...description,
            "",
            ...result.map((r) => r.label + " = " + r.value + " " + r.unit),
            note,
            tool.method,
          ].join("\n")
        : "";
    }
    function assertDate(d) {
      if (!d.value || !d.validity.valid)
        throw Error("Enter the effective date of your verified rate.");
    }
    function updateSteps() {
      $(".pc-steps").hidden = !m.repeat;
      $('[data-step="-1"]').disabled = m.fields.length <= 2;
      $('[data-step="1"]').disabled = m.fields.length >= 51;
    }
    function init(keep = false) {
      const previous = new Map();
      if (keep && userEdited)
        all("[data-n]").forEach((input, i) => {
          const f = m.fields[i];
          previous.set(f.label + f.unit, [
            input.value,
            $('[data-unit="' + i + '"]')?.value,
          ]);
        });
      const mode = tool.modes[Number(choice?.value || 0)];
      m = { ...mode, fields: [...mode.fields] };
      fields.innerHTML = m.fields.map(field).join("");
      m.fields.forEach((f, i) => {
        const saved = previous.get(f.label + f.unit);
        const select = $('[data-unit="' + i + '"]');
        if (saved) {
          $("#pc-n" + i).value = saved[0];
          if (select) select.value = saved[1];
        } else if (previous.size) $("#pc-n" + i).value = "";
        if (select) select.dataset.last = select.value;
      });
      userEdited = previous.size > 0;
      updateSteps();
      refresh();
    }
    if (choice)
      choice.onchange = () => {
        if (tool.id !== "bottle-yield") return init(true);
        // Both loss bases share the same fields. Keep units and partial inputs intact.
        m = tool.modes[Number(choice.value)];
        refresh();
      };
    $("[data-reset]").onclick = () => {
      if (date) date.value = "";
      init();
    };
    for (const btn of all("[data-step]"))
      btn.onclick = () => {
        if (btn.dataset.step === "1") {
          const i = m.fields.length,
            f = { ...m.fields[1], label: "Step " + i + " loss", value: 0 };
          m.fields.push(f);
          const row = fields.lastElementChild.cloneNode(true);
          const input = row.querySelector("input");
          input.id = "pc-n" + i;
          input.dataset.n = String(i);
          input.defaultValue = input.value = "0";
          const label = row.querySelector("label");
          label.htmlFor = input.id;
          label.textContent = f.label;
          const units = row.querySelector("select");
          if (units) {
            units.dataset.unit = String(i);
            units.dataset.last = units.value = f.unit;
            units.setAttribute("aria-label", f.label + " unit");
          }
          fields.append(row);
        } else {
          m.fields.pop();
          fields.lastElementChild.remove();
        }
        userEdited = true;
        updateSteps();
        refresh();
      };
    fields.oninput = (e) => {
      if (e.target.matches("[data-n]")) {
        userEdited = true;
        refresh();
      }
    };
    fields.onchange = (e) => {
      const u = e.target;
      if (!u.matches("[data-unit]")) return;
      const input = $("#pc-n" + u.dataset.unit);
      if (input.value)
        input.value = convertVolume(
          input.valueAsNumber,
          u.dataset.last,
          u.value,
        );
      u.dataset.last = u.value;
      refresh();
    };
    if (date)
      date.oninput = () => {
        userEdited = true;
        refresh();
      };
    $("[data-print]").onclick = () => root.print();
    $("[data-copy]").onclick = async () => {
      const copy = summary;
      try {
        await navigator.clipboard.writeText(copy);
        if (copy === summary)
          $("[data-copy]").replaceChildren(symbol("tick"), " Copied");
      } catch {
        if (copy !== summary) return;
        const box = $(".pc-result textarea") || element("textarea");
        box.readOnly = true;
        box.setAttribute("aria-label", "Select result to copy");
        $(".pc-result").append(box);
        box.value = copy;
        box.focus();
        box.select();
      }
    };
    init();
  }
  root.ProducerUI = { page };
  if (typeof document === "undefined") return;
  const shell = document.querySelector("[data-producer-tools]");
  if (!shell) return;
  if (root.offlinePreview) {
    const render = () => {
      const selected = find(location.hash.slice(1));
      shell.innerHTML = page(selected, false);
      bind(shell, selected, false);
      root.scrollTo(0, 0);
    };
    root.addEventListener("hashchange", render);
    render();
    return;
  }
  const app = shell.hasAttribute("data-in-app");
  const tool = find(
    app
      ? new URLSearchParams(location.search).get("tool")
      : shell.dataset.producerTools,
  );
  if (app) shell.innerHTML = page(tool, true);
  bind(shell, tool, app);
  if (app) {
    shell.hidden = false;
    const original = document.querySelector("[data-original-tools]");
    original.open = false;
    original.querySelector("summary").hidden = false;
  }
})(globalThis);
