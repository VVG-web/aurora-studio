/* Зеркала внешних систем — раздел-модуль.

   Что за зеркала есть, раздел не решает: список даёт реестр подключённых модулей
   источников, а числа — здоровье проекта. Панель ничего не считает сама. */

export function mount(ctx){
  ctx.root.dataset.module = "mirrors";
}

export async function refresh(ctx){
  const {t, el} = ctx;
  const box = ctx.$("#mirrorsBody");
  if (!ctx.project){
    box.innerHTML = "";
    box.append(el("div", {class:"card", style:"padding:24px"}, t("mirrors.pick_project")));
    return;
  }
  // Считается несколько секунд: сказать «нет данных» при выбранном проекте — соврать.
  // Здоровье приходит частями: зеркалам нужны аудит и описания источников.
  if (!ctx.health || !ctx.ui.has(ctx.health, "mirrors") || !ctx.ui.has(ctx.health, "files")){
    box.innerHTML = '<div class="grid metrics">' + '<div class="skel"></div>'.repeat(2) + '</div>';
    return;
  }
  const h = ctx.health;
  const m = h.mirrors || {}, p = ctx.project;
  const src = h.sources || {installed: [], instances: []};
  box.innerHTML = "";
  box.append(sourceCards(ctx, h.source_health || {}));

  if (!src.instances.length)
    box.append(el("div", {class:"warnbox"}, t("mirrors.none")));
  else
    box.append(el("div", {class:"grid", style:"grid-template-columns:repeat(auto-fit,minmax(320px,1fr))"},
      src.instances.map(inst => mirrorCard(ctx, inst, m, src, p))));

  box.append(sourceModules(ctx, src));
  box.append(el("h2", {}, t("mirrors.chain")));
  box.append(el("div", {class:"card"},
    ["sync:audit", "sync:diff", "sync:jira-status", "kit:remap-sources"].map(c => {
      const row = ctx.state.commands.find(x => x.cmd === c);
      if (!row) return null;
      return el("div", {class:"list-item"},
        el("span", {class:"chip mono"}, c),
        el("div", {style:"flex:1", html: ctx.fmt.tick(row.what)}),
        el("button", {class:"btn sm", onclick: () => ctx.openRun(c)}, t("mirrors.run")));
    })));
  if (!p.has_env)
    box.append(el("div", {class:"warnbox"}, t("mirrors.no_env")));
}

function mirrorCard(ctx, inst, m, src, p){
  const {t, el} = ctx;
  // до 1.28 аудит называл разделы по продукту («Jira»), а не по id зеркала («JIRA»)
  const key = Object.keys(m).find(k => k.toLowerCase() === inst.id.toLowerCase());
  const data = m[key], man = src.installed.find(x => x.id === inst.module) || {};
  const tokenOk = !inst.env_prefix || (p.tokens || []).includes(inst.env_prefix);
  const recovery = data && data.status === "recovery-required";
  const site = !recovery && siteCounts(data && data.site);
  const incomplete = Array.isArray(data && data.incomplete) ? data.incomplete.length
    : (Number(data && data.incomplete) || 0);
  const siteBad = !!site && ["orphan", "missing", "collision", "parent", "bad_parent"]
    .some(k => site[k] > 0);
  const bad = data && (data.no_state || data.missing || data.orphan || data.dup_head || siteBad);
  // зеркало без файла состояния сверить не с чем: показываем это прямо, а не нулями
  const numbers = recovery ? el("div", {class:"warnbox", role:"status"}, t("mirrors.recovery_required"))
    : data && data.no_state
    ? el("div", {class:"row"},
        el("span", {class:"chip bad"}, t("mirrors.no_state")),
        el("span", {class:"chip"}, t("mirrors.files", {n: data.files})))
    : data ? el("div", {class:"row"},
        el("span", {class:"chip " + (data.missing ? "bad" : "ok")}, "MISSING " + data.missing),
        el("span", {class:"chip " + (data.orphan ? "bad" : "ok")}, "ORPHAN " + data.orphan),
        data.dup_head ? el("span", {class:"chip bad"}, t("mirrors.dup_head", {n: data.dup_head})) : null,
        incomplete ? el("span", {class:"chip warn"}, t("mirrors.incomplete", {n: incomplete})) : null,
        data.age_days != null ? el("span", {class:"chip"}, t("mirrors.age", {n: data.age_days})) : null)
    : el("div", {class:"chip"}, t("mirrors.empty"));
  const findings = siteChips(ctx, site);
  // Дерево страниц с числом детей и отказами сервера — у команды, которая умеет `--diagnose-tree`
  // (список флагов читается из самой команды, имени модуля здесь нет).
  const cmdRow = (ctx.state.commands || []).find(c => c.cmd === inst.command);
  const hasTree = !!(cmdRow && (cmdRow.flags || []).includes("--diagnose-tree"));
  return el("div", {class:"card", style:"padding:18px"},
    el("div", {class:"row"}, el("b", {}, inst.id + " · " + (inst.title || inst.module)),
      el("span", {class:"chip " + (tokenOk ? "ok" : "warn")},
        tokenOk ? t("mirrors.token_ok") : t("mirrors.token_no"))),
    el("p", {class:"muted", style:"font-size:13px;margin:10px 0"},
      (man.what || "") + " " + t("mirrors.folder", {path: inst.path})),
    numbers,
    findings ? el("div", {class:"row", style:"margin-top:8px", title: t("mirrors.site_hint")}, findings) : null,
    el("div", {class:"row", style:"margin-top:14px"},
      inst.command ? el("button", {class:"btn sm primary", disabled: tokenOk ? null : "",
        onclick: () => ctx.openRun(inst.command)}, t("mirrors.sync")) : null,
      hasTree ? el("button", {class:"btn sm", title: t("mirrors.tree_hint"), disabled: tokenOk ? null : "",
        onclick: () => ctx.openRun(inst.command, ["--diagnose-tree"])}, t("mirrors.tree")) : null,
      el("button", {class:"btn sm", onclick: () => ctx.openRun("sync:audit")}, t("mirrors.audit")),
      bad ? el("span", {class:"chip warn"}, t("mirrors.drifted")) : null,
      inst.kind ? null : el("span", {class:"chip bad"}, t("mirrors.not_installed"))));
}

// Аудит сайта отдаёт семь видов находок; сумма и список — две формы одного ответа.
// Считаем здесь, а не в ядре: панель показывает то, что пришло, и не выдумывает ноль.
function siteCounts(raw){
  if (!raw) return null;
  const items = Array.isArray(raw) ? raw
    : Array.isArray(raw.findings) && raw.findings.length ? raw.findings
    : (raw.summary && typeof raw.summary === "object") ? raw.summary : raw;
  const out = {};
  if (Array.isArray(items)){
    for (const f of items){
      const kind = String((f && (f.kind || f.type || f.code))
        || (typeof f === "string" ? f : "")).toLowerCase();
      if (kind) out[kind] = (out[kind] || 0) + 1;
    }
    return out;
  }
  if (typeof items !== "object") return null;
  for (const [key, value] of Object.entries(items)){
    const n = typeof value === "number" ? value
      : Array.isArray(value) ? value.length
      : (value && Number.isFinite(value.n)) ? value.n : null;
    if (n !== null) out[String(key).toLowerCase()] = n;
  }
  return out;
}

function siteChips(ctx, counts){
  if (!counts) return null;
  const {t, el} = ctx;
  const names = [
    ["orphan", "mirrors.site_orphan", "bad"],
    ["missing", "mirrors.site_missing", "bad"],
    ["moved", "mirrors.site_moved", "warn"],
    ["collision", "mirrors.site_collision", "bad"],
    ["case", "mirrors.site_case", "warn"],
    ["foreign", "mirrors.site_foreign", "warn"],
    ["parent", "mirrors.site_parent", "bad"],
    ["bad_parent", "mirrors.site_parent", "bad"],
  ];
  const seen = new Set();
  const chips = names.filter(([key]) => {
    if (!counts[key] || counts[key] <= 0 || seen.has(key === "bad_parent" ? "parent" : key)) return false;
    seen.add(key === "bad_parent" ? "parent" : key);
    return true;
  }).map(([key, label, tone]) => el("span", {class:"chip " + tone}, t(label, {n: counts[key]})));
  return chips.length ? chips : null;
}

function sourceCards(ctx, sh){
  const {t, el} = ctx;
  const names = Object.keys(sh);
  if (!names.length)
    return el("div", {class:"card", style:"padding:18px;margin-bottom:14px"},
      el("div", {class:"muted"}, t("mirrors.sources_empty")));
  const cards = names.map(name => {
    const v = sh[name];
    // `status: incomplete` — страница ещё не готова; в знаменатель готовности она не входит.
    const incomplete = Array.isArray(v.incomplete) ? v.incomplete.length
      : Math.max(0, Number(v.incomplete) || 0);
    const total = Math.max(0, (Number(v.total) || 0) - incomplete);
    const parsed = Math.min(Number(v.parsed) || 0, total);
    const left = Math.max(0, (Number(v.left) || 0) - incomplete);
    const pct = total ? Math.round(parsed * 100 / total) : 0;
    return ctx.ui.metricCard({
      title: name,
      value: pct + "%",
      sub: t("mirrors.parsed", {parsed, total})
           + (left ? " · " + t("mirrors.waiting", {n: left}) : "")
           + (incomplete ? " · " + t("mirrors.incomplete", {n: incomplete}) : "")
           + (v.archived ? " · " + t("mirrors.archived", {n: v.archived}) : ""),
      tone: left || incomplete ? "warn" : "",
      hint: t("mirrors.parsed_hint"),
      go: left ? ctx.ui.goRoute("update", t("mirrors.update_base")) : null});
  });
  return el("div", {},
    el("h2", {style:"margin-top:0"}, t("mirrors.became_knowledge")),
    el("div", {class:"grid metrics", style:"margin-bottom:18px"}, ...cards));
}

function sourceModules(ctx, src){
  const {t, el} = ctx;
  const on = new Set(src.instances.map(i => i.module));
  const rows = src.installed.map(man => {
    const check = el("input", {type:"checkbox", checked: on.has(man.id) ? "" : null});
    check.dataset.module = man.id;
    return el("label", {class:"list-item", style:"cursor:pointer"}, check,
      el("div", {style:"flex:1"},
        el("b", {}, man.title || man.id),
        el("div", {class:"muted", style:"font-size:12px"},
          `${man.kind} · ${man.mirror.default_path} · ${man.what || ""}`)),
      el("span", {class:"chip mono"}, man.id));
  });
  const wrap = el("div", {class:"card"}, ...rows);
  const save = el("button", {class:"btn sm primary"}, t("mirrors.save_choice"));
  save.onclick = async () => {
    const picked = [...wrap.querySelectorAll("input[type=checkbox]")]
      .filter(b => b.checked).map(b => b.dataset.module);
    const r = await ctx.api("/api/sources", {method:"POST", body: JSON.stringify(
      {project: ctx.project.path, modules: picked})});
    if (!r || r.error) return;
    ctx.toast(t("mirrors.saved"), "ok");
    await ctx.reloadHealth();
    await refresh(ctx);
  };
  return el("div", {},
    el("h2", {}, t("mirrors.modules")),
    el("p", {class:"muted", style:"font-size:13px;margin:0 0 10px"}, t("mirrors.modules_about")),
    wrap, el("div", {class:"row", style:"margin-top:12px"}, save));
}

// Здоровье выбранного проекта пришло по частям: раздел перерисовывается на это событие ядра.
export const refreshOn = ["health"];
// Скрытый раздел не перерисовывается: при открытии refresh придёт сам, а чужих побочных действий в нём нет.
export const lifecycle = 1;
export default {mount, refresh};
