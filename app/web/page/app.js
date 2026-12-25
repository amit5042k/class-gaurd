"use strict";
/* Phone page of ClassGuard. Texts from the server are only ever set as text, never as HTML. */
const app = document.getElementById("app");
const ICONS = {
  cameras: "M3 7h11a2 2 0 0 1 2 2v6a2 2 0 0 1-2 2H3a1 1 0 0 1-1-1V8a1 1 0 0 1 1-1zM16 11l6-3v8l-6-3",
  alerts: "M6 9a6 6 0 0 1 12 0c0 6 2 7 2 7H4s2-1 2-7M10 20a2 2 0 0 0 4 0",
  attendance: "M4 5h16v15H4zM4 10h16M8 3v4M16 3v4M9 15l2 2 4-4",
  find: "M11 4a7 7 0 1 1 0 14 7 7 0 0 1 0-14zM16.5 16.5L21 21",
};
let me = null, view = "cameras", stop = () => {}, cameras = [];

function el(tag, props = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v === undefined || v === null || v === false) continue;
    if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (k === "class") e.className = v;
    else if (k in e && k !== "list") e[k] = v;
    else e.setAttribute(k, v);
  }
  e.append(...kids.flat().filter(k => k !== null && k !== undefined && k !== false));
  return e;
}
function icon(name) {
  const s = document.createElementNS("http://www.w3.org/2000/svg", "svg"), p = document.createElementNS(s.namespaceURI, "path");
  s.setAttribute("viewBox", "0 0 24 24"); s.setAttribute("aria-hidden", "true"); p.setAttribute("d", ICONS[name]); s.append(p);
  return s;
}
const sleep = ms => new Promise(r => setTimeout(r, ms));
const keep = { get(k, d) { try { return localStorage.getItem(k) ?? d; } catch { return d; } }, set(k, v) { try { localStorage.setItem(k, v); } catch { /* private window */ } } };
const clock = t => t.slice(11, 16);
function when(t) {
  const d = new Date(t), days = Math.round((new Date().setHours(0, 0, 0, 0) - new Date(t).setHours(0, 0, 0, 0)) / 864e5);
  return (days === 0 ? "Today" : days === 1 ? "Yesterday" : d.toLocaleDateString(undefined, { day: "numeric", month: "short" })) + " " + clock(t);
}

async function api(path, body) {
  let r;
  try {
    r = await fetch(path, body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json", "X-ClassGuard": "1" }, body: JSON.stringify(body) });
  } catch { throw new Error("No connection to the school's PC. Are you in the school's network?"); }
  const data = await r.json().catch(() => ({}));
  if (r.status === 401 && path !== "/api/login") { me = null; signIn("Please sign in again."); }
  if (!r.ok) throw new Error(data.error || "Something went wrong.");
  return data;
}
const problem = e => el("p", { class: "empty", role: "alert" }, e.message);

/* ---------------------------------------------------------------- sign in */
function signIn(note = "") {
  stop(); stop = () => {};
  document.querySelectorAll(".live").forEach(l => l.remove());
  const user = el("input", { autocomplete: "username", autocapitalize: "none", id: "user", required: true });
  const pass = el("input", { type: "password", autocomplete: "current-password", id: "pass", required: true });
  const error = el("p", { class: "error", role: "alert" }, note), go = el("button", { class: "main", type: "submit" }, "Sign in");
  app.replaceChildren(el("form", {
    class: "signin", onsubmit: async ev => {
      ev.preventDefault(); go.disabled = true; error.textContent = "";
      try { me = await api("/api/login", { user: user.value, password: pass.value }); show("cameras"); }
      catch (e) { error.textContent = e.message; pass.value = ""; } finally { go.disabled = false; }
    },
  }, el("img", { src: "icon.png", alt: "" }), el("h1", {}, "ClassGuard"), el("p", { class: "soft small" }, "Use the same user name and password as on the school's PC."),
  el("label", { htmlFor: "user" }, "User name"), user, el("label", { htmlFor: "pass" }, "Password"), pass, go, error));
  user.focus();
}

/* ------------------------------------------------------------------ frame */
function show(name, ...args) {
  stop(); stop = () => {}; view = name;
  const main = el("main"), tabs = [["cameras", "Cameras"], ["alerts", "Alerts"], ["attendance", "Attendance"]];
  if (me.find) tabs.push(["find", "Find"]);
  app.replaceChildren(
    el("header", {}, el("div", {}, el("h1", {}, tabs.find(t => t[0] === name)[1]), el("p", { class: "soft small" }, [me.school, me.name].filter(Boolean).join(" · "))),
      el("button", { class: "plain", onclick: async () => { try { await api("/api/logout", {}); } catch { /* offline */ } me = null; signIn(); } }, "Sign out")),
    main,
    el("nav", {}, tabs.map(([k, t]) => el("button", { "aria-current": k === name ? "page" : null, onclick: () => show(k), id: "tab-" + k }, icon(k), t))));
  scrollTo(0, 0);
  ({ cameras: showCameras, alerts: showAlerts, attendance: showAttendance, find: showFind })[name](main, ...args);
}

/* ---------------------------------------------------------------- cameras */
async function showCameras(main) {
  const search = el("input", { type: "search", placeholder: "Search cameras…", "aria-label": "Search cameras", oninput: () => draw() }), list = el("div");
  main.replaceChildren(search, list);
  let alive = true, timer = 0;
  stop = () => { alive = false; clearInterval(timer); watcher.disconnect(); };
  const visible = new Set();
  const watcher = new IntersectionObserver(es => es.forEach(e => e.isIntersecting ? visible.add(e.target) : visible.delete(e.target)), { rootMargin: "80px" });
  function draw() {
    const words = search.value.toLowerCase().split(/\s+/).filter(Boolean), groups = new Map();
    cameras.filter(c => words.every(w => (c.name + " " + c.group + " " + c.location).toLowerCase().includes(w)))
      .forEach(c => groups.set(c.group, [...(groups.get(c.group) || []), c]));
    visible.clear(); watcher.disconnect();
    list.replaceChildren(...[...groups].flatMap(([g, cs]) => [
      el("div", { class: "group" }, el("h2", {}, g || "Cameras"), el("button", { onclick: () => watch(cs, 0, true) }, cs.length > 1 ? "Watch all" : "Watch")),
      el("div", { class: "cards" }, cs.map(c => {
        const pic = el("div", { class: "pic" }, icon("cameras"));
        const card = el("button", { class: "card", onclick: () => watch(cs, cs.indexOf(c), false) }, pic, el("p", {}, el("span", { class: "dot" + (c.live ? " on" : "") }), el("span", {}, c.name)));
        card._cam = c; card._pic = pic; watcher.observe(card);
        return card;
      }))]));
    if (!groups.size) list.replaceChildren(el("p", { class: "empty" }, cameras.length ? "No camera has this name." : "No cameras yet."));
  }
  async function stills() {                   // only cameras that are connected anyway
    if (document.hidden) return;
    for (const card of [...visible]) {
      if (!alive) return;
      if (!card._cam.live) continue;
      try {
        const r = await fetch(`/still/${card._cam.id}?w=320`);
        if (r.ok) setPicture(card._pic.querySelector("img") || (card._pic.replaceChildren(el("img", { alt: "" })), card._pic.firstChild), await r.blob());
      } catch { return; }
    }
  }
  try { cameras = await api("/api/cameras"); } catch (e) { list.replaceChildren(problem(e)); return; }
  if (!alive) return;
  draw(); await sleep(150); stills(); timer = setInterval(stills, 5000);
}
function setPicture(img, blob) {
  const old = img.src, url = URL.createObjectURL(blob);
  img.onload = img.onerror = () => { if (old.startsWith("blob:")) URL.revokeObjectURL(old); };
  img.src = url;
}

/* one camera or several, live */
function watch(list, index, many) {
  const per = many ? (innerWidth > 900 ? 9 : innerWidth > 560 || innerWidth > innerHeight ? 4 : 3) : 1;
  let page = many ? 0 : index, on = [];
  const tiles = el("div", { class: "tiles" }), title = el("h2");
  const quality = el("select", { "aria-label": "Picture size", onchange: () => { keep.set("size", quality.value); draw(); } },
    [["320", "Small"], ["640", "Medium"], ["1280", "Large"]].map(([v, t]) => el("option", { value: v }, t)));
  quality.value = keep.get("size", "640");
  const pages = Math.ceil(list.length / per);
  const close = () => { on.forEach(t => t.stop()); box.remove(); removeEventListener("popstate", back); removeEventListener("keydown", keys); if (view === "cameras" && me) show("cameras"); };
  const back = () => close(), keys = e => { if (e.key === "Escape") history.back(); };
  const move = d => { page = (page + d + pages) % pages; draw(); };
  const box = el("div", { class: "live", role: "dialog", "aria-label": "Live picture" },
    el("div", { class: "bar" }, el("button", { onclick: () => history.back() }, "Back"), title,
      pages > 1 && el("button", { "aria-label": "Previous", onclick: () => move(-1) }, "‹"), pages > 1 && el("button", { "aria-label": "Next", onclick: () => move(1) }, "›"), quality), tiles);
  function draw() {
    on.forEach(t => t.stop());
    const cams = list.slice(page * per, page * per + per), n = cams.length;
    const cols = n < 2 ? 1 : innerWidth > innerHeight ? Math.ceil(Math.sqrt(n)) : n > 3 ? 2 : 1;
    tiles.style.gridTemplateColumns = `repeat(${cols}, minmax(0, 1fr))`; tiles.style.gridAutoRows = "minmax(0, 1fr)";
    title.textContent = many ? (list[0].group || "Cameras") + (pages > 1 ? ` (${page + 1} of ${pages})` : "") : cams[0].name;
    on = cams.map(c => tile(c, n > 1 ? Math.min(+quality.value, 640) : +quality.value, n > 1));
    tiles.replaceChildren(...on.map(t => t.node));
  }
  history.pushState({}, ""); addEventListener("popstate", back); addEventListener("keydown", keys);
  document.body.append(box); draw();
}
function tile(cam, width, named) {
  const img = el("img", { alt: cam.name, hidden: true }), state = el("p", { class: "state" }, "Connecting…");
  const node = el("div", { class: "tile" }, img, state, named && el("span", { class: "name" }, cam.name));
  let alive = true, after = 0; const abort = new AbortController();
  (async () => {
    while (alive) {
      if (document.hidden) { await sleep(400); continue; }
      try {
        const r = await fetch(`/frame/${cam.id}?w=${width}&after=${after}`, { signal: abort.signal });
        if (r.status === 200) {
          after = r.headers.get("X-Seq"); setPicture(img, await r.blob()); img.hidden = false; state.hidden = true;
          await sleep(width > 640 ? 70 : 45);
        } else {
          const d = await r.json().catch(() => ({}));
          if (r.status === 401) { signIn("Please sign in again."); return; }
          state.textContent = d.wait || d.error || "No picture."; state.hidden = false;
          if (r.status !== 202) await sleep(3000);
        }
      } catch { if (!alive) return; state.textContent = "No connection to the school's PC."; state.hidden = false; await sleep(2500); }
    }
  })();
  return { node, stop() { alive = false; abort.abort(); if (img.src.startsWith("blob:")) URL.revokeObjectURL(img.src); } };
}

/* ----------------------------------------------------------------- alerts */
async function showAlerts(main) {
  const list = el("div"), older = el("button", { hidden: true, onclick: () => load(true) }, "Older alerts");
  main.replaceChildren(list, older);
  let timer = setInterval(() => !document.hidden && load(false), 15000), first = 0, last = 0, busy = false;
  stop = () => clearInterval(timer);
  function row(a) {
    const r = el("article", { class: `row ${a.severity}${a.done ? " done" : ""}` },
      el("div", { class: "top" }, el("strong", {}, a.type), el("span", { class: "soft small" }, when(a.time))), el("p", {}, a.text));
    const acts = el("div", { class: "acts" });
    if (a.photo) acts.append(el("button", { onclick: ev => { ev.target.remove(); r.append(el("img", { src: `/alertphoto/${a.id}`, alt: "Photo of the alert", onerror: e => e.target.replaceWith(el("p", { class: "soft small" }, "The photo is no longer there.")) })); } }, "Photo"));
    const cam = cameras.find(c => c.name === a.camera);
    if (cam) acts.append(el("button", { onclick: () => watch([cam], 0, false) }, "Live"));
    if (me.operate && !a.done) acts.append(el("button", { onclick: async ev => { ev.target.disabled = true; try { await api(`/api/alerts/${a.id}/ack`, {}); r.classList.add("done"); ev.target.remove(); } catch (e) { alert(e.message); ev.target.disabled = false; } } }, "Dealt with"));
    if (acts.children.length) r.append(acts);
    return r;
  }
  async function load(more) {
    if (busy) return; busy = true;
    try {
      const got = await api("/api/alerts" + (more ? `?before=${last}` : ""));
      if (more) list.append(...got.map(row)); else if (!first) list.replaceChildren(...got.map(row)); else list.prepend(...got.filter(a => a.id > first).map(row));
      if (got.length) { first = Math.max(first, got[0].id); if (more || !last) last = got[got.length - 1].id; }
      if (!list.children.length) list.replaceChildren(el("p", { class: "empty" }, "No alerts."));
      if (more || older.hidden) older.hidden = got.length < 40;
    } catch (e) { if (!first) list.replaceChildren(problem(e)); } finally { busy = false; }
  }
  if (!cameras.length) { try { cameras = await api("/api/cameras"); } catch { /* shown by load */ } }
  load(false);
}

/* ------------------------------------------------------------- attendance */
function showAttendance(main) {
  const t = new Date(), iso = new Date(t - t.getTimezoneOffset() * 6e4).toISOString().slice(0, 10);
  const day = el("input", { type: "date", value: iso, max: iso, "aria-label": "Day", onchange: () => load() }), search = el("input", { type: "search", placeholder: "Name or roll number…", "aria-label": "Search", oninput: () => { clearTimeout(typing); typing = setTimeout(load, 300); } });
  const body = el("div"); let group = null, typing = 0;
  main.replaceChildren(el("div", { class: "tools" }, day, search), body);
  const timer = setInterval(() => !document.hidden && load(), 30000); stop = () => { clearInterval(timer); clearTimeout(typing); };
  async function load() {
    const q = new URLSearchParams({ day: day.value || iso });
    if (search.value.trim()) q.set("q", search.value.trim()); else if (group !== null) q.set("class", group);
    try {
      const d = await api("/api/attendance?" + q), sum = k => d.classes.reduce((n, c) => n + c[k], 0);
      const parts = [el("div", { class: "chips" }, ["Present", "Late", "Leave", "Absent"].map(k => el("span", { class: "chip " + k }, `${k} ${sum(k)}`)), d.off && el("span", { class: "chip" }, d.off))];
      if (d.people) {
        if (!search.value.trim()) parts.push(el("div", { class: "group" }, el("h2", {}, group), el("button", { onclick: () => { group = null; load(); } }, "All classes")));
        parts.push(...d.people.map(p => el("div", { class: "line" }, el("div", {}, p.name, el("div", { class: "soft small" }, [p.class, p.note].filter(Boolean).join(" · "))),
          el("div", { class: "small soft" }, p.in !== "--" ? `${p.in} to ${p.last === "--" ? "…" : p.last}` : ""), el("strong", { class: p.status }, p.status))));
        if (!d.people.length) parts.push(el("p", { class: "empty" }, "Nobody found."));
      } else {
        parts.push(...d.classes.map(c => el("button", { class: "line", onclick: () => { group = c.department; load(); } }, el("div", {}, c.department, el("div", { class: "soft small" }, `${c.Present + c.Late} of ${c.total} here`)), el("strong", {}, c.percent + "%"))));
        if (!d.classes.length) parts.push(el("p", { class: "empty" }, d.off ? "A day off." : "Nobody is enrolled yet."));
      }
      body.replaceChildren(...parts);
    } catch (e) { body.replaceChildren(problem(e)); }
  }
  load();
}

/* ------------------------------------------------------------------- find */
function showFind(main, personId) {
  const search = el("input", { type: "search", placeholder: "Name or roll number…", "aria-label": "Search a person", oninput: () => { clearTimeout(typing); typing = setTimeout(look, 250); } }), body = el("div");
  let typing = 0, timer = 0;
  stop = () => { clearTimeout(typing); clearInterval(timer); };
  main.replaceChildren(search, body);
  const face = (url, cls) => el("img", { class: cls, src: url, alt: "", onerror: e => { e.target.style.visibility = "hidden"; } });
  async function look() {
    clearInterval(timer);
    try {
      const found = await api("/api/people?q=" + encodeURIComponent(search.value));
      body.replaceChildren(...found.map(p => el("button", { class: "line", onclick: () => person(p.id) }, el("div", {}, p.name, el("div", { class: "soft small" }, [p.class, p.number].filter(Boolean).join(" · "))), p.photo && face(`/personphoto/${p.id}`, "face"))));
      if (!found.length) body.replaceChildren(el("p", { class: "empty" }, search.value.trim().length < 2 ? "Type at least two letters." : "Nobody found."));
    } catch (e) { body.replaceChildren(problem(e)); }
  }
  async function person(id) {
    clearInterval(timer);
    const load = async () => {
      try {
        const p = await api("/api/person/" + id), cam = p.last && cameras.find(c => c.id === p.last.id);
        body.replaceChildren(
          el("div", { class: "person" }, p.photo && face(`/personphoto/${p.id}`), el("div", {}, el("h2", {}, p.name), el("p", { class: "soft small" }, [p.class, p.number].filter(Boolean).join(" · ")),
            p.last ? el("p", { class: p.last.now ? "now" : "" }, p.last.now ? `Visible now at ${p.last.camera}` : `Last seen ${when(p.last.time)} at ${p.last.camera}`) : el("p", {}, "Not seen yet."))),
          cam ? el("button", { class: "main", onclick: () => watch([cam], 0, false) }, "Watch this camera") : "", el("div", { class: "group" }, el("h2", {}, "Today")),
          ...p.visits.map(v => el("div", { class: "line" }, el("div", {}, v.camera, el("div", { class: "soft small" }, v.from === v.to ? v.from : `${v.from} to ${v.to}`)), v.photo ? face(`/seenphoto/${v.photo}`, "face") : "")),
          p.visits.length ? "" : el("p", { class: "empty" }, "Not seen today."));
      } catch (e) { body.replaceChildren(problem(e)); }
    };
    if (!cameras.length) { try { cameras = await api("/api/cameras"); } catch { /* shown by load */ } }
    await load(); timer = setInterval(() => !document.hidden && load(), 10000);
  }
  if (personId) person(personId); else body.replaceChildren(el("p", { class: "empty" }, "Who are you looking for?"));
}

api("/api/me").then(d => { me = d; show("cameras"); }).catch(() => { if (!document.querySelector(".signin")) signIn(); });
