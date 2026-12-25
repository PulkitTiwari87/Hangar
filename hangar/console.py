"""A git console for the workspace that can only read.

The words come from a web page, so none are trusted: the command and each option must be in the
table below, and no word may point outside the folder. Anything that changes something has its
own button or command instead.
"""

import os
import re
import shlex

from . import gitio
from .gitio import HangarError
from .workspace import hide_credentials

# command: (options it may have, words: None for revisions and paths, else the only words allowed)
COMMANDS = {
    "status": ("-s --short -b --branch --ignored", None),
    "log": ("--oneline --graph --all --stat --decorate -p --patch --name-status --name-only "
            "--first-parent --no-merges --merges --reverse --follow", None),
    "show": ("--stat --name-status --name-only --oneline -p --patch", None),
    "diff": ("--stat --cached --staged --name-status --name-only --word-diff", None),
    "blame": ("-w -M -C", None),
    "grep": ("-n -i -w -l -c -E -F --heading --break", None),
    "shortlog": ("-s -n -e -sn -sne", None),
    "describe": ("--tags --always --long --dirty", None),
    "rev-parse": ("--short --abbrev-ref", None),
    "ls-files": ("--others --ignored --exclude-standard --modified --deleted", None),
    "branch": ("-a -r -v -vv --all --remotes --merged --no-merged", ()),
    "tag": ("-l --list -n", ()),
    "remote": ("-v --verbose", ()),
    "reflog": ("--all", ("show",)),
    "stash": ("", ("list",)),
    "worktree": ("--porcelain", ("list",)),
    "submodule": ("", ("status",)),
}
_NEEDS_WORD = ("stash", "worktree", "submodule")  # alone, they would do something else
_VALUED = re.compile(r"-n\d+|--max-count=\d+|--(since|until|author|grep)=.*", re.S)
_NO_HELPERS = ("--no-ext-diff", "--no-textconv")  # programs a folder's settings could name
_ADDED = {"log": (*_NO_HELPERS, "--no-show-signature"),
          "show": (*_NO_HELPERS, "--no-show-signature"), "diff": _NO_HELPERS,
          "blame": ("--no-textconv",), "grep": ("--no-textconv",),
          "reflog": ("--no-show-signature",)}


def _outside(root, word):
    """Whether a word could name a file outside the folder, or one inside `.git`."""
    parts = [p.lower() for p in re.split(r"[/\\]", word)]
    if ".." in parts or ".git" in parts or word.startswith(("/", "\\")):
        return True
    if re.match(r"[A-Za-z]:", word):
        return True
    file = root / word
    try:
        return os.path.lexists(file) and not file.resolve().is_relative_to(root.resolve())
    except (OSError, ValueError):
        return True


def parse(root, command):
    """The arguments for git, or HangarError."""
    if not isinstance(command, str) or len(command) > 2000 or "\0" in command:
        raise HangarError("type a git command")
    try:
        words = shlex.split(command)
    except ValueError as error:
        raise HangarError(f"cannot read that command: {error}") from None
    if words[:1] == ["git"]:
        words = words[1:]
    if not words or words[0] not in COMMANDS:
        raise HangarError(f"only commands that read can be run here: {', '.join(COMMANDS)}")
    name, rest = words[0], words[1:]
    options, only = COMMANDS[name]
    positional, paths_only = [], False
    for word in rest:
        if word == "--" and only is None and not paths_only:
            paths_only = True
        elif word.startswith("-") and not paths_only:
            if word not in options.split() and not (name in ("log", "shortlog")
                                                    and _VALUED.fullmatch(word)):
                raise HangarError(f"`{word}` is not allowed for `{name}` here; allowed: "
                                  f"{options or 'none'}")
        else:
            positional.append(word)
    if only is not None:
        if any(word not in only for word in positional) or (
                name in _NEEDS_WORD and len(positional) != 1):
            raise HangarError(f"only `{name} {' '.join(only)}` can be run here" if only
                              else f"`{name}` can only list here")
    else:
        checked = positional[1:] if name == "grep" else positional  # the first is the pattern
        for word in checked:
            if _outside(root, word):
                raise HangarError(f"`{word}` points outside the folder")
    if name == "reflog":
        rest = [w for w in rest if w != "show"]
        return ["reflog", "show", *_ADDED[name], *rest]
    if name == "shortlog" and not positional:
        rest = [*rest, "HEAD"]  # without one it would read from standard input
    return [name, *_ADDED.get(name, ()), *rest]


def run(folder, command):
    args = parse(folder.root, command)
    with folder._held():
        out = folder._git("-c", "color.ui=false", *args, ok=(0, 1),
                          limit=gitio.MAX_DIFF + 1)[1]
    return {"output": hide_credentials(gitio.clip(out.decode("utf-8", "replace")))}
