// A single selected-project status card for Version and Console. Poll only metadata;
// reading pair contents is reserved for the explicit comparison button.
const API = "/api/storage/migration";
const ACTION_KEYS = {inspect: "storage.action_inspect", budget: "storage.action_budget", busy: "storage.action_busy"};
const INCOMPATIBLE = {phase:"incompatible"};
const UNAVAILABLE = {phase:"unavailable"};
const state = {target:null, path:null, data:null, busy:false, checking:null, compare:false, timer:null, next:0};

function phaseText(t, phase){
  const key = "storage." + phase, label = t(key);
  if (label !== key) return label;
  // The new JS can be served by a backend whose catalogue predates this protocol.
  if (phase === "incompatible") return t("boot.stale_process_why") + t("boot.restart");
  return t(phase === "loading" ? "archive.loading" : "files.lifecycle.unavailable");
}

function draw(ctx, box, project, data, checking){
  box.hidden = !project;
  if (!project) return;
  const {t, el, lang} = ctx;
  const snapshot = JSON.stringify([lang, project.path, project.name, data, checking]);
  if (box.dataset.snapshot === snapshot) return;
  box.dataset.snapshot = snapshot;
  const phase = data?.phase || "loading";
  const active = data?.layout === "local";
  const heading = active ? (phase === "unconfirmed" ? phase : "active")
    : phase === "unconfirmed" ? "unavailable" : phase;
  const at = data?.at ? new Date(data.at * 1000).toLocaleString(lang === "en" ? "en-GB" : "ru-RU") : "";
  const title = t("storage.title", {project:project.name});
  const actionKey = data?.action ? ACTION_KEYS[data.action] : "";
  const card = el("div", {class:"card", style:"padding:var(--sp-4);margin:var(--sp-4) 0;overflow-wrap:anywhere"},
    el("div", {class:"row"},
      el("b", {}, title === "storage.title" ? project.name : title), el("div", {class:"spacer"}),
      active ? el("button", {class:"btn sm", type:"button", disabled:checking ? "" : null,
        onclick: () => refreshStorage(true, project.path)}, t(checking ? "storage.checking" : "storage.compare")) : null),
    el("p", {role:"status"}, phaseText(t, heading)),
    phase === "unconfirmed" && active ? el("p", {class:"muted"}, t("storage.retained")) : null,
    phase === "verified" ? el("p", {class:"muted"}, t("storage.checked", {at})) : null,
    (data?.pairs || []).some(row => row.change.endsWith("_changed"))
      ? el("p", {class:"warnbox"}, t("storage.different")) : null,
    data?.reason ? el("p", {}, data.path ? el("code", {}, data.path) : null, data.path ? ": " : "", data.reason) : null,
    data?.action && actionKey ? el("p", {class:"muted"}, t(actionKey)) : null);
  for (const row of data?.pairs || []){
    card.append(el("div", {class:"list-item"}, el("div", {},
      el("b", {}, t("storage." + row.change)),
      el("div", {}, t("storage.old_path"), el("code", {}, row.old)),
      el("div", {}, t("storage.active_path"), el("code", {}, row.new)))));
  }
  if (data?.tracked?.length){
    card.append(el("div", {class:"warnbox"}, t("storage.tracked"),
      el("ul", {}, ...data.tracked.map(path => el("li", {}, el("code", {}, path))))));
  }
  box.replaceChildren(card);
}

export function showStorage(ctx, box, force=false){
  if (!box || (ctx.view != null && ctx.view !== ctx.id)) return;
  state.target = {ctx, box};
  return refreshStorage(force);
}

export function hideStorage(root){
  if (state.target?.ctx.root !== root) return;
  state.target = null;
  state.compare = false;
  clearTimeout(state.timer);
}

export async function refreshStorage(force=false, comparePath=null){
  const s = state;
  clearTimeout(s.timer);
  const {ctx, box} = s.target || {};
  if (!ctx || (ctx.view != null && ctx.view !== ctx.id)) return;
  const project = ctx.project, path = project?.path || null;
  if (s.path !== path){
    s.path = path;
    s.data = null;
    s.next = 0;
    s.compare = false;
  }
  if (path && comparePath === path && !document.hidden) s.compare = true;
  draw(ctx, box, project, s.data, (path !== null && s.checking === path) || s.compare);
  if (!path || document.hidden || ctx.token === "") return;
  if (s.busy){
    if (force || s.compare) s.next = 0;
    return;
  }
  if (!force && !s.compare && Date.now() < s.next){
    s.timer = setTimeout(() => refreshStorage(true), s.next - Date.now());
    return;
  }
  const compare = s.compare;
  s.compare = false;
  s.busy = true;
  s.next = Infinity; // a refresh requested during this fetch clears the delay
  s.checking = compare ? path : null;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), compare ? 30000 : 4000);
  try {
    const url = compare ? API + "/compare" : API + "?project=" + encodeURIComponent(path);
    const opts = compare ? {method:"POST", body:JSON.stringify({project:path, protocol:1})} : {};
    const reply = await ctx.api(url, {...opts, quiet:true, signal:controller.signal});
    if (s.path === path){
      s.data = reply?.code === "session" ? UNAVAILABLE
        : reply?.protocol !== 1 ? INCOMPATIBLE : reply.error ? UNAVAILABLE : reply;
    }
  } catch {
    if (s.path === path) s.data = UNAVAILABLE;
  } finally {
    clearTimeout(timeout);
    s.busy = false;
    s.checking = null;
    if (s.path === path && s.next !== 0){
      const wait = s.data === INCOMPATIBLE ? 30000 : s.data === UNAVAILABLE ? 10000
        : s.data.phase === "running" ? 1200 : 8000;
      s.next = Date.now() + wait;
    }
  }
  return refreshStorage();
}

globalThis.addEventListener?.("online", () => refreshStorage(true));
globalThis.document?.addEventListener?.("visibilitychange", () => refreshStorage(true));
