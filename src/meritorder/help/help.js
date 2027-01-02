// The help page works without this. It adds the tool tabs, the copy buttons, and, for a signed-in browser, the person's own limits.
const $ = (s, el = document) => [...el.querySelectorAll(s)];
const make = (tag, text, cls) => { const e = document.createElement(tag); if (text != null) e.textContent = text; if (cls) e.className = cls; return e; };

async function copy(button, text) {
  const was = button.textContent;
  let ok = true;
  try { await navigator.clipboard.writeText(text); } catch {  // no clipboard over plain http
    const t = make("textarea"); t.value = text; document.body.append(t); t.select();
    try { ok = document.execCommand("copy"); } catch { ok = false; }
    t.remove();
  }
  button.textContent = ok ? "Copied" : "Select and copy";
  setTimeout(() => { button.textContent = was; }, 1500);
}

$(".cmd").forEach((c) => {
  const b = c.querySelector(".copy");
  b.hidden = false;
  b.addEventListener("click", () => copy(b, c.querySelector("code").textContent));
});
$(".actions").forEach((a) => { a.hidden = false; });
document.getElementById("print").addEventListener("click", () => window.print());
document.getElementById("link").addEventListener("click", (e) => copy(e.currentTarget, location.origin + location.pathname));

const tools = $(".tool");
if (tools.length > 1) {
  const bar = make("div", null, "tabs");
  bar.setAttribute("role", "tablist");
  bar.setAttribute("aria-label", "Your tool");
  const show = (id, focus) => tools.forEach((t) => {
    const on = t.id === id, b = document.getElementById(`tab-${t.id}`);
    t.classList.toggle("off", !on);
    b.setAttribute("aria-selected", String(on));
    b.tabIndex = on ? 0 : -1;
    if (on && focus) b.focus();
  });
  tools.forEach((t, i) => {
    const b = make("button", t.dataset.name);
    b.type = "button"; b.id = `tab-${t.id}`;
    b.setAttribute("role", "tab"); b.setAttribute("aria-controls", t.id);
    t.setAttribute("role", "tabpanel"); t.setAttribute("aria-labelledby", b.id);
    b.addEventListener("click", () => { show(t.id); history.replaceState(null, "", `#${t.id}`); });
    b.addEventListener("keydown", (e) => {
      const step = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
      if (step) show(tools[(i + step + tools.length) % tools.length].id, true);
    });
    bar.append(b);
  });
  tools[0].before(bar);
  document.querySelector(".tools").classList.add("tabbed");
  const wanted = () => tools.find((t) => `#${t.id}` === location.hash);
  show((wanted() ?? tools[0]).id);
  addEventListener("hashchange", () => { const t = wanted(); if (t) show(t.id); });
}

fetch("/help/me").then((r) => (r.ok ? r.json() : null)).then((me) => {
  if (!me?.signed_in) return;
  const box = document.getElementById("me");
  const facts = make("dl");
  const fact = (name, value) => { const d = make("div"); d.append(make("dt", name), make("dd", value)); facts.append(d); };
  fact("Spent this month", me.limit ? `${me.spent} of ${me.limit}` : me.spent);
  if (me.limit) fact("Starts again", me.resets);
  if (me.session_limit) fact("Limit per session", me.session_limit);
  fact("Team", me.team);
  fact("Models you can use", me.models.join(", "));
  fact("Text your team keeps", me.keeps.length ? me.keeps.join("; ") : "None");
  box.append(make("h2", `Signed in as ${me.name}`), facts);
  box.hidden = false;
}).catch(() => {});
