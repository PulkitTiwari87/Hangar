"""The `hangar` command."""

import argparse
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import __version__, forge_for
from .gitio import HangarError
from .local import git_config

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
    for c in item.get("line_comments", []):
        old = " (before the change)" if c["side"] == "old" else ""
        moved = " (outdated)" if c["outdated"] else ""
        print(f"\n-- {clean(c['author'])} on {clean(c['path'])}:{c['line']}{old}{moved}\n"
              f"   {clean(c['text'])}\n{clean(c['body'])}")
    if item.get("merge_blocked"):
        print("\nCannot be merged yet: " + clean(item["merge_blocked"]))


def emit(args, result, render):
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        render(result)


# Commands

def cmd_serve(args):
    from .server import serve
    if args.jobs < 1:
        raise HangarError("--jobs is at least 1")
    serve(args.port, args.url or os.environ.get("HANGAR_URL"),
          args.pages_url or os.environ.get("HANGAR_PAGES_URL"), args.jobs)


def _home():
    return Path(os.environ.get("HANGAR_HOME") or Path.home() / ".hangar")


def cmd_backup(args):
    from . import backup
    if args.command == "backup":
        if not (_home() / "hangar.db").is_file():
            raise HangarError(f"there is nothing to back up in {_home()}")
        count = backup.backup(_home(), args.directory)
        print(f"Backed up {count} repositories to {args.directory}, and checked the copy.\n"
              "It holds private code and password hashes: keep it as safe as the server.")
    else:
        count = backup.restore(args.directory, _home())
        print(f"Restored {count} repositories into {_home()}.")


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


def _show_status(status):
    branch = status["branch"] or "no branch (detached HEAD)"
    moved = f"  ahead {status['ahead']}, behind {status['behind']}" if status["upstream"] else ""
    print(f"On {clean(branch)}{moved}")
    if status["operation"]:
        print(f"A {status['operation']} is not finished.")
    if status["warning"]:
        print(status["warning"])
    groups = (("To be committed", [(f["status"], f["path"]) for f in status["staged"]]),
              ("Changed, not staged", [(f["status"], f["path"]) for f in status["unstaged"]]),
              ("Untracked", [("?", path) for path in status["untracked"]]),
              ("Conflicts", [("!", path) for path in status["conflicts"]]))
    for title, files in groups:
        if files:
            print(f"\n{title}:")
            for letter, path in files:
                print(f"  {letter} {clean(path)}")
    if not any(files for _, files in groups):
        print("Nothing to commit.")


def cmd_workspace(args):
    from . import workspace
    action = args.action
    if action == "clone":
        target = args.directory or args.url.rstrip("/").split("/")[-1].removesuffix(".git")
        workspace.clone(args.url, target, interactive=True)
        return print(f"Cloned. To use it in the web GUI: hangar workspace add {target} --user NAME")
    registry = workspace.Workspaces(_auth())
    if action == "add":
        added = registry.add(args.path, args.user)
        return print(f"Added {added['path']} for {args.user}.\nGit runs that folder's hooks and "
                     "filters as you, so only add folders you trust.")
    if action == "list":
        entries = [w for w in registry.list() if not args.user or w["user"] == args.user]
        return emit(args, entries, lambda es: print("\n".join(
            f"{w['id']}  {clean(w['user'])}  {clean(w['path'])}" for w in es) or "No folders added."))
    if action == "remove":
        registry.remove(args.id)
        return print("Removed. The folder itself is not touched.")

    folder = workspace.Folder(workspace.find_root(args.path), hosted=registry.forge.repos,
                              interactive=True)

    def inside(name):  # given relative to --path, wanted relative to the top of the working copy
        parent, leaf = os.path.split(os.path.abspath(os.path.join(args.path, name)))
        full = os.path.join(os.path.realpath(parent), leaf)  # a link is staged, not its target
        try:
            return os.path.relpath(full, os.path.realpath(folder.root)).replace(os.sep, "/")
        except ValueError:  # another drive
            raise HangarError(f"{name} is not in this working copy") from None

    def commit_of(name):  # a branch, tag, HEAD~2 or id, as the id the operation wants
        return folder._text("rev-parse", "--verify", "--end-of-options", f"{name}^{{commit}}")

    if action == "status":
        emit(args, folder.status(), _show_status)
    elif action == "diff":
        result = folder.diff(inside(args.file), args.staged)
        emit(args, result, lambda r: (show_diff(r["diff"]), r["note"] and print(r["note"])))
    elif action in ("stage", "unstage"):
        emit(args, getattr(folder, action)([inside(f) for f in args.files]), _show_status)
    elif action == "commit":
        folder.commit(args.message)
    elif action == "log":
        emit(args, folder.log(), lambda cs: table(
            [{**c, "sha": c["sha"][:10], "date": c["date"][:10]} for c in cs],
            "sha", "date", "author", "subject"))
    elif action == "branches":
        emit(args, folder.branches(), lambda bs: table(
            [{**b, "name": ("* " if b["current"] else "  ") + b["name"]} for b in bs],
            "name", "upstream", "track"))
    elif action == "stash":
        folder.stash(args.message, args.untracked)
    elif action == "stashes":
        emit(args, folder.stashes(), lambda ss: print("\n".join(
            f"{s['id'][:10]}  {s['date'][:10]}  {clean(s['message'])}" for s in ss) or "No stashes."))
    elif action == "unstash":
        emit(args, folder.stash_apply(args.id, pop=not args.keep), _show_status)
    elif action == "drop-stash":
        folder.stash_drop(args.id)
        print("Dropped. `hangar workspace backups` can bring it back.")
    elif action == "discard":
        emit(args, folder.discard([inside(f) for f in args.files]), _show_status)
        print("\nWhat was there is kept: see `hangar workspace stashes`.")
    elif action in ("merge", "rebase"):
        emit(args, getattr(folder, action)(args.name), _show_status)
    elif action in ("cherry-pick", "revert"):
        emit(args, getattr(folder, action.replace("-", "_"))(commit_of(args.commit)), _show_status)
    elif action == "reset":
        emit(args, folder.reset(commit_of(args.commit), args.mode, folder.status()["head"]),
             _show_status)
    elif action == "continue":
        emit(args, folder.finish(), _show_status)
    elif action == "abort":
        emit(args, folder.abort(folder.status()["head"]), _show_status)
    elif action == "resolve":
        emit(args, folder.resolve_with(inside(args.file), args.side), _show_status)
    elif action == "backups":
        emit(args, folder.backups(), lambda bs: print("\n".join(
            f"{b['name']}  {b['kind']}  {b['reason']}  {clean(b['subject'])}" for b in bs)
            or "No backups."))
    elif action == "restore":
        restored = folder.restore_backup(args.backup)["restored"]
        print(f"Restored as branch {restored}." if restored else "Restored into your files.")
    elif action == "ai":
        from . import assist
        path = inside(args.file) if args.file else None
        shown = assist.gather(folder, args.task, path, args.question)
        print(f"To be sent to Claude: {len(shown['content'])} characters")
        for name in shown["files"]:
            print(f"  {clean(name)}")
        if shown["skipped"]:
            print("Left out: " + clean(", ".join(shown["skipped"])))
        if args.show:
            print(clean(shown["content"]))
        if not args.yes and input("Send it? [y/N] ").strip().lower() != "y":
            return print("Nothing was sent.")
        answer = assist.suggest(folder, args.task, path, args.question, seen=shown["seen"])
        print("\n" + clean(answer["text"]))
    elif action == "blame":
        emit(args, folder.blame(inside(args.file)), lambda b: print("\n".join(
            f"{line['sha'][:8]} {clean(line['author'])[:16]:16} {line['number']:>5}  "
            f"{clean(line['text'])}" for line in b["lines"])))
    elif action == "reflog":
        emit(args, folder.reflog(), lambda es: print("\n".join(
            f"{e['sha'][:10]}  {e['name']}  {clean(e['what'])}" for e in es) or "Nothing yet."))
    elif action == "tags":
        emit(args, folder.tags(), lambda ts: print("\n".join(
            f"{clean(t['name'])}  {t['sha'][:10]}  {clean(t['subject'])}" for t in ts) or "No tags."))
    elif action == "tag":
        folder.create_tag(args.name, args.message, args.at and commit_of(args.at))
    elif action == "delete-tag":
        folder.delete_tag(args.name)
        print(f"Deleted {args.name}; `hangar workspace backups` keeps its commit.")
    elif action == "push-tag":
        folder.push_tag(args.name)
    elif action == "bisect":
        if args.step == "start":
            if len(args.commits) != 2:
                raise HangarError("usage: bisect start BAD GOOD")
            state = folder.bisect_start(*(commit_of(c) for c in args.commits))
        elif args.step == "status":
            state = folder.bisect()
        elif args.step == "reset":
            state = folder.bisect_reset()
        else:
            state = folder.bisect_mark(args.step)

        def show(state):
            if not state["on"]:
                print("No bisect is running.")
            elif state["found"]:
                print(f"{state['found'][:10]} is the first bad commit: {clean(state['subject'])}")
            else:
                print(f"Test this one: {state['head'][:10]} {clean(state['subject'])} "
                      f"({state['left']} left to rule out)")
        emit(args, state, show)
    elif action == "worktrees":
        emit(args, folder.worktrees(), lambda ws: print("\n".join(
            f"{clean(w['path'])}  {clean(w['branch'] or 'detached')}" for w in ws)))
    elif action == "worktree-add":
        print("Added " + folder.worktree_add(args.directory, args.branch_name))
    elif action == "worktree-remove":
        folder.worktree_remove(args.directory)
    elif action == "submodules":
        emit(args, folder.submodules(), lambda ss: print("\n".join(
            f"{clean(s['path'])}  {s['sha'][:10]}  {s['state']}" for s in ss) or "No submodules."))
    elif action == "submodule-update":
        folder.submodule_update()
    elif action == "branch":
        folder.create_branch(args.name)
    elif action == "switch":
        folder.switch(args.name)
    elif action == "delete-branch":
        folder.delete_branch(args.name, args.force)
        print(f"Deleted {args.name}.")
    else:
        if action != "push":
            return getattr(folder, action)()
        status = folder.status()
        if status["remote"]:
            print(f"Pushing {clean(status['branch'])} to {clean(status['remote']['name'])} "
                  f"({clean(status['remote']['url'])})")
        if args.force_with_lease and not status["upstream_head"]:
            raise HangarError("nothing to force over: fetch first")
        folder.push(lease=status["upstream_head"] if args.force_with_lease else None)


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
    elif args.action in ("delete", "rename"):
        if "/" in args.name:
            raise HangarError("delete or rename GitHub repositories on github.com")
        forge = forge_for(None)
        if args.action == "rename":
            forge.rename_repo(args.name, args.new_name)
            print(f"Renamed to {args.new_name}. Clones must be pointed at the new address:\n"
                  f"  git remote set-url origin http://127.0.0.1:8470/{args.new_name}.git")
        elif not args.yes:
            raise HangarError(f"this removes {args.name} with its issues and pull requests; "
                              "add --yes to go ahead")
        else:
            kept = forge.delete_repo(args.name, args.name)["kept"]
            print(f"Deleted {args.name}. Its git folder was moved to {kept}")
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
        target = args.directory or args.name.split("/")[-1]
        url = source.get("path") or source["clone_url"]
        code = subprocess.run(["git", "clone", "--", url, target]).returncode
        if not code and source.get("path"):
            # Pushes must go through the server, or they skip permissions and Actions.
            address = f"http://127.0.0.1:{args.port}/{args.name}.git"
            subprocess.run(["git", "-C", target, "remote", "set-url", "origin", address], check=True)
            print(f"origin is {address} (with `hangar serve` running)")
        return code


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
        item = forge.merge_pr(repo, number, method="squash" if args.squash else "merge")
    elif action in ("close", "reopen"):
        item = forge.set_state(repo, kind, number, "closed" if action == "close" else "open")
    else:
        verdict = {"approve": "approve", "request-changes": "request_changes"}.get(action)
        if getattr(args, "file", None):
            if "/" in repo:
                raise HangarError("comments on lines work for hosted repositories only")
            if args.line is None:
                raise HangarError("say which line with --line")
            item = forge.line_comment(repo, number, args.file, "old" if args.old else "new",
                                      args.line, args.body)
        else:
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


def cmd_package(args):
    if "/" in args.repo:
        raise HangarError("packages work for hosted repositories only")
    forge, action = forge_for(args.repo), args.action
    if action == "list":
        return emit(args, forge.list_packages(args.repo),
                    lambda ps: table(ps, "name", "version", "filename", "size", "author"))
    if action == "publish":
        source = Path(args.file)
        with source.open("rb") as stream:
            author = git_config("user.name", "cli")
            done = forge.publish_package(args.repo, args.name, args.version, source.name, stream,
                                         source.stat().st_size, author)
        return print(f"Published {done['filename']}  sha256 {done['sha256']}")
    if action == "delete":
        forge.delete_package(args.repo, args.name, args.version)
        return print(f"Deleted {args.name} {args.version}.")
    file, _, _ = forge.package_file(args.repo, args.name, args.version, args.file)
    target = Path(args.output or args.file)
    if target.exists():
        raise HangarError(f"{target} already exists")
    with file.open("rb") as source, target.open("xb") as out:  # never over an existing file
        shutil.copyfileobj(source, out)
    print(f"Saved {target}")


def cmd_pages(args):
    if "/" in args.repo:
        raise HangarError("pages work for hosted repositories only")
    forge = forge_for(args.repo)
    if args.action == "enable":
        settings = forge.set_pages(args.repo, True, args.branch, args.folder)
    elif args.action == "disable":
        settings = forge.set_pages(args.repo, False)
    else:
        settings = forge.pages_settings(args.repo)

    def show(s):
        if not s["enabled"]:
            return print("Pages is off.")
        print(f"Pages is on: branch {s['branch']}, folder /{s['folder']}")
        print(f"http://{s['site']}.localhost:{args.port}/  (with `hangar serve` running)")
        print("Anyone who can reach the server can read it without signing in.")
    emit(args, settings, show)


def cmd_branch(args):
    if "/" in args.repo:
        raise HangarError("protect branches of GitHub repositories on github.com")
    forge = forge_for(args.repo)
    if args.action == "protect":
        rules = forge.protect(args.repo, args.branch, args.approvals, args.checks)
    elif args.action == "unprotect":
        rules = forge.unprotect(args.repo, args.branch)
    else:
        rules = forge.protections(args.repo)
    emit(args, rules, lambda rs: table(rs, "branch", "approvals", "checks"))


def cmd_queue(args):
    if "/" in args.repo:
        raise HangarError("the merge queue works for hosted repositories only")
    forge = forge_for(args.repo)
    if args.action == "add":
        method = "squash" if args.squash else "merge"
        refused = 0
        for number in args.number:
            try:
                forge.queue_pr(args.repo, number, method)
                print(f"Queued #{number}")
            except HangarError as error:  # one bad number must not stop the rest
                print(f"#{number}: {error}", file=sys.stderr)
                refused += 1
        print("A running `hangar serve` lands them.")
        return 1 if refused else 0
    if args.action == "remove":
        forge.dequeue_pr(args.repo, args.number)
        print(f"Removed #{args.number} from the queue")
        return
    entries = [{**e, "state": state} for state in ("waiting", "dropped")
               for e in forge.merge_queue(args.repo, state)]
    emit(args, entries, lambda es: table(es, "number", "title", "state", "reason"))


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
        return p

    def arg(*flags, **options):
        return flags, options

    add(commands, "serve", cmd_serve, "start the web GUI and git server",
        arg("--port", type=int, default=8470),
        arg("--url", help="the public https address, when a proxy is in front"),
        arg("--pages-url", help="a separate domain for Pages, with --url"),
        arg("--jobs", type=int, default=1, help="Actions runs that may go on at once"))
    add(commands, "backup", cmd_backup, "copy everything into an empty folder", arg("directory"))
    add(commands, "restore", cmd_backup, "put a backup into an empty HANGAR_HOME",
        arg("directory"))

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
    add(repo, "delete", cmd_repo, "delete a repository", arg("name"),
        arg("--yes", action="store_true", help="really do it"))
    add(repo, "rename", cmd_repo, "give a repository a new name", arg("name"), arg("new_name"))

    branch = commands.add_parser("branch", help="protected branches").add_subparsers(
        dest="action", required=True)
    add(branch, "protect", cmd_branch, "change it only through pull requests", arg("repo"),
        arg("branch"), arg("--approvals", type=int, default=0, help="approvals a merge needs"),
        arg("--checks", action="store_true", help="and passing Actions runs"))
    add(branch, "unprotect", cmd_branch, "lift the protection", arg("repo"), arg("branch"))
    add(branch, "rules", cmd_branch, "list protected branches", arg("repo"))

    queue = commands.add_parser("queue", help="land many pull requests").add_subparsers(
        dest="action", required=True)
    add(queue, "add", cmd_queue, "land these when they are ready", arg("repo"),
        arg("number", type=int, nargs="+"), arg("--squash", action="store_true"))
    add(queue, "list", cmd_queue, "what is waiting and what was dropped", arg("repo"))
    add(queue, "remove", cmd_queue, "take one out", arg("repo"), arg("number", type=int))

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

    work = commands.add_parser("workspace", help="git on folders of your own").add_subparsers(
        dest="action", required=True)
    here = arg("--path", default=".", help="the working copy (default: the current folder)")
    add(work, "add", cmd_workspace, "let an account use a folder in the web GUI",
        arg("path", nargs="?", default="."), arg("--user", required=True))
    add(work, "list", cmd_workspace, "folders that have been added", arg("--user"))
    add(work, "remove", cmd_workspace, "forget a folder", arg("id", type=int))
    add(work, "clone", cmd_workspace, "clone any git address", arg("url"), arg("directory", nargs="?"))
    add(work, "status", cmd_workspace, "what has changed", here)
    add(work, "diff", cmd_workspace, "show one file's changes", arg("file"),
        arg("--staged", action="store_true"), here)
    add(work, "stage", cmd_workspace, "put files in the next commit", arg("files", nargs="+"), here)
    add(work, "unstage", cmd_workspace, "take files out of it", arg("files", nargs="+"), here)
    add(work, "commit", cmd_workspace, "commit what is staged", arg("-m", "--message", required=True),
        here)
    add(work, "log", cmd_workspace, "recent commits", here)
    add(work, "branches", cmd_workspace, "list branches", here)
    add(work, "branch", cmd_workspace, "create a branch and switch to it", arg("name"), here)
    add(work, "switch", cmd_workspace, "switch branch", arg("name"), here)
    add(work, "delete-branch", cmd_workspace, "delete a merged branch", arg("name"),
        arg("--force", action="store_true", help="even if unmerged; a backup is kept"), here)
    add(work, "fetch", cmd_workspace, "see what the remote has", here)
    add(work, "pull", cmd_workspace, "move forward to the remote (never merges)", here)
    add(work, "push", cmd_workspace, "send this branch", here,
        arg("--force-with-lease", action="store_true",
            help="replace the remote branch, if it is still what you last fetched"))
    add(work, "stash", cmd_workspace, "set changes aside", arg("-m", "--message", default=""),
        arg("-u", "--untracked", action="store_true"), here)
    add(work, "stashes", cmd_workspace, "list what was set aside", here)
    add(work, "unstash", cmd_workspace, "bring a stash back", arg("id"),
        arg("--keep", action="store_true", help="leave it in the list too"), here)
    add(work, "drop-stash", cmd_workspace, "remove a stash; a backup is kept", arg("id"), here)
    add(work, "discard", cmd_workspace, "put files back as committed, keeping a stash",
        arg("files", nargs="+"), here)
    add(work, "merge", cmd_workspace, "merge a branch into this one", arg("name"), here)
    add(work, "rebase", cmd_workspace, "replay this branch onto another", arg("name"), here)
    add(work, "cherry-pick", cmd_workspace, "copy one commit here", arg("commit"), here)
    add(work, "revert", cmd_workspace, "undo one commit with a new one", arg("commit"), here)
    reset = add(work, "reset", cmd_workspace, "move this branch to a commit; a backup is kept",
                arg("commit"), here)
    how = reset.add_mutually_exclusive_group()
    for mode in ("soft", "hard"):
        how.add_argument(f"--{mode}", action="store_const", const=mode, dest="mode")
    reset.set_defaults(mode="mixed")
    add(work, "continue", cmd_workspace, "carry on once conflicts are resolved", here)
    add(work, "abort", cmd_workspace, "give up a merge, rebase, cherry-pick or revert", here)
    resolve = add(work, "resolve", cmd_workspace, "take one side of a conflicted file", arg("file"),
                  here)
    side = resolve.add_mutually_exclusive_group(required=True)
    for name in ("ours", "theirs"):
        side.add_argument(f"--{name}", action="store_const", const=name, dest="side")
    add(work, "blame", cmd_workspace, "who last changed each line", arg("file"), here)
    add(work, "reflog", cmd_workspace, "where HEAD has been", here)
    add(work, "tags", cmd_workspace, "list tags", here)
    add(work, "tag", cmd_workspace, "create a tag", arg("name"), arg("-m", "--message", default=""),
        arg("--at", help="the commit to tag (default: HEAD)"), here)
    add(work, "delete-tag", cmd_workspace, "delete a tag; a backup is kept", arg("name"), here)
    add(work, "push-tag", cmd_workspace, "send a tag to the remote", arg("name"), here)
    add(work, "bisect", cmd_workspace, "find the commit that broke something",
        arg("step", choices=["start", "good", "bad", "skip", "status", "reset"]),
        arg("commits", nargs="*", help="for start: BAD GOOD"), here)
    add(work, "worktrees", cmd_workspace, "list working copies of this repository", here)
    add(work, "worktree-add", cmd_workspace, "add another working copy", arg("directory"),
        arg("branch_name", metavar="BRANCH"), here)
    add(work, "worktree-remove", cmd_workspace, "remove one without changes", arg("directory"), here)
    add(work, "submodules", cmd_workspace, "list submodules", here)
    add(work, "submodule-update", cmd_workspace, "fetch the submodules' commits", here)
    add(work, "ai", cmd_workspace, "ask Claude; it only suggests",
        arg("task", choices=["commit", "explain", "conflict", "readme", "pr"]),
        arg("file", nargs="?", help="the conflicted file, for `conflict`"),
        arg("--question", default=""), arg("--show", action="store_true", help="print what is sent"),
        arg("--yes", action="store_true", help="send without asking"), here)
    add(work, "backups", cmd_workspace, "copies kept before risky changes", here)
    add(work, "restore", cmd_workspace, "bring a backup back", arg("backup"), here)
    add(repo, "list", cmd_repo, "list repositories",
        arg("--github", action="store_true", help="your GitHub repositories"))
    add(repo, "view", cmd_repo, "show one repository", arg("name"))
    add(repo, "clone", cmd_repo, "clone a repository", arg("name"), arg("directory", nargs="?"),
        arg("--port", type=int, default=8470, help="where the server listens"))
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
    package = commands.add_parser("package", help="published files").add_subparsers(
        dest="action", required=True)
    add(package, "list", cmd_package, "list packages", repo_arg)
    add(package, "publish", cmd_package, "publish a file as a name and version", repo_arg,
        arg("name"), arg("version"), arg("file"))
    add(package, "download", cmd_package, "download one file", repo_arg, arg("name"),
        arg("version"), arg("file"), arg("-o", "--output"))
    add(package, "delete", cmd_package, "delete a version", repo_arg, arg("name"), arg("version"))
    pages = commands.add_parser("pages", help="serve a branch as a web site").add_subparsers(
        dest="action", required=True)
    add(pages, "enable", cmd_pages, "turn it on: the files become public", repo_arg,
        arg("--branch", default="main"), arg("--folder", default=""),
        arg("--port", type=int, default=8470))
    for name, text in (("disable", "turn it off"), ("status", "show the address")):
        add(pages, name, cmd_pages, text, repo_arg, arg("--port", type=int, default=8470))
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
        on_line = [] if kind != "pr" else [
            arg("--file", help="comment on a line of this file's changes"), arg("--line", type=int),
            arg("--old", action="store_true", help="the line as it was before the change")]
        add(sub, "comment", cmd_item, "comment", repo_arg, number, body, *on_line, kind=kind)
        add(sub, "close", cmd_item, "close", repo_arg, number, kind=kind)
        add(sub, "reopen", cmd_item, "reopen", repo_arg, number, kind=kind)
        if kind == "pr":
            add(sub, "diff", cmd_item, "show the diff", repo_arg, number, kind=kind)
            add(sub, "approve", cmd_item, "approve", repo_arg, number, body, kind=kind)
            add(sub, "request-changes", cmd_item, "request changes",
                repo_arg, number, body, kind=kind)
            add(sub, "merge", cmd_item, "merge", repo_arg, number,
                arg("--squash", action="store_true", help="as one new commit"), kind=kind)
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
