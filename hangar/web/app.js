"use strict";
// Repo content is untrusted: everything goes in through textContent, never as HTML.

const $ = (id) => document.getElementById(id);
let renderCount = 0;
let me = null; // {name, admin, workspace} while signed in

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (value !== false && value != null) el.setAttribute(key, value === true ? "" : value);
  }
  el.append(...children.flat(Infinity).filter((c) => c != null && c !== false));
  return el;
}

const link = (view, params) => "#" + view + "?" + new URLSearchParams(
  Object.entries(params).filter(([, v]) => v != null && v !== ""));

async function api(name, params, post) {
  const response = post
    ? await fetch("/api/" + name, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(params) })
    : await fetch("/api/" + name + "?" + new URLSearchParams(params));
  const data = await response.json();
  // The session ended (expired, password changed, account removed): back to the sign-in form.
  if (response.status === 401 && me) { me = null; queueMicrotask(render); }
  if (!response.ok) throw new Error(data.error || response.statusText);
  return data;
}

function showError(error) {
  $("error").textContent = error ? error.message : "";
  $("error").hidden = !error;
}

// Run an action from a button or form, with the control disabled meanwhile.
async function act(control, work) {
  showError(null);
  control.disabled = true;
  try { await work(); } catch (error) { showError(error); } finally { control.disabled = false; }
}

const button = (label, work, kind) =>
  h("button", { type: "button", class: kind, onclick: (e) => act(e.currentTarget, work) }, label);
const copyButton = (text, kind) => button("Copy", () => navigator.clipboard.writeText(text), kind);

function form(fields, submitLabel, work) {
  // The third entry of a field is true for a text area, or an input type such as "password".
  const inputs = fields.map(([name, placeholder, kind]) =>
    h(kind === true ? "textarea" : "input",
      { name, placeholder, "aria-label": placeholder, type: typeof kind === "string" && kind }));
  const submit = h("button", { class: "primary" }, submitLabel);
  return h("form", {
    class: "panel form",
    onsubmit: (e) => {
      e.preventDefault();
      const values = Object.fromEntries(inputs.map((i) => [i.name, i.value]));
      act(submit, () => work(values));
    },
  }, inputs, h("div", null, submit));
}

const relative = new Intl.RelativeTimeFormat("en", { numeric: "auto" });
function ago(iso) {
  if (!iso) return "";
  const seconds = (new Date(iso) - Date.now()) / 1000;
  const [unit, size] = [["year", 31536000], ["month", 2592000], ["week", 604800], ["day", 86400], ["hour", 3600], ["minute", 60]]
    .find(([, length]) => Math.abs(seconds) >= length) || ["second", 1];
  return relative.format(Math.round(seconds / size), unit);
}

const bytes = (n) => n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(1)} MB`;
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
const empty = (text) => h("div", { class: "empty" }, text);
const rows = (items, fallback, extra) => h("div", { class: "rows " + (extra || "") }, items.length ? items : empty(fallback));
const badge = (state) => h("span", { class: "badge " + (state === "open" ? "open-state" : state) }, state.replace("_", " "));
const chip = (text) => h("span", { class: "chip mono" }, text);
// The same name always gets the same colour.
const hue = (text) => [...(text || "?")].reduce((sum, c) => (sum * 31 + c.codePointAt(0)) % 360, 7);
function avatar(name) {
  const el = h("span", { class: "avatar", "aria-hidden": "true" }, (name || "?").replace(/[^\p{L}\p{N}]/gu, "").slice(0, 2).toUpperCase());
  el.style.setProperty("--hue", hue(name));
  return el;
}
const panel = (title, body) => h("section", { class: "panel" }, h("header", null, title), body);
const section = (title, note) => h("div", { class: "section" }, h("h2", null, title), h("span", { class: "muted mono" }, note));
const counts = (added, removed) => [h("span", { class: "plus mono" }, "+" + added), h("span", { class: "minus mono" }, "-" + removed)];

// Unified diff -> [{name, added, removed, lines: [[kind, oldNumber, newNumber, text]]}]
function parseDiff(diff) {
  const files = [];
  let file = null, oldNo = null, newNo = null;
  const start = (name) => { file = { name, added: 0, removed: 0, lines: [] }; files.push(file); oldNo = newNo = null; };
  for (const line of diff ? diff.replace(/\n$/, "").split("\n") : []) {
    if (line.startsWith("diff --git ")) { start(line.slice(line.indexOf(" b/") + 3)); continue; }
    if (!file) start("changes");
    const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)/.exec(line);
    if (hunk) { oldNo = +hunk[1]; newNo = +hunk[2]; file.lines.push(["hunk", "", "", line]); }
    else if (line === "[diff truncated]") file.lines.push(["meta", "", "", line]);
    else if (oldNo == null) { if (/^(new file|deleted file|rename |Binary files)/.test(line)) file.lines.push(["meta", "", "", line]); }
    else if (line.startsWith("+")) { file.added++; file.lines.push(["add", "", newNo++, line]); }
    else if (line.startsWith("-")) { file.removed++; file.lines.push(["del", oldNo++, "", line]); }
    else if (line.startsWith("\\")) file.lines.push(["meta", "", "", line]);
    else file.lines.push([null, oldNo++, newNo++, line]);
  }
  return files;
}

// `notes(path, kind, cells, row)` may add rows under a line, such as comments.
const numbered = (lines, path, notes) => h("table", null, h("tbody", null, lines.map(([kind, ...cells]) => {
  const row = h("tr", { class: kind }, cells.map((cell, i) =>
    h("td", { class: i < cells.length - 1 ? "ln" : null }, String(cell) || " ")));
  return notes ? [row, notes(path, kind, cells, row)] : row;
})));

const diffView = (files, notes) => files.length
  ? files.map((f) => h("details", { class: "panel diff", open: true },
    h("summary", null, h("span", { class: "mono grow" }, f.name), counts(f.added, f.removed)),
    numbered(f.lines, f.name, notes)))
  : h("div", { class: "panel" }, empty("No changes."));

// A small Markdown reader that builds DOM nodes; nothing is parsed as HTML.
// `wiki` turns a page name into an address; without it, [[Name]] stays as text.
function inline(text, wiki) {
  return text.split(/(`[^`]+`|\*\*[^*]+\*\*|\[\[[^\]]+\]\]|\[[^\]]*\]\([^)\s]+\))/).map((part) => {
    const page = wiki && /^\[\[([^\]]+)\]\]$/.exec(part);
    if (page) return h("a", { href: wiki(page[1].trim()) }, page[1]);
    if (/^`.+`$/.test(part)) return h("code", null, part.slice(1, -1));
    if (/^\*\*.+\*\*$/.test(part)) return h("strong", null, part.slice(2, -2));
    const found = /^\[([^\]]*)\]\(([^)\s]+)\)$/.exec(part);
    if (!found) return part;
    return /^https?:\/\//i.test(found[2])
      ? h("a", { href: found[2], target: "_blank", rel: "noopener noreferrer" }, found[1]) : found[1];
  });
}

function markdown(source, wiki) {
  const lines = source.split("\n"), nodes = [];
  const item = /^\s*([-*]|\d+\.)\s+/, block = /^(```|#{1,6}\s|>|\s*([-*]|\d+\.)\s)/;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const heading = /^(#{1,6})\s+(.*)/.exec(line);
    if (line.startsWith("```")) {
      const code = [];
      while (++i < lines.length && !lines[i].startsWith("```")) code.push(lines[i]);
      nodes.push(h("pre", null, code.join("\n")));
    } else if (heading) {
      nodes.push(h("h" + Math.min(heading[1].length + 1, 6), null, inline(heading[2], wiki)));
    } else if (item.test(line)) {
      const list = h(/^\s*\d/.test(line) ? "ol" : "ul", null);
      for (; i < lines.length && item.test(lines[i]); i++) list.append(h("li", null, inline(lines[i].replace(item, ""), wiki)));
      i--;
      nodes.push(list);
    } else if (line.startsWith(">")) {
      nodes.push(h("blockquote", null, inline(line.replace(/^>\s?/, ""), wiki)));
    } else if (line.trim()) {
      const paragraph = [line];
      while (i + 1 < lines.length && lines[i + 1].trim() && !block.test(lines[i + 1])) paragraph.push(lines[++i]);
      nodes.push(h("p", null, inline(paragraph.join(" "), wiki)));
    }
  }
  return nodes;
}

const COLORS = 8;
function stackPanel(stack) {
  if (!stack || !(stack.languages.length || stack.tools.length)) return null;
  // Widths are set through the CSSOM: the content security policy blocks style attributes.
  const bar = h("div", { class: "langbar" }, stack.languages.map((l, i) => {
    const part = h("span", { class: "lang" + (i % COLORS), title: `${l.name} ${l.percent}%` });
    part.style.width = l.percent + "%";
    return part;
  }));
  return panel(h("strong", null, "Tech stack"), h("div", { class: "form" }, bar,
    h("div", { class: "bar" }, stack.languages.map((l, i) =>
      h("span", null, h("span", { class: "dot lang" + (i % COLORS) }), `${l.name} `, h("span", { class: "muted mono" }, l.percent + "%")))),
    stack.tools.length ? h("div", { class: "bar" }, stack.tools.map(chip)) : null));
}

// Views. Each returns the nodes for <main>.

const starButton = (repo) => button(`${repo.starred ? "★" : "☆"} ${repo.stars}`, async () => {
  await api(repo.starred ? "unstar" : "star", { repo: repo.name }, true);
  await render();
}, "star");

// A repository's languages take several git commands: ask once per push, and only for cards on screen.
const stacks = new Map();
function stackOf(repo) {
  const key = `${repo.name} ${repo.updated}`;
  if (!stacks.has(key)) stacks.set(key, api("stack", { repo: repo.name }).catch(() => { stacks.delete(key); return { languages: [] }; }));
  return stacks.get(key);
}

async function reposView() {
  const repos = (await api("repos", {})).sort((a, b) => b.starred - a.starred); // starred first
  const waiting = new Map(); // card -> fills in its languages
  const seen = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      seen.unobserve(entry.target);
      waiting.get(entry.target)();
    }
  });
  const card = (r) => {
    const langs = h("div", { class: "langbar" });
    const main = h("span", { class: "muted" });
    const el = h("article", { class: "repo-card spot" },
      h("header", null, h("a", { class: "name", href: link("code", { repo: r.name }) }, r.name), starButton(r)),
      h("p", { class: "muted" }, r.description || "No description yet."),
      langs,
      h("div", { class: "meta" }, avatar(r.owner || r.name), h("span", null, r.owner || "no owner"), chip(r.visibility), main,
        h("span", { class: "muted" }, r.updated ? ago(r.updated) : "empty")));
    waiting.set(el, async () => {
      const stack = await stackOf(r);
      langs.replaceChildren(...stack.languages.map((l, i) => {
        const part = h("span", { class: "lang" + (i % 8), title: `${l.name} ${l.percent}%` });
        part.style.flexGrow = l.percent;
        return part;
      }));
      main.textContent = stack.languages.length ? stack.languages[0].name : "";
    });
    seen.observe(el);
    return el;
  };
  const cards = repos.map((r) => [r.name.toLowerCase(), card(r)]);
  const none = h("div", { class: "panel" }, empty(repos.length ? "No repository matches." : "No repositories yet. Create one, then push to it."));
  const draw = (filter) => {
    for (const [name, el] of cards) el.hidden = !name.includes(filter.toLowerCase());
    none.hidden = cards.some(([, el]) => !el.hidden);
  };
  draw("");
  const creator = form([["name", "Repository name"], ["description", "Short description"], ["owner", "Owner: an organisation you own (yourself if empty)"]], "Create", async (v) => {
    if (!v.owner) delete v.owner;
    await api("create_repo", v, true);
    location.hash = link("code", { repo: v.name });
  });
  creator.hidden = true;
  const push = `git remote add origin ${location.origin}/NAME.git\ngit push -u origin main`;
  const latest = repos.map((r) => r.updated).filter(Boolean).sort().pop();
  const stat = (value, label) => h("div", null, h("b", null, String(value)), h("span", null, label));
  return [
    h("section", { class: "stage home-stage" },
      h("h1", null, h("span", null, "Welcome back,"), h("span", null, h("em", null, me.name + "."))),
      h("div", { class: "stats" },
        stat(repos.length, repos.length === 1 ? "repository" : "repositories"),
        stat(repos.filter((r) => r.starred).length, "starred"),
        stat(latest ? ago(latest) : "none yet", "last push"))),
    h("div", { class: "bar" }, h("h2", null, "Repositories"),
      h("button", { type: "button", class: "primary push", onclick: () => { creator.hidden = !creator.hidden; } }, "New repository")),
    creator,
    h("input", { class: "filter", placeholder: "Filter repositories...", "aria-label": "Filter repositories", oninput: (e) => draw(e.target.value) }),
    h("div", { class: "repos" }, cards.map(([, el]) => el)),
    none,
    panel([h("div", { class: "grow" }, h("strong", null, "Push an existing repository"),
      h("div", { class: "muted" }, "Create it here first, then replace NAME.")), copyButton(push)], h("pre", null, push)),
  ];
}

// Hosted repositories: where this one came from, and a button to copy it.
function forkBar(repo, branch, parent) {
  const create = form([["name", `Name of your copy (${repo}-${me.name} if empty)`], ["owner", "Owner: an organisation you own (yourself if empty)"]], "Fork", async (v) => {
    const copy = await api("fork", { repo, ...(v.name && { name: v.name }), ...(v.owner && { owner: v.owner }) }, true);
    location.hash = link("code", { repo: copy.name });
  });
  create.hidden = true;
  return [
    h("div", { class: "bar" },
      parent ? [h("span", { class: "muted" }, "Forked from"), h("a", { class: "mono", href: link("code", { repo: parent }) }, parent),
        h("a", { href: link("list", { repo: parent, kind: "pr", head: `${repo}:${branch}` }) }, "Open a pull request to it")] : null,
      h("a", { class: "push", href: link("forks", { repo }) }, "Forks"),
      h("button", { type: "button", onclick: () => { create.hidden = !create.hidden; } }, "Fork")),
    create,
  ];
}

async function codeView({ repo, ref, path = "" }) {
  const info = await api("repo", { repo });
  const branch = ref || info.default_branch;
  const clone = h("div", { class: "clone push" },
    h("span", { class: "mono muted" }, info.clone_url.startsWith("https") ? "HTTPS" : "HTTP"),
    h("code", null, info.clone_url), copyButton("git clone " + info.clone_url));
  if (!info.branches.length) {
    return [h("div", { class: "bar" }, h("h1", null, repo), clone), panel("This repository is empty. Push to it:",
      h("pre", null, `git remote add origin ${info.clone_url}\ngit push -u origin ${info.default_branch}`))];
  }
  const select = h("select", { class: "mono", "aria-label": "Branch", onchange: (e) => { location.hash = link("code", { repo, ref: e.target.value }); } },
    info.branches.map((b) => h("option", { value: b, selected: b === branch }, b)));
  const parts = path.split("/").filter(Boolean);
  const crumbs = h("span", { class: "mono crumbs" },
    h("a", { href: link("code", { repo, ref: branch }) }, repo),
    parts.map((p, i) => [" / ", h("a", { href: link("code", { repo, ref: branch, path: parts.slice(0, i + 1).join("/") }) }, p)]));
  const search = h("form", { onsubmit: (e) => {
    e.preventDefault();
    location.hash = link("search", { repo, ref: branch, query: e.target.elements.query.value });
  } }, h("input", { name: "query", placeholder: "Search code", "aria-label": "Search code", required: true }));
  const bar = h("div", { class: "bar" }, select, crumbs, search, clone);

  // The path may be a directory or a file.
  let entries;
  try {
    entries = await api("tree", { repo, ref: branch, path });
  } catch (error) {
    if (!path) throw error;
    const file = await api("blob", { repo, ref: branch, path });
    const lines = file.text == null ? [] : file.text.replace(/\n$/, "").split("\n");
    return [bar, panel(
      [h("strong", { class: "mono" }, path),
        h("span", { class: "muted mono grow" }, `${file.text == null ? "" : plural(lines.length, "line") + " · "}${bytes(file.size)}`),
        file.text != null && copyButton(file.text)],
      file.text == null ? empty("Binary or large file.")
        : h("div", { class: "source" }, numbered(lines.map((line, i) => [null, i + 1, line]))))];
  }
  const listing = rows([
    h("div", { class: "row head" }, h("span", { class: "grow" }, "Name"), h("span", null, "Size")),
    ...entries.map((e) => h("div", { class: "row" },
      h("a", { class: "grow mono " + e.type, href: link("code", { repo, ref: branch, path: [path, e.name].filter(Boolean).join("/") }) },
        e.name + (e.type === "dir" ? "/" : "")),
      h("span", { class: "muted mono" }, e.size == null ? "—" : bytes(e.size)))),
  ], "Empty directory.", "files");
  const extra = [];
  const readme = entries.find((e) => e.type === "file" && /^readme(\.md|\.markdown|\.txt)?$/i.test(e.name));
  if (readme) {
    const file = await api("blob", { repo, ref: branch, path: [path, readme.name].filter(Boolean).join("/") });
    if (file.text != null) {
      extra.push(panel(h("strong", { class: "mono" }, readme.name), h("div", { class: "readme" },
        /\.(md|markdown)$/i.test(readme.name) ? markdown(file.text) : h("pre", null, file.text))));
    }
  }
  // The stack is extra information: the page still works if it cannot be read.
  const stack = path ? null : await api("stack", { repo, ref: branch }).catch(() => null);
  const fork = path || repo.includes("/") ? null : forkBar(repo, branch, info.parent);
  return [h("h1", null, repo), info.description ? h("p", { class: "muted" }, info.description) : null, fork, bar, listing, stackPanel(stack), extra];
}

async function searchView({ repo, ref, query = "" }) {
  const results = await api("search", { repo, query, ...(ref && { ref }) });
  return [
    h("h1", null, `Search: ${query}`),
    h("p", { class: "muted" }, plural(results.length, "match").replace("matchs", "matches")),
    rows(results.map((r) => h("div", { class: "row" },
      h("a", { class: "mono", href: link("code", { repo, ref, path: r.path }) }, r.path + (r.line ? ":" + r.line : "")),
      h("span", { class: "grow mono muted" }, r.text))), "Nothing found."),
  ];
}

async function branchesView({ repo }) {
  const info = await api("repo", { repo });
  return [rows(info.branches.map((b) => h("div", { class: "row" },
    h("a", { class: "mono grow", href: link("code", { repo, ref: b }) }, b),
    b === info.default_branch ? chip("default")
      : h("a", { href: link("compare", { repo, base: info.default_branch, head: b }) }, "Compare"))), "No branches yet.")];
}

async function compareView({ repo, base, head }) {
  const result = await api("compare", { repo, base, head });
  const files = parseDiff(result.diff);
  return [
    h("div", { class: "bar" }, h("h1", null, "Compare"), chip(base), h("span", { class: "muted" }, "with"), chip(head),
      h("a", { class: "push", href: link("list", { repo, kind: "pr" }) }, "Open a pull request")),
    rows(result.commits.map((c) => h("div", { class: "row" },
      h("a", { class: "mono", href: link("commit", { repo, sha: c.sha }) }, c.sha.slice(0, 10)),
      h("span", { class: "grow" }, c.subject), h("span", { class: "muted" }, c.author))), "No new commits."),
    section("Diff", plural(files.length, "file")), diffView(files),
  ];
}

const isLive = (status) => ["queued", "running", "in_progress", "pending", "waiting"].includes(status);

async function runsView({ repo }) {
  const local = !repo.includes("/");
  const [runs, info] = await Promise.all([api("runs", { repo }), local ? api("repo", { repo }) : null]);
  const start = async (workflow) => { await api("run_workflow", { repo, ...(workflow && { workflow }) }, true); await render(); };
  const top = [];
  if (!local) {
    top.push(form([["workflow", "Workflow file to dispatch, for example ci.yml"]], "Run workflow", (v) => start(v.workflow)));
  } else if (info.actions) {
    top.push(h("div", { class: "bar" }, button("Run workflows now", () => start(), "primary push")));
  } else {
    top.push(panel(h("strong", null, "Actions are off"), h("div", { class: "form" },
      h("div", null, "Workflows run in Docker containers on the server. You turn them on from a terminal there:"),
      h("pre", null, `hangar actions enable ${repo}`))));
  }
  return [h("h1", null, "Actions"), top, rows(runs.map((r) => h("div", { class: "row" },
    badge(r.status),
    h("a", { class: "grow", href: link("run", { repo, id: r.id }) }, r.workflow),
    h("span", { class: "muted" }, r.event),
    h("span", { class: "mono muted" }, r.branch),
    h("span", { class: "muted mono", title: r.created }, ago(r.created)))), "No runs yet.")];
}

async function runView({ repo, id }) {
  const run = await api("run", { repo, id });
  if (isLive(run.status)) {
    const here = location.hash;
    setTimeout(() => { if (location.hash === here) render(); }, 2000);
  }
  return [
    h("div", { class: "bar" }, h("h1", null, run.workflow), badge(run.status),
      button("Run again", async () => { await api("rerun", { repo, id: run.id }, true); location.hash = link("runs", { repo }); }, "push")),
    h("p", { class: "muted mono" }, `${run.event} · ${run.branch} · ${run.sha.slice(0, 10)} · ${ago(run.created)}`),
    h("div", { class: "panel" }, h("pre", null, run.log || (isLive(run.status) ? "Waiting for output..." : "No output."))),
  ];
}

async function releasesView({ repo }) {
  const releases = await api("releases", { repo });
  const creator = form([["tag", "Tag, for example v1.0.0"], ["title", "Title"], ["notes", "Release notes", true]], "Publish release",
    async (v) => { await api("create_release", { repo, ...v }, true); await render(); });
  creator.hidden = true;
  return [
    h("div", { class: "bar" }, h("h1", null, "Releases"),
      h("button", { class: "primary push", onclick: () => { creator.hidden = !creator.hidden; } }, "New release")),
    creator,
    releases.length ? releases.map((r) => panel(
      [h("strong", null, r.title), chip(r.tag), h("span", { class: "muted mono push", title: r.date }, ago(r.date))],
      h("div", { class: "body" }, r.notes || (r.released ? "No notes." : "A tag without release notes."))))
      : h("div", { class: "panel" }, empty("No releases or tags yet.")),
  ];
}

async function commitsView({ repo, ref }) {
  const commits = await api("log", { repo, ...(ref && { ref }), limit: 100 });
  return [h("h1", null, "History"), h("p", { class: "muted" }, plural(commits.length, "commit")),
    rows(commits.map((c) => h("div", { class: "row" },
      avatar(c.author),
      h("a", { class: "chip mono", href: link("commit", { repo, sha: c.sha }) }, c.sha.slice(0, 8)),
      h("span", { class: "grow" }, c.subject),
      h("span", { class: "muted" }, c.author),
      h("span", { class: "muted mono", title: c.date }, ago(c.date)))), "No commits yet.", "timeline")];
}

async function commitView({ repo, sha }) {
  const c = await api("commit", { repo, sha });
  return [h("h1", null, c.subject), h("p", { class: "muted mono" }, `${c.sha}  ${c.author}  ${ago(c.date)}`), diffView(parseDiff(c.diff))];
}

async function listView({ repo, kind, state = "open", head }) {
  const items = await api("items", { repo, kind, state });
  const noun = kind === "pr" ? "pull request" : "issue";
  const fields = kind === "pr"
    ? [["title", "Title"], ["head", "Branch to merge (fork:branch for a fork)"], ["base", "Into (default branch if empty)"], ["body", "Description", true]]
    : [["title", "Title"], ["labels", "Labels, comma separated"], ["body", "Description", true]];
  const creator = form(fields, "Open " + noun, async (values) => {
    const params = { repo, ...values };
    if (!params.base) delete params.base;
    if (kind === "issue") params.labels = params.labels.split(",").map((l) => l.trim()).filter(Boolean);
    let method = kind === "pr" ? "create_pr" : "create_issue";
    if (kind === "pr" && !repo.includes("/") && params.head.includes(":")) {
      method = "create_fork_pr";
      [params.head_repo, params.head] = params.head.split(":");
    }
    const item = await api(method, params, true);
    location.hash = link("item", { repo, kind, number: item.number });
  });
  creator.hidden = !head; // arriving from a fork: the form is open and filled in
  if (head) creator.elements.head.value = head;
  const states = ["open", "closed", ...(kind === "pr" ? ["merged"] : []), "all"];
  return [
    h("div", { class: "bar" },
      h("h1", null, kind === "pr" ? "Pull requests" : "Issues"),
      h("select", { "aria-label": "State", onchange: (e) => { location.hash = link("list", { repo, kind, state: e.target.value }); } },
        states.map((s) => h("option", { value: s, selected: s === state }, s))),
      h("button", { class: "primary push", onclick: () => { creator.hidden = !creator.hidden; } }, "New " + noun)),
    creator,
    rows(items.map((i) => h("div", { class: "row" },
      badge(i.state),
      h("a", { class: "grow", href: link("item", { repo, kind, number: i.number }) }, i.title),
      h("span", { class: "muted" }, (i.labels || []).join(", ")),
      h("span", { class: "muted mono" }, "#" + i.number),
      h("span", { class: "muted" }, i.author))), `No ${state === "all" ? "" : state + " "}${noun}s.`),
  ];
}

async function itemView({ repo, kind, number }) {
  const item = await api("item", { repo, kind, number });
  const base = { repo, kind, number: item.number };
  const send = async (name, extra) => { await api(name, { ...base, ...extra }, true); await render(); };
  const files = kind === "pr" ? parseDiff(item.diff) : [];
  const total = (key) => files.reduce((sum, f) => sum + f[key], 0);

  const thread = item.comments.map((c) => panel(
    [avatar(c.author), h("strong", null, c.author), c.verdict ? badge(c.verdict) : null, h("span", { class: "muted mono push", title: c.created }, ago(c.created))],
    h("div", { class: "body" }, c.body)));
  const box = h("textarea", { placeholder: "Write a comment", "aria-label": "Comment" });
  // A verdict is about the commit on this page, not one pushed since it loaded.
  const comment = (verdict) => send("comment", { body: box.value, ...(verdict && { verdict, ...(item.head_sha && { sha: item.head_sha }) }) });
  const note = (c, where) => [h("div", { class: "bar" }, avatar(c.author), h("strong", null, c.author), where,
    h("span", { class: "muted mono", title: c.created }, ago(c.created))), h("div", { class: "body" }, c.body)];
  const onLines = item.line_comments || []; // GitHub pull requests have none here
  const lineNotes = (path, kind, [oldLine, newLine], row) => {
    if (kind === "hunk" || kind === "meta") return null;
    const side = kind === "del" ? "old" : "new";
    const line = side === "old" ? oldLine : newLine;
    const under = (...content) => h("tr", { class: "said" }, h("td", { colspan: "3" }, content));
    row.lastChild.prepend(h("button", { type: "button", class: "say", "aria-label": `Comment on line ${line}`, title: "Comment on this line", onclick: () => {
      const text = h("textarea", { placeholder: `Comment on line ${line}`, "aria-label": `Comment on line ${line}` });
      const editor = under(text, h("div", { class: "bar" },
        button("Add comment", async () => { await api("line_comment", { repo, number: item.number, path, side, line, body: text.value, sha: item.head_sha }, true); await render(); }, "primary"),
        button("Cancel", () => editor.remove())));
      row.after(editor);
      text.focus();
    } }, "+"));
    return onLines.filter((c) => !c.outdated && c.path === path && c.side === side && c.line === line).map((c) => under(note(c)));
  };

  const actions = [];
  if (kind === "pr" && item.state === "open") {
    // head_sha: merge only what is on this page, not what was pushed since it loaded.
    const merge = (method) => async () => { await api("merge_pr", { repo, number: item.number, method, ...(item.head_sha && { sha: item.head_sha }) }, true); await render(); };
    const merging = [button("Merge", merge("merge"), "primary"), button("Squash and merge", merge("squash"))];
    for (const each of merging) each.disabled = Boolean(item.merge_blocked);
    // Queueing is allowed while blocked: it lands when it becomes ready.
    const queue = (method) => async () => { await api("queue_pr", { repo, number: item.number, method, ...(item.head_sha && { sha: item.head_sha }) }, true); await render(); };
    const queued = item.queued;
    actions.push(
      item.merge_blocked ? h("div", { class: "blocked" }, `Cannot be merged yet: ${item.merge_blocked}`) : null,
      merging,
      queued === undefined ? null // not a hosted repository
        : queued?.state === "waiting" ? [h("div", { class: "muted" }, `In the merge queue: ${queued.reason || "lands on the next pass"}`),
          button("Remove from queue", async () => { await api("dequeue_pr", { repo, number: item.number }, true); await render(); })]
          : [queued ? h("div", { class: "blocked" }, `Dropped from the queue: ${queued.reason}`) : null,
            h("div", { class: "pair" }, button("Merge when ready", queue("merge")), button("Squash when ready", queue("squash")))],
      h("div", { class: "pair" }, button("Approve", () => comment("approve")), button("Request changes", () => comment("request_changes"))));
  }
  if (item.state !== "merged") {
    actions.push(item.state === "open"
      ? button("Close", () => send("set_state", { state: "closed" }), "danger")
      : button("Reopen", () => send("set_state", { state: "open" })));
  }

  const side = [actions.length ? h("div", { class: "panel form" }, actions) : null];
  if (item.from_fork && item.state === "open") {
    side.push(h("div", { class: "panel form" }, h("h2", null, "From a fork"),
      h("div", { class: "muted" }, "Its owner can push more until you merge."),
      item.merge_runs_actions ? h("div", null, "Actions are on: merging runs this branch's workflows in a container on the server. Read the diff first, including .github/workflows.") : null));
  }
  if (item.checks && item.checks.length) {
    side.push(h("div", { class: "panel form" }, h("h2", null, "Checks"), item.checks.map((c) =>
      h("div", { class: "bar" }, badge(c.status), h("a", { href: link("run", { repo, id: c.id }) }, c.workflow),
        h("span", { class: "muted" }, c.event)))));
  }
  const moved = onLines.filter((c) => c.outdated);
  if (kind === "pr") {
    const output = h("div", null);
    const ask = (task) => async () => {
      const result = await api("ai", { repo, number: item.number, task }, true);
      output.replaceChildren(panel("Claude", h("div", { class: "body" }, result.text)),
        button("Post as comment", () => send("comment", { body: result.text })));
    };
    side.push(h("div", { class: "panel form" }, h("h2", null, "AI assist"),
      button("Summarize", ask("summarize")), button("Review with Claude", ask("review")),
      h("div", { class: "muted note" }, "The diff for this pull request is sent to Anthropic when you use AI assist."), output));
  }

  return [
    h("div", { class: "bar" }, h("h1", null, item.title), h("span", { class: "muted mono number" }, "#" + item.number)),
    h("div", { class: "bar status" }, badge(item.state),
      item.head ? [chip(item.from_fork ? `${item.head_repo || "removed fork"}:${item.head}` : item.head), h("span", { class: "muted" }, "into"), chip(item.base)] : null,
      files.length ? [h("span", { class: "muted" }, "· " + plural(files.length, "file") + " changed"), counts(total("added"), total("removed"))] : null),
    h("div", { class: "split" },
      h("div", null,
        panel([avatar(item.author), h("strong", null, item.author), h("span", { class: "muted" }, "opened this " + (kind === "pr" ? "pull request" : "issue")),
          h("span", { class: "muted mono push", title: item.created }, ago(item.created))],
        h("div", { class: "body" }, item.body || "No description.")),
        thread.length ? section("Activity & reviews", plural(thread.length, "comment")) : null,
        thread,
        h("div", { class: "panel form" }, box, h("div", null, button("Comment", () => comment()))),
        moved.length ? [section("Comments on lines that have changed", plural(moved.length, "comment")),
          moved.map((c) => h("div", { class: "panel form" }, note(c, chip(`${c.path}:${c.line}`)), h("pre", null, c.text)))] : null,
        kind === "pr" ? [section("Diff", plural(files.length, "file")), diffView(files, item.line_comments && lineNotes)] : null),
      h("aside", { class: "side" }, side)),
  ];
}

function loginView() {
  return [h("section", { class: "stage login-stage" },
    h("div", null,
      h("h1", null, h("span", null, "Every branch"), h("span", null, "lands ", h("em", null, "at home."))),
      h("p", { class: "sub" }, "Your own code hosting: pull requests, issues, Actions and your git folders, on your machine.")),
    h("div", { class: "login" }, h("h2", null, "Sign in"),
      form([["name", "User name"], ["password", "Password", "password"]], "Sign in", async (v) => {
        me = await api("login", v, true);
        shownHash = null;
        await render();
      }),
      h("p", { class: "muted" }, "Accounts are made from a terminal: python -m hangar user add NAME")))];
}

async function tokensView() {
  const tokens = await api("tokens", {});
  const fresh = h("div", null);
  const creator = form([["name", "Name, for example laptop"]], "Create token", async (v) => {
    const { token } = await api("create_token", v, true);
    await render();
    $("main").querySelector(".fresh").append(panel(
      [h("strong", null, "Copy it now: it is not shown again"), copyButton(token, "push")], h("pre", null, token)));
  });
  fresh.className = "fresh";
  return [
    h("h1", null, "Access tokens"),
    h("p", { class: "muted" }, "When git asks for a password, use a token. Your sign-in password does not work there."),
    creator, fresh,
    rows(tokens.map((t) => h("div", { class: "row" },
      h("span", { class: "grow" }, t.name),
      h("span", { class: "muted" }, "created " + ago(t.created)),
      h("span", { class: "muted" }, t.last_used ? "used " + ago(t.last_used) : "never used"),
      button("Revoke", async () => { await api("revoke_token", { id: t.id }, true); await render(); }, "danger"))),
    "No tokens yet."),
  ];
}

async function projectsView({ repo }) {
  const projects = await api("projects", { repo });
  return [
    h("h1", null, "Projects"),
    form([["title", "New board, for example Sprint 1"]], "Create board", async (v) => {
      const board = await api("create_project", { repo, ...v }, true);
      location.hash = link("board", { repo, id: board.id });
    }),
    rows(projects.map((p) => h("div", { class: "row" },
      h("a", { class: "grow", href: link("board", { repo, id: p.id }) }, p.title),
      h("span", { class: "muted" }, plural(p.cards, "card")))), "No boards yet."),
  ];
}

const COLUMNS = [["todo", "To do"], ["doing", "In progress"], ["done", "Done"]];

async function boardView({ repo, id }) {
  const board = await api("project", { repo, id });
  const change = async (name, extra) => { await api(name, { repo, id: board.id, ...extra }, true); await render(); };
  const card = (c, index) => h("div", { class: "card" },
    c.number == null ? h("div", null, c.note)
      : h("div", null, h("a", { href: link("item", { repo, kind: c.kind, number: c.number }) }, `#${c.number} ${c.title}`), " ", badge(c.state)),
    h("div", { class: "bar" },
      index > 0 && button("←", () => change("move_card", { card: c.id, column: COLUMNS[index - 1][0] })),
      index < 2 && button("→", () => change("move_card", { card: c.id, column: COLUMNS[index + 1][0] })),
      button("Remove", () => change("remove_card", { card: c.id }), "danger push")));
  return [
    h("div", { class: "bar" }, h("h1", null, board.title),
      button("Delete board", async () => { await api("delete_project", { repo, id: board.id }, true); location.hash = link("projects", { repo }); }, "danger push")),
    form([["number", "Issue or pull request number"], ["note", "or a note"]], "Add to To do", (v) =>
      change("add_card", v.number ? { number: v.number } : { note: v.note })),
    h("div", { class: "board" }, COLUMNS.map(([key, title], index) =>
      h("section", { class: "column" }, h("h2", null, `${title} · ${board.columns[key].length}`),
        board.columns[key].map((c) => card(c, index))))),
  ];
}

const select = (label, options, value) => h("select", { "aria-label": label },
  options.map((o) => h("option", { value: o, selected: o === value }, o)));

async function packagesView({ repo }) {
  const packages = await api("packages", { repo });
  const remove = async (p) => {
    if (!confirm(`Delete ${p.name} ${p.version}, with all its files?`)) return;
    await api("delete_package", { repo, name: p.name, version: p.version }, true);
    await render();
  };
  const example = `curl -u YOUR-NAME:YOUR-TOKEN -T FILE ${location.origin}/packages/${repo}/NAME/VERSION/FILENAME`;
  return [
    h("h1", null, "Packages"),
    h("p", { class: "muted" }, "Files published as a name and a version. A published file never changes. Publish with an access token:"),
    h("div", { class: "panel form" }, h("code", null, example)),
    rows(packages.map((p) => h("div", { class: "row" },
      h("a", { class: "grow mono", href: `/packages/${repo}/${p.name}/${p.version}/${p.filename}`, download: p.filename }, p.filename),
      h("span", { class: "mono" }, `${p.name} ${p.version}`), h("span", { class: "muted" }, `${bytes(p.size)} · ${p.author} · ${ago(p.created)}`),
      button("Delete", () => remove(p), "danger"))), "Nothing published yet."),
  ];
}

// Off by default: turning it on makes these files readable without signing in.
async function pagesPanel(repo) {
  const site = await api("pages_settings", { repo });
  const branch = h("input", { "aria-label": "Branch to publish", value: site.branch, placeholder: "Branch" });
  const folder = h("input", { "aria-label": "Folder to publish", value: site.folder, placeholder: "Folder, such as docs (empty for the whole branch)" });
  const set = async (enabled) => {
    if (enabled && !confirm("Publish these files? Anyone who can reach this server can read them without signing in, also if the repository is private.")) return;
    await api("set_pages", { repo, enabled, branch: branch.value.trim(), folder: folder.value.trim() }, true);
    await render();
  };
  return panel(h("strong", null, "Pages"), h("div", { class: "form" },
    h("div", { class: "muted" }, "Serve a branch as a web site. The published files are readable without signing in."),
    !site.enabled ? null : site.url ? h("a", { class: "mono", href: site.url, target: "_blank", rel: "noopener" }, site.url)
      : h("div", { class: "muted" }, "Nothing is served yet: this server has no address for Pages."),
    branch, folder,
    h("div", { class: "bar" }, button(site.enabled ? "Update" : "Publish", () => set(true)),
      site.enabled ? button("Turn off", () => set(false), "danger") : null)));
}

async function protectionPanel(repo) {
  const [rules, info] = await Promise.all([api("protections", { repo }), api("repo", { repo })]);
  const change = async (name, params) => { await api(name, { repo, ...params }, true); await render(); };
  const branch = select("Branch to protect", info.branches, info.default_branch);
  const approvals = select("Approvals needed", ["0", "1", "2", "3", "4", "5", "6"], "0");
  const checks = h("input", { type: "checkbox" });
  return panel(h("strong", null, "Branch protection"), h("div", { class: "form" },
    h("div", { class: "muted" }, "A protected branch changes only by merging a pull request: pushes to it are refused, for everyone."),
    rules.map((r) => h("div", { class: "bar" }, chip(r.branch),
      h("span", { class: "muted grow" }, [r.approvals ? plural(r.approvals, "approval") : null, r.checks ? "passing checks" : null].filter(Boolean).join(", ") || "pull requests only"),
      button("Remove", () => change("unprotect", { branch: r.branch }), "danger"))),
    info.branches.length ? [branch, h("label", null, "Approvals needed from others ", approvals),
      h("label", null, checks, " Require passing checks (pull requests from forks never run any)"),
      h("div", null, button("Protect", () => change("protect", { branch: branch.value, approvals: Number(approvals.value), checks: checks.checked })))]
      : h("div", { class: "muted" }, "Push a branch first.")));
}

// For owners only: the server refuses anyone else.
function dangerPanel(repo) {
  const newName = h("input", { placeholder: "New name", "aria-label": "New repository name" });
  const typed = h("input", { placeholder: `Type ${repo} to delete it`, "aria-label": "Repository name, to confirm deleting" });
  return panel(h("strong", null, "Rename or delete"), h("div", { class: "form" },
    h("div", { class: "muted" }, "Clones keep the old address until they are pointed at the new one."), newName,
    h("div", null, button("Rename", async () => {
      const renamed = await api("rename_repo", { repo, new_name: newName.value.trim() }, true);
      location.hash = link("settings", { repo: renamed.name });
    })),
    h("div", { class: "muted" }, "Deleting removes its issues, pull requests, packages and site. The git folder, wiki included, is kept in Hangar's trash folder on the server."), typed,
    h("div", null, button("Delete repository", async () => {
      await api("delete_repo", { repo, confirm: typed.value }, true);
      location.hash = "#repos";
    }, "danger"))));
}

// Many pull requests: what waits to land, what has landed, and what it takes to keep up.
async function flowView({ repo }) {
  const f = await api("flow", { repo });
  const landed = f.days.reduce((sum, d) => sum + d.merged, 0);
  const most = Math.max(1, ...f.days.map((d) => d.merged));
  const chart = h("div", { class: "chart", role: "img", "aria-label": `Merged in each of the last ${f.days.length} days, ${landed} in all` },
    f.days.map((d) => {
      const bar = h("i", { title: `${d.day}: ${d.merged}` });
      bar.style.setProperty("--h", `${(100 * d.merged) / most}%`);
      return bar;
    }));
  const stat = (value, label) => h("div", null, h("b", null, String(value)), h("span", null, label));
  const drop = (e) => button("Remove", async () => { await api("dequeue_pr", { repo, number: e.number }, true); await render(); });
  const title = (p) => h("a", { class: "grow", href: link("item", { repo, kind: "pr", number: p.number }) }, `#${p.number} ${p.title}`);

  const picks = [];
  const squash = h("input", { type: "checkbox" });
  const waitingToBeQueued = f.unqueued.map((p) => {
    const pick = p.sha ? h("input", { type: "checkbox", "aria-label": `Select #${p.number}` }) : null;
    if (pick) picks.push({ pick, p });
    return h("div", { class: "row" }, pick || h("span", { class: "chip" }, p.from_fork ? "fork" : "no branch"), title(p),
      h("span", { class: "muted mono" }, p.from_fork ? "read it, then queue it from its page" : p.author));
  });
  const queueSelected = async () => {
    const chosen = picks.filter(({ pick }) => pick.checked);
    if (!chosen.length) throw new Error("Tick the pull requests to queue first.");
    const refused = [];
    for (const { p } of chosen) { // one at a time, so that one refusal does not stop the rest
      try {
        await api("queue_pr", { repo, number: p.number, sha: p.sha, method: squash.checked ? "squash" : "merge" }, true);
      } catch (error) { refused.push(`#${p.number}: ${error.message}`); }
    }
    await render();
    if (refused.length) showError(new Error(refused.join("; ")));
  };

  const perDay = h("input", { type: "number", min: "1", value: "1000", "aria-label": "Pull requests a day" });
  const minutes = h("input", { type: "number", min: "0", step: "0.5", value: "5", "aria-label": "Minutes per check run" });
  const answer = h("p", { class: "muted", "aria-live": "polite" });
  const work = () => {
    const n = Math.max(1, Number(perDay.value) || 1);
    const each = Math.max(0, Number(minutes.value) || 0);
    const jobs = Math.max(1, Math.ceil((n * each) / 1440));
    answer.textContent = `One has to land every ${(86400 / n).toFixed(1)} seconds, day and night. Checking each one takes ${plural(jobs, "job")} running at once: hangar serve --jobs ${jobs}`;
  };
  perDay.addEventListener("input", work);
  minutes.addEventListener("input", work);
  work();

  const rule = (ok, what, detail) => h("div", { class: "row" }, h("span", { class: "mark " + (ok ? "on" : "off"), "aria-label": ok ? "on" : "not set up" }, ok ? "✓" : "–"),
    h("div", { class: "grow wraps" }, h("strong", null, what), h("div", { class: "muted" }, detail)));
  const guarded = f.rules.map((r) => r.branch).join(", ");
  const checked = f.rules.some((r) => r.checks);

  return [
    h("div", { class: "bar" }, h("h1", null, "Flow")),
    h("p", { class: "muted" }, "Landing many pull requests without anyone clicking Merge."),
    h("section", { class: "panel pad" },
      h("div", { class: "stats" }, stat(f.days.at(-1).merged, "merged today"), stat(landed, `in ${f.days.length} days`),
        stat(f.open, "open"), stat(f.waiting, "waiting to land")),
      chart,
      h("div", { class: "bar axis muted mono" }, h("span", { class: "grow" }, f.days[0].day), h("span", null, "today (UTC)"))),
    section("Merge queue", plural(f.waiting, "pull request") + (f.waiting > f.queue.length ? `, first ${f.queue.length} shown` : "")),
    rows(f.queue.map((e, i) => h("div", { class: "row" }, h("span", { class: "chip mono" }, String(i + 1)), title(e),
      h("span", { class: "muted wraps" }, e.reason || "lands on the next pass"), e.method === "squash" ? chip("squash") : null, drop(e))),
      "Nothing is waiting."),
    f.dropped.length ? [section("Dropped", "fix, then queue again"),
      rows(f.dropped.map((e) => h("div", { class: "row" }, badge("dropped"), title(e), h("span", { class: "muted wraps" }, e.reason), drop(e))), "")] : null,
    section("Not queued", plural(f.unqueued_total, "open pull request") + (f.unqueued_total > f.unqueued.length ? `, first ${f.unqueued.length} shown` : "")),
    f.unqueued.length ? h("div", { class: "bar" },
      button("Select all", async () => { const all = picks.every(({ pick }) => pick.checked); picks.forEach(({ pick }) => { pick.checked = !all; }); }),
      h("label", null, squash, " Squash"), button("Add to merge queue", queueSelected, "primary")) : null,
    rows(waitingToBeQueued, "Nothing else to queue."),
    section("Keeping up", "what this repository has switched on"),
    rows([
      rule(f.rules.length > 0, "A protected base branch", f.rules.length ? `${guarded}: changes only through pull requests.` : "Anyone with write access can push past the queue. Protect the branch in Settings."),
      rule(f.actions && checked, "Required checks", f.actions && checked ? "A pull request lands only when its own runs pass." : "Turn Actions on and require passing checks, so that broken changes are dropped without a person looking."),
      rule(true, "One run for the new tip", "After a batch lands, the workflows run once for the branch, not once per merge. Older runs still waiting are skipped."),
      rule(true, "Conflicts stay out of the way", "A pull request that conflicts is dropped with the reason and the next one lands."),
    ], ""),
    f.tip ? h("div", { class: "bar" }, h("span", { class: "muted" }, "Latest run of a landed branch"), badge(f.tip.status),
      h("a", { href: link("run", { repo, id: f.tip.id }) }, f.tip.workflow)) : null,
    section("What would it take?", "a rough sum"),
    h("section", { class: "panel form" },
      h("div", { class: "bar" }, h("label", null, "Pull requests a day ", perDay), h("label", null, "Minutes per check run ", minutes)),
      answer,
      h("p", { class: "muted" }, "Small changes matter most: they conflict less, are quicker to review and are easier to undo. Hangar is git on one machine, so the very largest teams need more than this: ",
        h("a", { href: "https://www.anthropic.com/engineering/redesigning-source-control", target: "_blank", rel: "noreferrer" }, "Anthropic describes replacing git"),
        " to pass 30,000 merged changes a day.")),
  ];
}

async function settingsView({ repo }) {
  const access = await api("access", { repo });
  const change = async (name, extra) => { await api(name, { repo, ...extra }, true); await render(); };
  const visibility = select("Visibility", ["private", "internal"], access.visibility);
  visibility.addEventListener("change", () => act(visibility, () => change("set_visibility", { visibility: visibility.value })));
  const role = select("Role", ["read", "write", "admin"], "read");
  return [
    h("h1", null, "Settings"),
    panel(h("strong", null, "Visibility"), h("div", { class: "form" }, visibility,
      h("div", { class: "muted" }, "Internal: every account on this server can read it. Nothing is visible without signing in."))),
    panel(h("strong", null, `Owner: ${access.owner || "none"}`), form([["owner", "Move to user or organisation"]], "Move", (v) => change("set_owner", v))),
    await protectionPanel(repo),
    await pagesPanel(repo),
    section("Collaborators", plural(access.collaborators.length, "person").replace("persons", "people")),
    rows(access.collaborators.map((c) => h("div", { class: "row" },
      h("span", { class: "grow mono" }, c.user), chip(c.role),
      button("Remove", () => change("revoke", { user: c.user }), "danger"))), "No collaborators."),
    (() => {
      const add = form([["user", "User name"]], "Add or change", (v) => change("grant", { user: v.user, role: role.value }));
      add.prepend(role);
      return add;
    })(),
    dangerPanel(repo),
  ];
}

async function orgsView() {
  const orgs = await api("orgs", {});
  return [
    h("h1", null, "Organisations"),
    form([["name", "New organisation name"]], "Create organisation", async (v) => {
      await api("create_org", v, true);
      location.hash = link("org", v);
    }),
    rows(orgs.map((o) => h("div", { class: "row" },
      h("a", { class: "grow mono", href: link("org", { name: o.name }) }, o.name),
      o.role ? chip(o.role) : null)), "You are not in any organisation."),
  ];
}

async function orgView({ name }) {
  const org = await api("org", { name });
  const change = async (method, extra) => { await api(method, { org: org.name, ...extra }, true); await render(); };
  const role = select("Role", ["member", "owner"], "member");
  const add = form([["user", "User name"]], "Add or change", (v) => change("set_member", { user: v.user, role: role.value }));
  add.prepend(role);
  return [
    h("h1", null, org.name),
    h("p", { class: "muted" }, "Owners control its repositories and members. Members can read its repositories."),
    rows(org.members.map((m) => h("div", { class: "row" },
      h("span", { class: "grow mono" }, m.user), chip(m.role),
      button("Remove", async () => {
        await api("remove_member", { org: org.name, user: m.user }, true);
        // Having left, this page is no longer ours to see.
        if (m.user === me.name) location.hash = "#orgs"; else await render();
      }, "danger"))), "No members."),
    add,
  ];
}

async function forksView({ repo }) {
  const forks = await api("forks", { repo });
  return [h("h1", null, "Forks"), rows(forks.map((f) => h("div", { class: "row" },
    h("a", { class: "grow mono", href: link("code", { repo: f.name }) }, f.name),
    h("span", { class: "muted" }, f.owner || "no owner"),
    h("span", { class: "muted mono" }, ago(f.updated)))), "No forks that you can see.")];
}

const newPageForm = (repo) => form([["page", "New page name, for example Home"]], "New page", async (v) => {
  location.hash = link("wikiedit", { repo, page: v.page.trim() });
});

async function wikiView({ repo, page, revision }) {
  const pages = await api("pages", { repo });
  const name = page || (pages.find((p) => p.page.toLowerCase() === "home") || pages[0] || {}).page;
  const index = rows(pages.map((p) => h("div", { class: "row" },
    h("a", { class: "grow", href: link("wiki", { repo, page: p.page }) }, p.page))), "No pages yet.");
  if (!name) return [h("h1", null, "Wiki"), newPageForm(repo), index];
  const doc = await api("page", { repo, page: name, ...(revision && { revision }) });
  return [
    h("div", { class: "bar" }, h("h1", null, doc.page),
      revision ? h("span", { class: "muted mono" }, "as of " + revision.slice(0, 10)) : null,
      h("a", { class: "push", href: link("wikiedit", { repo, page: doc.page }) }, "Edit"),
      button("Delete", async () => { await api("delete_page", { repo, page: doc.page }, true); location.hash = link("wiki", { repo }); await render(); }, "danger")),
    h("div", { class: "split" },
      h("div", null, h("div", { class: "panel" }, h("div", { class: "readme" },
        markdown(doc.body, (other) => link("wiki", { repo, page: other }))))),
      h("aside", { class: "side" }, index, newPageForm(repo),
        panel(h("strong", null, "History"), h("div", null, doc.history.map((c) => h("div", { class: "row" },
          h("a", { class: "grow", href: link("wiki", { repo, page: doc.page, revision: c.sha }) }, ago(c.date)),
          h("span", { class: "muted" }, c.author))))))),
  ];
}

async function wikiEditView({ repo, page }) {
  let doc = null;
  try { doc = await api("page", { repo, page }); } catch (error) { if (!error.message.startsWith("no such page")) throw error; }
  const text = h("textarea", { class: "page", "aria-label": "Page text" }, doc ? doc.body : "");
  return [
    h("h1", null, doc ? `Edit ${doc.page}` : `New page: ${page}`), text,
    h("div", { class: "bar" }, button("Save", async () => {
      // base: the version this edit started from, so that another person's save is not lost.
      const saved = await api("save_page", { repo, page, body: text.value, base: doc ? doc.blob : "" }, true);
      location.hash = link("wiki", { repo, page: saved.page });
    }, "primary"), h("a", { href: link("wiki", { repo }) }, "Cancel")),
    h("p", { class: "muted" }, "Markdown. Link to another page with [[Page name]]."),
  ];
}

// The git workspace: your own folders on this computer, added from a terminal.
async function workspacesView() {
  const folders = await api("ws_list", {});
  return [
    h("h1", null, "Workspace"),
    h("p", { class: "muted" }, "Folders on this computer. Add one from a terminal: python -m hangar workspace add FOLDER --user YOUR-NAME. Git runs a folder's own hooks as you, so add only folders you trust."),
    rows(folders.map((f) => h("div", { class: "row" },
      h("a", { class: "grow mono", href: link("ws", { id: f.id }) }, f.path),
      f.error ? h("span", { class: "minus" }, f.error)
        : [chip(f.branch || "detached"), h("span", { class: "muted" }, plural(f.changes, "change"))])),
    "No folders added yet."),
  ];
}

const drafts = {}; // commit messages being written, kept while the page redraws

// Claude only suggests. First it shows exactly what would be sent; `use` gets the answer.
function askClaude(label, params, use) {
  if (!me.admin) return null;
  const holder = h("div");
  const start = button(label, async () => {
    const asked = params();
    const preview = await api("ws_ai_preview", asked, true);
    holder.replaceChildren(h("div", { class: "panel form" },
      h("p", null, `This is what would be sent to Claude: ${preview.content.length.toLocaleString()} characters`,
        preview.files.length ? ` from ${plural(preview.files.length, "file")}: ${preview.files.join(", ")}.` : "."),
      preview.skipped.length ? h("p", { class: "muted" }, `Left out: ${preview.skipped.join(", ")}`) : null,
      h("details", null, h("summary", null, "Read all of it"), h("pre", { class: "source sent" }, preview.content)),
      h("div", { class: "bar" },
        button("Send to Claude", async () => {
          const answer = await api("ws_ai", { ...asked, seen: preview.seen }, true);
          holder.replaceChildren();
          use(answer.text, holder);
        }, "primary"),
        button("Cancel", () => holder.replaceChildren()))));
  });
  return [h("div", null, start), holder];
}

// An answer with nowhere of its own to go: editable, to copy from.
function answerBox(text, holder) {
  const area = h("textarea", { class: "page", "aria-label": "Claude's suggestion" }, text);
  holder.replaceChildren(h("div", { class: "panel form" }, h("p", { class: "muted" }, "Claude's suggestion. Check it before you use it."),
    area, h("div", null, button("Copy", () => navigator.clipboard.writeText(area.value)))));
}

async function workspaceView({ id, file, staged, resolve, from }) {
  const get = (name, params) => api("ws_" + name, { id, ...params });
  const [status, branches, stashes, backups, log] = await Promise.all(
    [get("status"), get("branches"), get("stashes"), get("backups"), get("log", from ? { ref: from } : {})]);
  // Redraw after every action, a failed one too: it may have changed the folder half way.
  const run = async (name, params) => {
    try { return await api("ws_" + name, { id, ...params }, true); } finally { await render(); }
  };
  const ask = (question, work) => () => (confirm(question) ? work() : null);
  const show = (path, isStaged) => link("ws", { id, file: path, staged: isStaged ? "1" : "" });
  const fileRow = (path, letter, isStaged, names) => h("div", { class: "row" },
    h("span", { class: "mono muted" }, letter),
    h("a", { class: "grow mono", href: show(path, isStaged) }, path),
    button(isStaged ? "Unstage" : "Stage", () => run(isStaged ? "unstage" : "stage", { paths: names || [path] })),
    isStaged ? null : button("Discard", ask(`Put ${path} back as committed? What is there now is kept as a stash.`,
      () => run("discard", { paths: [path] })), "danger"));
  const group = (title, items, all) => items.length
    ? [h("div", { class: "bar" }, h("h2", null, `${title} · ${items.length}`), all), rows(items, "")] : null;

  const changed = [...status.unstaged.map((f) => [f.path, f.status]), ...status.untracked.map((p) => [p, "?"])];
  const message = h("textarea", { placeholder: "Commit message", "aria-label": "Commit message", oninput: (e) => { drafts[id] = e.target.value; } }, drafts[id] || "");
  const commit = button(`Commit ${plural(status.staged.length, "file")}`, async () => {
    await api("ws_commit", { id, message: message.value }, true);
    delete drafts[id];
    location.hash = link("ws", { id });
    await render();
  }, "primary");
  commit.disabled = !status.staged.length || Boolean(status.operation);
  const suggestMessage = status.staged.length ? askClaude("Suggest a message", () => ({ id, task: "commit" }),
    (text) => { message.value = drafts[id] = text; }) : null;
  const question = h("input", { placeholder: "A question or an error message (optional)", "aria-label": "Question for Claude" });

  const unfinished = status.operation || status.conflicts.length ? h("div", { class: "banner bar" },
    h("span", null, status.conflicts.length
      ? `${plural(status.conflicts.length, "file")} in conflict. Resolve each one${status.operation ? ", then continue" : ""}.`
      : `A ${status.operation} is not finished.`),
    status.operation === "bisect" ? h("a", { href: link("wstools", { id }) }, "Go on with it on the history page")
      : status.operation && !status.conflicts.length ? button("Continue", () => run("finish"), "primary") : null,
    button("Abort", ask("Give up? Whatever you resolved or staged since it started is lost.", () => run("abort", { head: status.head })), "danger")) : null;

  let detail = null;
  if (resolve && status.conflicts.includes(resolve)) {
    const c = await get("conflict", { path: resolve });
    const box = h("textarea", { class: "page", "aria-label": "Resolved text", spellcheck: "false" }, c.text);
    const take = (side, label, deleted) => button(deleted ? `Delete it, as ${label} did` : `Take all of ${label}`,
      () => run("resolve_with", { path: c.path, side }));
    detail = [section(c.path, "conflict"), h("div", { class: "panel form" },
      h("p", { class: "muted" }, `"ours" is ${c.ours_label}. "theirs" is ${c.theirs_label}.`),
      c.binary ? empty("Not a text file: take one side, or resolve it in your editor.") : box,
      h("div", { class: "bar" },
        // Not run(): a refused save must not redraw the box and lose what was typed.
        c.binary ? null : button("Save resolved", async () => {
          await api("ws_resolve", { id, path: c.path, text: box.value, seen: c.seen }, true);
          await render();
        }, "primary"),
        take("ours", c.ours_label, c.ours_deleted), take("theirs", c.theirs_label, c.theirs_deleted)),
      c.binary ? null : askClaude("Suggest a resolution", () => ({ id, task: "conflict", path: c.path }),
        (text) => { box.value = text; }))];
  } else if (file) {
    const shown = await get("diff", { path: file, ...(staged && { staged: "1" }) });
    detail = [section(file, staged ? "staged" : "not staged"), shown.note ? h("div", { class: "panel" }, empty(shown.note)) : diffView(parseDiff(shown.diff))];
  }

  const deleteBranch = async (name) => {
    try {
      await api("ws_delete_branch", { id, name }, true);
    } catch (error) {
      if (!/not fully merged/.test(error.message)
          || !confirm(`${name} has commits that are nowhere else. Delete it anyway? A backup is kept.`)) throw error;
      await api("ws_delete_branch", { id, name, force: true }, true);
    }
    await render();
  };
  const name = h("input", { placeholder: "New branch name", "aria-label": "New branch name" });
  const note = h("input", { placeholder: "What you are setting aside", "aria-label": "Stash message" });
  const newToo = h("input", { type: "checkbox", checked: true });
  const how = h("select", { "aria-label": "What a reset does with your files" },
    h("option", { value: "mixed" }, "Reset keeps files as they are"),
    h("option", { value: "soft" }, "Reset keeps changes staged"),
    h("option", { value: "hard" }, "Reset puts files back (backup kept)"));
  const of = h("select", { "aria-label": "Show commits of", onchange: (e) => { location.hash = link("ws", { id, from: e.target.value }); } },
    h("option", { value: "" }, "Commits of this branch"),
    branches.filter((b) => !b.current).map((b) => h("option", { value: b.name, selected: b.name === from }, `Commits of ${b.name}`)));
  const diverged = status.ahead && status.behind;

  return [
    h("div", { class: "bar" }, h("h1", { class: "mono" }, status.path.split(/[\\/]/).pop()), chip(status.branch || "detached HEAD"),
      status.upstream ? h("span", { class: "muted mono" }, `ahead ${status.ahead} · behind ${status.behind}`) : h("span", { class: "muted" }, "not on a remote yet"),
      h("a", { href: link("wstools", { id }) }, "History and console"),
      status.remote ? [button("Fetch", () => run("fetch"), "push"), button("Pull", () => run("pull")),
        status.branch && button(`Push ${status.branch} to ${status.remote.name}`, () => run("push"), "primary")] : null),
    h("p", { class: "muted mono" }, status.path, status.remote ? ` → ${status.remote.url}` : ""),
    status.warning ? h("div", { class: "banner" }, status.warning) : null,
    unfinished,
    diverged && !unfinished ? h("div", { class: "banner bar" },
      h("span", null, `Your branch and ${status.upstream} have both moved.`),
      button("Merge it", () => run("merge", { name: status.upstream })),
      button("Rebase onto it", () => run("rebase", { name: status.upstream })),
      button("Force push", ask(`Replace ${status.upstream} with your branch? ${plural(status.behind, "commit")} that only it has will be removed from it. A copy is kept here.`,
        () => run("push", { lease: status.upstream_head })), "danger")) : null,
    h("div", { class: "split" },
      h("div", null,
        status.conflicts.length ? [h("h2", null, "Conflicts"), rows(status.conflicts.map((p) => h("div", { class: "row" },
          h("a", { class: "grow mono", href: link("ws", { id, resolve: p }) }, p), h("span", { class: "muted" }, "resolve"))), "")] : null,
        group("Staged for commit", status.staged.map((f) => fileRow(f.path, f.status, true, f.from ? [f.path, f.from] : null)),
          button("Unstage all", () => run("unstage", { paths: status.staged.flatMap((f) => f.from ? [f.path, f.from] : [f.path]) }), "push")),
        group("Changes", changed.map(([path, letter]) => fileRow(path, letter, false)),
          button("Stage all", () => run("stage", { paths: changed.map(([path]) => path) }), "push")),
        !status.staged.length && !changed.length && !status.conflicts.length ? h("div", { class: "panel" }, empty("Nothing to commit.")) : null,
        h("div", { class: "panel form" }, message, h("div", null, commit), suggestMessage),
        detail,
        me.admin ? h("div", { class: "panel form" }, h("h2", null, "Ask Claude"), question,
          askClaude("Explain where I am", () => ({ id, task: "explain", question: question.value }), answerBox),
          askClaude("Draft a pull request description", () => ({ id, task: "pr" }), answerBox),
          askClaude("Draft a README", () => ({ id, task: "readme" }), answerBox)) : null),
      h("aside", { class: "side" },
        h("div", { class: "panel form" }, h("h2", null, "Branches"), branches.map((b) => h("div", { class: "branch" },
          h("span", { class: "mono" }, b.name), b.current ? chip("here") : h("span", { class: "actions" }, [
            button("Switch", () => run("switch", { name: b.name })),
            button("Merge", ask(`Merge ${b.name} into ${status.branch || "where you are"}?`, () => run("merge", { name: b.name }))),
            button("Rebase", ask(`Replay ${status.branch || "your commits"} on top of ${b.name}? A backup is kept.`, () => run("rebase", { name: b.name }))),
            button("Delete", () => deleteBranch(b.name), "danger")]))),
          name, h("div", null, button("Create and switch", () => run("create_branch", { name: name.value.trim() })))),
        h("div", { class: "panel form" }, h("h2", null, "Stashes"), stashes.map((s) => h("div", null, h("div", null, s.message), h("div", { class: "bar" },
          button("Apply", () => run("stash_apply", { stash: s.id })),
          button("Pop", () => run("stash_apply", { stash: s.id, pop: true })),
          button("Drop", ask("Drop this stash? A backup is kept.", () => run("stash_drop", { stash: s.id })), "danger")))),
          note, h("label", null, newToo, " include new files"),
          h("div", null, button("Stash changes", () => run("stash", { message: note.value, untracked: newToo.checked })))),
        h("div", { class: "panel form" }, h("h2", null, "History"), of, from ? null : how, log.slice(0, 15).map((c) => h("div", null,
          h("div", null, c.subject), h("div", { class: "muted mono" }, `${c.sha.slice(0, 8)} · ${c.author} · ${ago(c.date)}`),
          h("div", { class: "bar" }, from
            ? button("Cherry-pick", () => run("cherry_pick", { commit: c.sha }))
            : [button("Revert", ask(`Undo "${c.subject}" with a new commit?`, () => run("revert", { commit: c.sha }))),
              c.sha === status.head ? null : button("Reset to here", ask(`Move ${status.branch || "HEAD"} back to "${c.subject}"? A backup is kept.`,
                () => run("reset", { commit: c.sha, mode: how.value, head: status.head })), "danger")])))),
        backups.length ? h("div", { class: "panel form" }, h("h2", null, "Backups"), backups.slice(0, 10).map((b) => h("div", null,
          h("div", null, `${b.reason.replace("-", " ")}: ${b.subject}`),
          button("Restore", () => run("restore_backup", { backup: b.name }))))) : null)),
  ];
}

let consoleLast = ""; // the command in the box, kept across redraws

// History tools and the read-only console for one folder.
async function workspaceToolsView({ id, blame }) {
  const get = (name, params) => api("ws_" + name, { id, ...params });
  const [status, tags, reflog, bisect, worktrees, submodules] = await Promise.all(
    ["status", "tags", "reflog", "bisect", "worktrees", "submodules"].map((name) => get(name)));
  const run = async (name, params) => {
    try { return await api("ws_" + name, { id, ...params }, true); } finally { await render(); }
  };
  const ask = (question, work) => () => (confirm(question) ? work() : null);
  const input = (label) => h("input", { placeholder: label, "aria-label": label });

  const command = h("input", { class: "mono", placeholder: "log --oneline -n20", "aria-label": "Git command", value: consoleLast });
  const output = h("pre", { class: "source sent", hidden: true });
  const submit = h("button", { class: "primary" }, "Run");
  const consoleForm = h("form", { class: "panel form", onsubmit: (e) => {
    e.preventDefault();
    consoleLast = command.value;
    act(submit, async () => {
      const result = await api("ws_console", { id, command: command.value }, true);
      output.textContent = result.output || "(no output)";
      output.hidden = false;
    });
  } }, h("p", { class: "muted" }, "Commands that read: status, log, show, diff, blame, grep, branch, tag, reflog and a few more. Nothing typed here can change the folder."),
  command, h("div", null, submit), output);

  let blamed = null;
  const file = input("File to see who changed each line");
  file.value = blame || "";
  if (blame) {
    const result = await get("blame", { path: blame });
    blamed = [h("pre", { class: "source sent" }, result.lines.map((l) =>
      `${l.sha.slice(0, 8)} ${(l.author || "").slice(0, 14).padEnd(14)} ${String(l.number).padStart(4)}  ${l.text}\n`)),
      result.cut ? h("p", { class: "muted" }, "Only the first lines are shown.") : null];
  }

  const tagName = input("Tag name"), tagNote = input("Message (optional)");
  const bad = input("A commit that is broken"), good = input("An older commit that worked");
  bad.value = status.head || "";

  const bisecting = bisect.on ? [
    h("p", null, bisect.found ? `First bad commit: ${bisect.found.slice(0, 8)} ${bisect.subject}`
      : `Test the folder as it is now (${bisect.head.slice(0, 8)} ${bisect.subject}) and say what you find. ${bisect.left} left to rule out.`),
    h("div", { class: "bar" }, bisect.found ? null : ["good", "bad", "skip"].map((mark) =>
      button(mark === "skip" ? "Cannot test" : `It is ${mark}`, () => run("bisect_mark", { mark }))),
      button("Finish bisect", () => run("bisect_reset"), "primary"))]
    : [h("p", { class: "muted" }, "Give a broken commit and an older good one; git then picks commits for you to test until the culprit is left."),
      bad, good, h("div", null, button("Start", () => run("bisect_start", { bad: bad.value.trim(), good: good.value.trim() })))];

  return [
    h("div", { class: "bar" }, h("h1", { class: "mono" }, status.path.split(/[\\/]/).pop()), chip(status.branch || "detached HEAD"),
      h("a", { class: "push", href: link("ws", { id }) }, "Back to changes")),
    h("h2", null, "Console"), consoleForm,
    h("h2", null, "Blame"), h("form", { class: "panel form", onsubmit: (e) => {
      e.preventDefault();
      location.hash = link("wstools", { id, blame: file.value.trim() });
    } }, file, h("div", null, h("button", null, "Show")), blamed),
    h("h2", null, "Tags"), h("div", { class: "panel form" },
      tags.map((t) => h("div", { class: "bar" }, h("span", { class: "mono" }, t.name), h("span", { class: "muted grow" }, `${t.sha.slice(0, 8)} ${t.subject}`),
        status.remote ? button("Push", () => run("push_tag", { name: t.name })) : null,
        button("Delete", ask(`Delete the tag ${t.name}? A backup of its commit is kept.`, () => run("delete_tag", { name: t.name })), "danger"))),
      tagName, tagNote, h("div", null, button("Tag the current commit", () => run("create_tag", { name: tagName.value.trim(), message: tagNote.value })))),
    h("h2", null, "Find what broke it"), h("div", { class: "panel form" }, bisecting),
    h("h2", null, "Reflog"), h("p", { class: "muted" }, "Everywhere HEAD has been. A commit that seems lost is usually here."),
    rows(reflog.map((e) => h("div", { class: "row" }, h("span", { class: "mono muted" }, e.sha.slice(0, 8)), h("span", { class: "grow" }, e.what),
      e.sha === status.head ? chip("here") : button("Reset to here", ask(`Move ${status.branch || "HEAD"} to ${e.sha.slice(0, 8)}? Your files stay as they are and a backup is kept.`,
        () => run("reset", { commit: e.sha, mode: "mixed", head: status.head })), "danger"))), "Nothing yet."),
    h("h2", null, "Worktrees and submodules"), rows([
      ...worktrees.map((w) => h("div", { class: "row" }, h("span", { class: "grow mono" }, w.path), chip(w.branch || "detached"))),
      ...submodules.map((s) => h("div", { class: "row" }, h("span", { class: "grow mono" }, s.path), h("span", { class: "muted" }, `submodule, ${s.state}`)))], "None."),
    h("p", { class: "muted" }, "Add or remove worktrees and update submodules from a terminal: hangar workspace worktree-add | worktree-remove | submodule-update."),
  ];
}

function drawAccount() {
  $("open").hidden = !me || !me.admin; // GitHub is reached with the owner's token: administrators only
  const here = location.hash.slice(1).split("?")[0];
  const to = (href, label, views) => h("a", { href, "aria-current": views.includes(here) && "page" }, label);
  $("account").replaceChildren(...(me ? [
    to("#repos", "Repositories", ["", "repos"]),
    me.workspace && to("#workspace", "Workspace", ["workspace", "ws", "wstools"]),
    to("#orgs", "Organisations", ["orgs", "org"]),
    to("#tokens", "Tokens", ["tokens"]),
    avatar(me.name), h("span", null, me.name),
    button("Sign out", async () => { await api("logout", {}, true); me = null; location.hash = ""; await render(); }),
  ].filter(Boolean) : []));
}

const VIEWS = {
  tokens: tokensView, orgs: orgsView, org: orgView,
  projects: projectsView, board: boardView, settings: settingsView, packages: packagesView, flow: flowView,
  forks: forksView, wiki: wikiView, wikiedit: wikiEditView,
  workspace: workspacesView, ws: workspaceView, wstools: workspaceToolsView,
  repos: reposView, code: codeView, commits: commitsView, commit: commitView, list: listView, item: itemView,
  search: searchView, branches: branchesView, compare: compareView, runs: runsView, run: runView, releases: releasesView,
};
const TAB_OF = { commit: "commits", search: "code", compare: "branches", run: "runs", board: "projects", forks: "code", wikiedit: "wiki" };

function drawTabs(view, params) {
  const { repo, kind } = params;
  $("crumb").textContent = repo ? "/ " + repo : "";
  $("tabs").hidden = !repo;
  if (!repo) return;
  const active = view === "list" || view === "item" ? kind : TAB_OF[view] || view;
  $("tabs").replaceChildren(...[
    ["code", "Code", link("code", { repo })],
    ["commits", "Commits", link("commits", { repo })],
    ["branches", "Branches", link("branches", { repo })],
    ["pr", "Pull requests", link("list", { repo, kind: "pr" })],
    ["issue", "Issues", link("list", { repo, kind: "issue" })],
    ["runs", "Actions", link("runs", { repo })],
    ["releases", "Releases", link("releases", { repo })],
    // Hosted repositories only; the server decides who may open them.
    ...(repo.includes("/") ? [] : [
      ["flow", "Flow", link("flow", { repo })],
      ["wiki", "Wiki", link("wiki", { repo })],
      ["projects", "Projects", link("projects", { repo })],
      ["packages", "Packages", link("packages", { repo })],
      ["settings", "Settings", link("settings", { repo })],
    ]),
  ].map(([key, label, href]) => h("a", { href, "aria-current": key === active && "page" }, label)));
}

let shownHash = null;

async function render() {
  const mine = ++renderCount;
  const [view, query] = location.hash.slice(1).split("?");
  const arrived = location.hash !== shownHash; // animate on arriving, not after each click
  const name = VIEWS[view] ? view : "repos";
  const params = Object.fromEntries(new URLSearchParams(query));
  showError(null);
  if (!me) {
    try { me = await api("me", {}); } catch { /* not signed in */ }
    if (mine !== renderCount) return;
  }
  drawAccount();
  const place = (nodes) => {
    const main = $("main");
    main.classList.remove("enter");
    main.replaceChildren(...nodes);
    if (arrived) { void main.offsetWidth; main.classList.add("enter"); }
    window.fx.attach(main.querySelector(".stage"));
    shownHash = me ? location.hash : null;
  };
  if (!me) {
    drawTabs("login", {});
    place(loginView());
    return;
  }
  drawTabs(name, params);
  try {
    const nodes = await VIEWS[name](params);
    if (mine === renderCount) place(nodes.flat(Infinity).filter(Boolean));
  } catch (error) {
    if (mine !== renderCount) return;
    place([]);
    showError(error);
  }
}

$("open").addEventListener("submit", (e) => {
  e.preventDefault();
  const repo = $("open-input").value.trim();
  if (repo) location.hash = link("code", { repo });
});
document.addEventListener("keydown", (e) => {
  if (e.key === "/" && !/^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName)) {
    e.preventDefault();
    $("open-input").focus();
  }
});
addEventListener("hashchange", render);
render();
