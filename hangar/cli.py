"""The `hangar` command."""

import argparse
import getpass
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from . import __version__, forge_for
from .gitio import HangarError

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def clean(value):
    """Strip control characters so repo content cannot drive the terminal."""
    return _CONTROL.sub("", str("" if value is None else value))


def table(rows, *columns):
    if not rows:
        print("Nothing here yet.")
        return
    cells = [[clean(r.get(c)).replace("\n", " ")[:80] for c in columns] for r in rows]
    widths = [max(len(row[i]) for row in cells) for i in range(len(columns))]
    for row in cells:
        print("  ".join(v.ljust(w) for v, w in zip(row, widths)).rstrip())


def show_diff(diff):
    colors = {"+": "\x1b[32m", "-": "\x1b[31m", "@": "\x1b[36m"}
    tty = sys.stdout.isatty()
    for line in clean(diff).split("\n"):
        color = colors.get(line[:1]) if tty else None
        print(f"{color}{line}\x1b[0m" if color else line)


def show_item(item):
    print(f"#{item['number']} {clean(item['title'])}  [{item['state']}]")
    if item.get("head"):
        source = f"{item.get('head_repo') or 'removed fork'}:" if item.get("from_fork") else ""
        print(f"{clean(source + item['head'])} -> {clean(item['base'])}")
    if item.get("labels"):
        print("labels: " + clean(", ".join(item["labels"])))
    print(f"by {clean(item['author'])} on {item['created']}")
    if item.get("body"):
        print("\n" + clean(item["body"]))
    for c in item.get("comments", []):
        verdict = f" [{c['verdict']}]" if c.get("verdict") else ""
        print(f"\n-- {clean(c['author'])}{verdict} {c['created']}\n{clean(c['body'])}")


def emit(args, result, render):
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        render(result)


# Commands

def cmd_serve(args):
    from .server import serve
    serve(args.port)


def _auth():
    from .auth import Auth
    return Auth(forge_for(None))


def _new_password(from_stdin):
    if from_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    password = getpass.getpass("New password: ")
    if getpass.getpass("Again: ") != password:
        raise HangarError("the two passwords differ")
    return password


def cmd_user(args):
    auth = _auth()
    if args.action == "list":
        return emit(args, auth.list_users(), lambda us: table(
            [{**u, "role": "admin" if u["admin"] else "member"} for u in us], "name", "role", "created"))
    if args.action == "add":
        auth.add_user(args.name, _new_password(args.password_stdin), admin=args.admin)
        print(f"Added {args.name}. For git, create a token: hangar token create {args.name}")
    elif args.action == "passwd":
        auth.set_password(args.name, _new_password(args.password_stdin))
        print(f"Password changed and browser sessions ended. Access tokens still work; "
              f"see: hangar token list {args.name}")
    else:
        auth.remove_user(args.name)
        print(f"Removed {args.name}.")


def cmd_token(args):
    auth = _auth()
    if args.action == "create":
        token = auth.create_token(args.user, args.name)
        print(f"{token}\nShown once. Use it as the password when git asks.")
    elif args.action == "list":
        emit(args, auth.list_tokens(args.user),
             lambda ts: table(ts, "id", "name", "created", "last_used"))
    else:
        auth.revoke_token(args.user, args.id)
        print("Revoked.")


def _access():
    from .access import Access
    return Access(_auth())


def cmd_org(args):
    auth = _auth()
    if args.action == "list":
        rows = [{"name": o["name"], "members": ", ".join(
            f"{m['user']} ({m['role']})" for m in auth.org(o["name"])["members"])}
                for o in auth.list_orgs()]
        return emit(args, rows, lambda rs: table(rs, "name", "members"))
    if args.action == "create":
        auth.create_org(args.org, args.owner)
    elif args.action == "add":
        auth.set_member(args.org, args.user, args.role)
    else:
        auth.remove_member(args.org, args.user)
    emit(args, auth.org(args.org), lambda o: table(o["members"], "user", "role"))


def cmd_access(args):
    access = _access()
    if args.action == "show":
        result = access.describe(args.repo)
    elif args.action == "owner":
        result = access.set_owner(args.repo, args.owner)
    elif args.action == "visibility":
        result = access.set_visibility(args.repo, args.visibility)
    elif args.action == "grant":
        result = access.grant(args.repo, args.user, args.role)
    else:
        result = access.revoke(args.repo, args.user)

    def render(a):
        owner = a["owner"] or "none (only server administrators can see it)"
        print(f"owner: {clean(owner)}\nvisibility: {a['visibility']}")
        if a["collaborators"]:
            table(a["collaborators"], "user", "role")
    emit(args, result, render)


def cmd_star(args):
    access = _access()
    if args.action == "list":
        return emit(args, access.starred(args.user),
                    lambda names: table([{"name": n} for n in names], "name"))
    with access.forge._db() as db:
        row = access.auth._user(db, args.user)
    user = {"id": row["id"], "admin": bool(row["admin"])}
    access.require(user, args.repo, "read")
    access.star(user, args.repo, args.action == "add")
    print(f"{'Starred' if args.action == 'add' else 'Unstarred'} {args.repo} for {args.user}.")


def cmd_project(args):
    forge = forge_for(args.repo)
    if "/" in args.repo:
        raise HangarError("projects work for hosted repositories only")
    action = args.action
    if action in ("list", "delete"):
        result = (forge.list_projects(args.repo) if action == "list"
                  else forge.delete_project(args.repo, args.id))
        return emit(args, result, lambda ps: table(ps, "id", "title", "cards"))
    if action == "create":
        project = forge.create_project(args.repo, args.title)
    elif action == "show":
        project = forge.get_project(args.repo, args.id)
    elif action == "add":
        project = forge.add_card(args.repo, args.id, number=args.item, note=args.note,
                                 column=args.column)
    elif action == "move":
        project = forge.move_card(args.repo, args.id, args.card, args.column)
    else:
        project = forge.remove_card(args.repo, args.id, args.card)

    def render(p):
        print(f"project {p['id']}  {clean(p['title'])}")
        for column, cards in p["columns"].items():
            print(f"\n{column}")
            for c in cards:
                what = c["note"] if c["number"] is None else f"#{c['number']} {c['title']}"
                print(f"  [{c['id']}] {clean(what)}")
    emit(args, project, render)


def cmd_wiki(args):
    if "/" in args.repo:
        raise HangarError("wikis work for hosted repositories only")
    forge, action = forge_for(args.repo), args.action
    if action == "list":
        return emit(args, forge.list_pages(args.repo), lambda ps: table(ps, "page"))
    if action == "show":
        return emit(args, forge.get_page(args.repo, args.page), lambda p: print(clean(p["body"])))
    if action == "history":
        return emit(args, forge.get_page(args.repo, args.page)["history"], lambda cs: table(
            [{**c, "sha": c["sha"][:10]} for c in cs], "sha", "date", "author", "subject"))
    if action == "delete":
        forge.delete_page(args.repo, args.page)
        return print(f"Deleted {args.page}.")
    if args.file:
        body = Path(args.file).read_text("utf-8")
    else:
        body = args.body if args.body is not None else sys.stdin.read()
    page = forge.save_page(args.repo, args.page, body)
    emit(args, page, lambda p: print(f"Saved {clean(p['page'])}."))


def cmd_repo(args):
    if args.action == "create":
        if args.internal and not args.owner:
            raise HangarError("--internal needs --owner")
        access = _access() if args.owner else None
        if access:
            access.check_owner(args.owner)  # before anything is created
        repo = forge_for(None).create_repo(args.name, args.description)
        if access:
            access.set_owner(repo["name"], args.owner)
            if args.internal:
                access.set_visibility(repo["name"], "internal")
        else:
            print(f"No owner given, so only server administrators can see it on the server.\n"
                  f"  hangar access owner {repo['name']} NAME", file=sys.stderr)
        emit(args, repo, lambda r: print(
            f"Created {r['name']}\n  git remote add origin http://127.0.0.1:8470/{r['name']}.git\n"
            f"  git push -u origin {r['default_branch']}\n"
            "  (with `hangar serve` running; change 8470 if you use another port)"))
    elif args.action == "list":
        forge = forge_for("github/" if args.github else None)
        emit(args, forge.list_repos(),
             lambda rs: table(rs, "name", "default_branch", "updated", "description"))
    elif args.action == "fork":
        access = _access() if args.owner else None
        if access:
            access.check_owner(args.owner)
        repo = forge_for(None).fork_repo(args.name, args.new_name)
        if access:
            access.set_owner(repo["name"], args.owner)
        else:
            print(f"No owner given, so only server administrators can see it on the server.\n"
                  f"  hangar access owner {repo['name']} NAME", file=sys.stderr)
        emit(args, repo, lambda r: print(f"Forked {args.name} into {r['name']}"))
    elif args.action == "view":
        forge = forge_for(args.name)
        emit(args, forge.get_repo(args.name), lambda r: table(
            [{"k": k, "v": ", ".join(v) if isinstance(v, list) else v} for k, v in r.items()],
            "k", "v"))
    else:  # clone
        source = forge_for(args.name).get_repo(args.name)
        target = [args.directory] if args.directory else [args.name.split("/")[-1]]
        url = source.get("path") or source["clone_url"]
        return subprocess.run(["git", "clone", "--", url, *target]).returncode


def cmd_browse(args):
    forge = forge_for(args.repo)
    path = args.path.strip("/")
    try:
        entries = forge.tree(args.repo, ref=args.ref, path=path)
    except HangarError:
        if not path:
            raise
        emit(args, forge.blob(args.repo, path, ref=args.ref), lambda b: print(
            clean(b["text"]) if b["text"] is not None else f"(binary or large file, {b['size']} bytes)"))
        return
    emit(args, entries, lambda es: table(
        [{**e, "name": e["name"] + ("/" if e["type"] == "dir" else "")} for e in es],
        "name", "size"))


def cmd_log(args):
    commits = forge_for(args.repo).log(args.repo, ref=args.ref, limit=args.limit)
    emit(args, commits, lambda cs: table(
        [{**c, "sha": c["sha"][:10], "date": c["date"][:10]} for c in cs],
        "sha", "date", "author", "subject"))


def cmd_show(args):
    def render(c):
        print(f"commit {c['sha']}\n{clean(c['author'])}  {c['date']}\n\n  {clean(c['subject'])}\n")
        show_diff(c["diff"])
    emit(args, forge_for(args.repo).commit(args.repo, args.sha), render)


def cmd_item(args):
    """Shared by `pr` and `issue`."""
    repo, kind, action = args.repo, args.kind, args.action
    forge = forge_for(repo)
    if action == "list":
        return emit(args, forge.list_items(repo, kind, state=args.state),
                    lambda items: table(items, "number", "state", "title", "author"))
    if action == "create":
        if kind == "pr":
            head_repo, colon, branch = args.head.partition(":")
            if colon and "/" not in repo:  # fork:branch
                item = forge.create_fork_pr(repo, args.title, head_repo, branch, base=args.base,
                                            body=args.body)
            else:
                item = forge.create_pr(repo, args.title, args.head, base=args.base, body=args.body)
        else:
            item = forge.create_issue(repo, args.title, body=args.body, labels=args.label)
        return emit(args, item, lambda i: print(f"Opened #{i['number']}"))
    number = args.number
    if action == "view":
        item = forge.get_item(repo, kind, number)
        item.pop("diff", None)
        return emit(args, item, show_item)
    if action == "diff":
        return emit(args, forge.get_item(repo, "pr", number), lambda i: show_diff(i["diff"]))
    if action in ("summarize", "review"):
        from . import ai
        result = ai.run(forge, repo, number, action, post=args.post)
        return emit(args, result, lambda r: print(clean(r["text"])))
    if action == "merge":
        item = forge.merge_pr(repo, number)
    elif action in ("close", "reopen"):
        item = forge.set_state(repo, kind, number, "closed" if action == "close" else "open")
    else:
        verdict = {"approve": "approve", "request-changes": "request_changes"}.get(action)
        item = forge.comment(repo, kind, number, body=args.body, verdict=verdict)
    emit(args, item, lambda i: print(f"#{i['number']} {action}: done ({i['state']})"))


def cmd_actions(args):
    from . import actions
    repo, action = args.repo, args.action
    forge = forge_for(repo)
    if action in ("enable", "disable"):
        if "/" in repo:
            raise HangarError("GitHub Actions is switched on and off on github.com")
        actions.set_enabled(forge.path(repo), action == "enable")
        print(f"Actions {action}d for {repo}.")
        if action == "enable":
            print("Workflows in this repository now run in a Docker container: no network, none of "
                  "your files or environment.\nAnyone who can push to it can run code in that "
                  "container.\nOnly pushes to the http:// address start runs, not pushes to the "
                  "folder path.")
            print(actions.sandbox_problem() or f"Docker is ready, with the image {actions.image()}.")
        return 0
    if action == "list":
        return emit(args, forge.list_runs(repo), lambda rs: table(
            rs, "id", "status", "workflow", "event", "branch", "created"))
    if action == "view":
        return emit(args, forge.get_run(repo, args.id), lambda r: print(
            f"run {r['id']}  {clean(r['workflow'])}  [{r['status']}]\n\n{clean(r['log'])}"))
    if action == "run":
        result = forge.run_workflow(repo, ref=args.ref, workflow=args.workflow)
    else:
        result = forge.rerun(repo, args.id)
    if "/" in repo:
        return print("Asked GitHub to run it. See: hangar actions list " + repo)
    failed = 0
    for run_id in result["queued"]:
        run = actions.finish(forge, repo, run_id)
        failed += run["status"] != "success"
        print(f"run {run_id}  {clean(run['workflow'])}  [{run['status']}]\n{clean(run['log'])}")
    return 1 if failed else 0


def cmd_stack(args):
    def render(s):
        table(s["languages"], "name", "percent")
        print("tools: " + (clean(", ".join(s["tools"])) or "none detected"))
    emit(args, forge_for(args.repo).stack(args.repo, ref=args.ref), render)


def cmd_search(args):
    results = forge_for(args.repo).search(args.repo, args.query, ref=args.ref)
    emit(args, results, lambda rs: table(
        [{**r, "where": r["path"] + (f":{r['line']}" if r["line"] else "")} for r in rs],
        "where", "text"))


def cmd_compare(args):
    def render(c):
        table([{**x, "sha": x["sha"][:10]} for x in c["commits"]], "sha", "author", "subject")
        show_diff(c["diff"])
    emit(args, forge_for(args.repo).compare(args.repo, args.base, args.head), render)


def cmd_release(args):
    forge = forge_for(args.repo)
    if args.action == "create":
        releases = forge.create_release(args.repo, args.tag, title=args.title, notes=args.notes,
                                        ref=args.ref)
    else:
        releases = forge.list_releases(args.repo)
    emit(args, releases, lambda rs: table(rs, "tag", "title", "date"))


def build_parser():
    parser = argparse.ArgumentParser(prog="hangar", description="Code hosting from your terminal.")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--json", action="store_true", help="print JSON")
    commands = parser.add_subparsers(dest="command", required=True)

    def add(subparsers, name, func, help, *arguments, **defaults):
        p = subparsers.add_parser(name, help=help)
        for flags, options in arguments:
            p.add_argument(*flags, **options)
        p.set_defaults(func=func, **defaults)

    def arg(*flags, **options):
        return flags, options

    add(commands, "serve", cmd_serve, "start the web GUI and git server",
        arg("--port", type=int, default=8470))

    user = commands.add_parser("user", help="accounts for the server").add_subparsers(
        dest="action", required=True)
    stdin = arg("--password-stdin", action="store_true", help="read the password from stdin")
    add(user, "add", cmd_user, "create an account", arg("name"),
        arg("--admin", action="store_true",
            help="sees and changes every repository; may use GitHub and AI"), stdin)
    add(user, "list", cmd_user, "list accounts")
    add(user, "passwd", cmd_user, "change a password", arg("name"), stdin)
    add(user, "remove", cmd_user, "delete an account and its tokens", arg("name"))
    token = commands.add_parser("token", help="access tokens for git").add_subparsers(
        dest="action", required=True)
    add(token, "create", cmd_token, "create one", arg("user"), arg("--name", default="git"))
    add(token, "list", cmd_token, "list them", arg("user"))
    add(token, "revoke", cmd_token, "revoke one", arg("user"), arg("id", type=int))

    repo = commands.add_parser("repo", help="repositories").add_subparsers(dest="action", required=True)
    add(repo, "create", cmd_repo, "create a repository",
        arg("name"), arg("-d", "--description", default=""),
        arg("--owner", help="user or organisation that owns it"),
        arg("--internal", action="store_true", help="readable by every account (needs --owner)"))

    org = commands.add_parser("org", help="organisations").add_subparsers(dest="action", required=True)
    add(org, "create", cmd_org, "create one", arg("org"), arg("--owner", required=True))
    add(org, "list", cmd_org, "list them with their members")
    add(org, "add", cmd_org, "add a member or change their role", arg("org"), arg("user"),
        arg("--role", choices=["member", "owner"], default="member"))
    add(org, "remove", cmd_org, "remove a member", arg("org"), arg("user"))

    access = commands.add_parser("access", help="who may use a repository").add_subparsers(
        dest="action", required=True)
    add(access, "show", cmd_access, "owner, visibility and collaborators", arg("repo"))
    add(access, "owner", cmd_access, "give it to a user or organisation", arg("repo"), arg("owner"))
    add(access, "visibility", cmd_access, "private, or internal (every account reads)",
        arg("repo"), arg("visibility", choices=["private", "internal"]))
    add(access, "grant", cmd_access, "add a collaborator", arg("repo"), arg("user"),
        arg("role", choices=["read", "write", "admin"]))
    add(access, "revoke", cmd_access, "remove a collaborator", arg("repo"), arg("user"))

    star = commands.add_parser("star", help="starred repositories").add_subparsers(
        dest="action", required=True)
    add(star, "add", cmd_star, "star for a user", arg("user"), arg("repo"))
    add(star, "remove", cmd_star, "unstar", arg("user"), arg("repo"))
    add(star, "list", cmd_star, "a user's stars", arg("user"))

    project = commands.add_parser("project", help="project boards").add_subparsers(
        dest="action", required=True)
    repo_name, board = arg("repo"), arg("id", type=int)
    card, column = arg("card", type=int), arg("column", choices=["todo", "doing", "done"])
    add(project, "list", cmd_project, "boards of a repository", repo_name)
    add(project, "create", cmd_project, "create a board", repo_name, arg("title"))
    add(project, "show", cmd_project, "show a board", repo_name, board)
    add(project, "add", cmd_project, "add an issue, pull request or note", repo_name, board,
        arg("--item", type=int, help="issue or pull request number"), arg("--note"),
        arg("--column", choices=["todo", "doing", "done"], default="todo"))
    add(project, "move", cmd_project, "move a card", repo_name, board, card, column)
    add(project, "remove", cmd_project, "remove a card", repo_name, board, card)
    add(project, "delete", cmd_project, "delete a board", repo_name, board)

    wiki = commands.add_parser("wiki", help="wiki pages").add_subparsers(dest="action", required=True)
    page = arg("page")
    add(wiki, "list", cmd_wiki, "list pages", repo_name)
    add(wiki, "show", cmd_wiki, "print a page", repo_name, page)
    add(wiki, "history", cmd_wiki, "who changed a page", repo_name, page)
    add(wiki, "save", cmd_wiki, "write a page from --body, --file or standard input",
        repo_name, page, arg("--body"), arg("--file"))
    add(wiki, "delete", cmd_wiki, "delete a page", repo_name, page)
    add(repo, "list", cmd_repo, "list repositories",
        arg("--github", action="store_true", help="your GitHub repositories"))
    add(repo, "view", cmd_repo, "show one repository", arg("name"))
    add(repo, "clone", cmd_repo, "clone a repository", arg("name"), arg("directory", nargs="?"))
    add(repo, "fork", cmd_repo, "copy a hosted repository under a new name",
        arg("name"), arg("new_name"), arg("--owner", help="user or organisation that owns the copy"))

    add(commands, "browse", cmd_browse, "list a directory or print a file",
        arg("repo"), arg("path", nargs="?", default=""), arg("--ref"))
    add(commands, "log", cmd_log, "commit history",
        arg("repo"), arg("--ref"), arg("-n", "--limit", type=int, default=20))
    add(commands, "show", cmd_show, "show a commit", arg("repo"), arg("sha"))

    repo_arg, number = arg("repo"), arg("number", type=int)
    body = arg("-b", "--body", default="")

    runs = commands.add_parser("actions", help="workflow runs").add_subparsers(
        dest="action", required=True)
    run_id = arg("id", type=int)
    add(runs, "enable", cmd_actions, "let this repository run workflows here", repo_arg)
    add(runs, "disable", cmd_actions, "stop running workflows", repo_arg)
    add(runs, "list", cmd_actions, "recent runs", repo_arg)
    add(runs, "view", cmd_actions, "one run with its log", repo_arg, run_id)
    add(runs, "run", cmd_actions, "run workflows now", repo_arg, arg("--workflow"), arg("--ref"))
    add(runs, "rerun", cmd_actions, "run one again", repo_arg, run_id)

    add(commands, "stack", cmd_stack, "languages and tools used", repo_arg, arg("--ref"))
    add(commands, "search", cmd_search, "search the code", repo_arg, arg("query"), arg("--ref"))
    add(commands, "compare", cmd_compare, "compare two branches or tags",
        repo_arg, arg("base"), arg("head"))
    release = commands.add_parser("release", help="tags and releases").add_subparsers(
        dest="action", required=True)
    add(release, "list", cmd_release, "list releases and tags", repo_arg)
    add(release, "create", cmd_release, "publish a release", repo_arg, arg("tag"),
        arg("-t", "--title", default=""), arg("-n", "--notes", default=""), arg("--ref"))
    for kind, label in (("pr", "pull requests"), ("issue", "issues")):
        sub = commands.add_parser(kind, help=label).add_subparsers(dest="action", required=True)
        states = ["open", "closed", "all"] + (["merged"] if kind == "pr" else [])
        add(sub, "list", cmd_item, f"list {label}",
            repo_arg, arg("--state", default="open", choices=states), kind=kind)
        create = [repo_arg, arg("-t", "--title", required=True), body]
        if kind == "pr":
            create += [arg("--head", required=True, help="branch to merge"), arg("--base")]
        else:
            create += [arg("-l", "--label", action="append", default=[])]
        add(sub, "create", cmd_item, "open one", *create, kind=kind)
        add(sub, "view", cmd_item, "show one with comments", repo_arg, number, kind=kind)
        add(sub, "comment", cmd_item, "comment", repo_arg, number, body, kind=kind)
        add(sub, "close", cmd_item, "close", repo_arg, number, kind=kind)
        add(sub, "reopen", cmd_item, "reopen", repo_arg, number, kind=kind)
        if kind == "pr":
            add(sub, "diff", cmd_item, "show the diff", repo_arg, number, kind=kind)
            add(sub, "approve", cmd_item, "approve", repo_arg, number, body, kind=kind)
            add(sub, "request-changes", cmd_item, "request changes",
                repo_arg, number, body, kind=kind)
            add(sub, "merge", cmd_item, "merge", repo_arg, number, kind=kind)
            post = arg("--post", action="store_true", help="also post it as a comment")
            add(sub, "summarize", cmd_item, "Claude summary (sends the diff to Anthropic)",
                repo_arg, number, post, kind=kind)
            add(sub, "review", cmd_item, "Claude review (sends the diff to Anthropic)",
                repo_arg, number, post, kind=kind)
    return parser


def main(argv=None):
    # Windows would otherwise look for git and docker in the current folder first, where a
    # checkout may have put its own.
    os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    try:
        return args.func(args) or 0
    except HangarError as error:
        print(f"hangar: {clean(error)}", file=sys.stderr)
        return 1
