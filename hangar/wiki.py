"""A repository's wiki: Markdown pages kept in the repository itself, under refs/wiki/main.

It has git's history, goes when the repository goes, and is not copied into forks. The server
neither offers nor accepts it over git, so pages change only through these methods.
"""

import re

from . import gitio
from .gitio import HangarError

REF = "refs/wiki/main"
MAX_BODY = 200_000
_PAGE = re.compile(r"\w[\w -]{0,79}")  # flat names: letters, digits, spaces, - and _


def check_page(name):
    if not isinstance(name, str) or not _PAGE.fullmatch(name.strip()):
        raise HangarError("a page name is up to 80 letters, digits, spaces, - or _")
    return name.strip()


class Wiki:
    """Mixed into LocalForge."""

    def _wiki_head(self, directory):
        code, out = gitio.run(directory, "rev-parse", "--verify", "--quiet", REF, ok=(0, 1))
        return None if code else out.decode().strip()

    def _wiki_pages(self, directory, commit):
        """{page name: blob id} at a commit."""
        if not commit:
            return {}
        pages = {}
        for record in gitio.run(directory, "ls-tree", "-z", commit)[1].split(b"\0"):
            if record:
                meta, name = record.split(b"\t", 1)
                pages[name.decode("utf-8").removesuffix(".md")] = meta.split()[2].decode()
        return pages

    def _find(self, pages, name):
        """The stored spelling of a page name; names that differ only by case are one page."""
        return next((p for p in pages if p.casefold() == name.casefold()), None)

    def list_pages(self, repo):
        directory = self.path(repo)
        pages = self._wiki_pages(directory, self._wiki_head(directory))
        return [{"page": name} for name in sorted(pages, key=str.casefold)]

    def get_page(self, repo, page, revision=None):
        directory = self.path(repo)
        name = check_page(page)
        head = self._wiki_head(directory)
        commit = head
        if revision and head:
            commit = gitio.resolve(directory, revision)
            # Only the wiki's own past: not any commit that happens to be in the repository.
            if gitio.run(directory, "merge-base", "--is-ancestor", commit, head, ok=(0, 1))[0]:
                raise HangarError(f"no such revision: {revision}", 404)
        pages = self._wiki_pages(directory, commit)
        found = self._find(pages, name)
        if not found:
            raise HangarError(f"no such page: {name}", 404)
        body = gitio.run(directory, "cat-file", "blob", pages[found])[1].decode("utf-8", "replace")
        return {"page": found, "body": body, "blob": pages[found],
                "history": gitio.log(directory, head, 100, path=found + ".md")}

    def save_page(self, repo, page, body, base=None):
        """`base` is the blob the editor started from, "" for a new page; None skips the check."""
        directory = self.path(repo)
        name = check_page(page)
        if not isinstance(body, str) or len(body) > MAX_BODY:
            raise HangarError(f"a page is text of at most {MAX_BODY} characters")
        with self._db(write=True):  # one writer at a time
            head = self._wiki_head(directory)
            pages = self._wiki_pages(directory, head)
            name = self._find(pages, name) or name
            if base is not None and base != pages.get(name, ""):
                raise HangarError("someone else changed this page; reload it and edit again", 409)
            out = gitio.run(directory, "hash-object", "-w", "--stdin", input=body.encode())[1]
            pages[name] = out.decode().strip()
            self._commit_wiki(directory, head, pages, f"Update {name}")
        return self.get_page(repo, name)

    def delete_page(self, repo, page):
        directory = self.path(repo)
        name = check_page(page)
        with self._db(write=True):
            head = self._wiki_head(directory)
            pages = self._wiki_pages(directory, head)
            found = self._find(pages, name)
            if not found:
                raise HangarError(f"no such page: {name}", 404)
            del pages[found]
            self._commit_wiki(directory, head, pages, f"Delete {found}")
        return self.list_pages(repo)

    def _commit_wiki(self, directory, head, pages, message):
        entries = b"".join(f"100644 blob {blob}\t{name}.md\0".encode() for name, blob in pages.items())
        tree = gitio.run(directory, "mktree", "-z", input=entries)[1].decode().strip()
        author, email = self.identity()
        env = {"GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": email,
               "GIT_COMMITTER_NAME": author, "GIT_COMMITTER_EMAIL": email}
        parents = ["-p", head] if head else []
        commit = gitio.text(directory, "commit-tree", tree, *parents, "-m", message, env=env).strip()
        # Compare-and-swap: fails if the wiki moved since we read it.
        gitio.run(directory, "update-ref", REF, commit, head or "0" * 40)
