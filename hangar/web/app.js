"use strict";
// Repo content is untrusted: everything goes in through textContent, never as HTML.

const $ = (id) => document.getElementById(id);
let renderCount = 0;
let me = null; // {name, admin} while signed in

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

const numbered = (lines) => h("table", null, h("tbody", null, lines.map(([kind, ...cells]) =>
  h("tr", { class: kind }, cells.map((cell, i) =>
    h("td", { class: i < cells.length - 1 ? "ln" : null }, String(cell) || " "))))));

const diffView = (files) => files.length
  ? files.map((f) => h("details", { class: "panel diff", open: true },
    h("summary", null, h("span", { class: "mono grow" }, f.name), counts(f.added, f.removed)),
    numbered(f.lines)))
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

async function reposView() {
  const repos = (await api("repos", {})).sort((a, b) => b.starred - a.starred); // starred first
  const list = h("div", null);
  const draw = (filter) => list.replaceChildren(rows(
    repos.filter((r) => r.name.toLowerCase().includes(filter.toLowerCase())).map((r) =>
      h("div", { class: "row repo" },
        h("div", { class: "grow" },
          h("div", null, h("a", { class: "mono name", href: link("code", { repo: r.name }) }, r.name), chip(r.default_branch), " ", chip(r.visibility)),
          h("div", { class: "muted" }, [r.owner || "no owner", r.description].filter(Boolean).join(" · "))),
        h("span", { class: "muted mono" }, ago(r.updated) || "empty"),
        starButton(r))),
    repos.length ? "No repository matches." : "No repositories yet. Create one, then push to it."));
  draw("");
  const creator = form([["name", "Repository name"], ["description", "Short description"], ["owner", "Owner: an organisation you own (yourself if empty)"]], "Create", async (v) => {
    if (!v.owner) delete v.owner;
    await api("create_repo", v, true);
    location.hash = link("code", { repo: v.name });
  });
  creator.hidden = true;
  const push = `git remote add origin ${location.origin}/NAME.git\ngit push -u origin main`;
  return [
    h("div", { class: "bar" }, h("h1", null, "Repositories"), h("span", { class: "muted mono" }, String(repos.length)),
      h("button", { class: "primary push", onclick: () => { creator.hidden = !creator.hidden; } }, "New repository")),
    creator,
    h("input", { class: "filter", placeholder: "Filter repositories...", "aria-label": "Filter repositories", oninput: (e) => draw(e.target.value) }),
    list,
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
  return [fork, bar, listing, stackPanel(stack), extra];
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
  return [top, rows(runs.map((r) => h("div", { class: "row" },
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
  return [rows(commits.map((c) => h("div", { class: "row" },
    h("a", { class: "mono", href: link("commit", { repo, sha: c.sha }) }, c.sha.slice(0, 10)),
    h("span", { class: "grow" }, c.subject),
    h("span", { class: "muted" }, c.author),
    h("span", { class: "muted mono", title: c.date }, ago(c.date)))), "No commits yet.")];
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
    [h("strong", { class: "mono" }, c.author), c.verdict ? badge(c.verdict) : null, h("span", { class: "muted mono push", title: c.created }, ago(c.created))],
    h("div", { class: "body" }, c.body)));
  const box = h("textarea", { placeholder: "Write a comment", "aria-label": "Comment" });
  const comment = (verdict) => send("comment", { body: box.value, ...(verdict && { verdict }) });

  const actions = [];
  if (kind === "pr" && item.state === "open") {
    actions.push(
      // head_sha: merge only what is on this page, not what was pushed since it loaded.
      button("Merge", async () => { await api("merge_pr", { repo, number: item.number, ...(item.head_sha && { sha: item.head_sha }) }, true); await render(); }, "primary"),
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
        panel([h("strong", { class: "mono" }, item.author), h("span", { class: "muted" }, "opened this " + (kind === "pr" ? "pull request" : "issue")),
          h("span", { class: "muted mono push", title: item.created }, ago(item.created))],
        h("div", { class: "body" }, item.body || "No description.")),
        thread.length ? section("Activity & reviews", plural(thread.length, "comment")) : null,
        thread,
        h("div", { class: "panel form" }, box, h("div", null, button("Comment", () => comment()))),
        kind === "pr" ? [section("Diff", plural(files.length, "file")), diffView(files)] : null),
      h("aside", { class: "side" }, side)),
  ];
}

function loginView() {
  return [h("div", { class: "login" }, h("h1", null, "Sign in"),
    form([["name", "User name"], ["password", "Password", "password"]], "Sign in", async (v) => {
      me = await api("login", v, true);
      await render();
    }),
    h("p", { class: "muted" }, "Accounts are made from a terminal: python -m hangar user add NAME"))];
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
    section("Collaborators", plural(access.collaborators.length, "person").replace("persons", "people")),
    rows(access.collaborators.map((c) => h("div", { class: "row" },
      h("span", { class: "grow mono" }, c.user), chip(c.role),
      button("Remove", () => change("revoke", { user: c.user }), "danger"))), "No collaborators."),
    (() => {
      const add = form([["user", "User name"]], "Add or change", (v) => change("grant", { user: v.user, role: role.value }));
      add.prepend(role);
      return add;
    })(),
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

function drawAccount() {
  $("open").hidden = !me || !me.admin; // GitHub is reached with the owner's token: administrators only
  $("account").replaceChildren(...(me ? [
    h("span", { class: "muted" }, me.name),
    h("a", { href: "#orgs" }, "Organisations"),
    h("a", { href: "#tokens" }, "Tokens"),
    button("Sign out", async () => { await api("logout", {}, true); me = null; location.hash = ""; await render(); }),
  ] : []));
}

const VIEWS = {
  tokens: tokensView, orgs: orgsView, org: orgView,
  projects: projectsView, board: boardView, settings: settingsView,
  forks: forksView, wiki: wikiView, wikiedit: wikiEditView,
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
      ["wiki", "Wiki", link("wiki", { repo })],
      ["projects", "Projects", link("projects", { repo })],
      ["settings", "Settings", link("settings", { repo })],
    ]),
  ].map(([key, label, href]) => h("a", { href, "aria-current": key === active && "page" }, label)));
}

async function render() {
  const mine = ++renderCount;
  const [view, query] = location.hash.slice(1).split("?");
  const name = VIEWS[view] ? view : "repos";
  const params = Object.fromEntries(new URLSearchParams(query));
  showError(null);
  if (!me) {
    try { me = await api("me", {}); } catch { /* not signed in */ }
    if (mine !== renderCount) return;
  }
  drawAccount();
  if (!me) {
    drawTabs("login", {});
    $("main").replaceChildren(...loginView());
    return;
  }
  drawTabs(name, params);
  try {
    const nodes = await VIEWS[name](params);
    if (mine === renderCount) $("main").replaceChildren(...nodes.flat(Infinity).filter(Boolean));
  } catch (error) {
    if (mine !== renderCount) return;
    $("main").replaceChildren();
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
