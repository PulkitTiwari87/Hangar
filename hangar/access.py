"""Who may do what with a hosted repository.

A repository is owned by a user or an organisation. A person's role is the highest of:
server administrator or owner (admin), organisation member (read), collaborator (as granted),
and `internal` visibility (read). A repository with no recorded owner, which is every one made
before permissions existed, is for server administrators only.
"""

from .gitio import HangarError

SCHEMA = """
CREATE TABLE IF NOT EXISTS repos (
    name TEXT PRIMARY KEY, owner_user INTEGER, owner_org INTEGER, visibility TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS collaborators (
    repo TEXT NOT NULL, user_id INTEGER NOT NULL, role TEXT NOT NULL, PRIMARY KEY (repo, user_id));
CREATE TABLE IF NOT EXISTS stars (
    repo TEXT NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY (repo, user_id));
"""

ROLES = {"read": 1, "write": 2, "admin": 3}
_NAMES = {level: name for name, level in ROLES.items()}
VISIBILITIES = ("private", "internal")  # internal: every account can read; nothing is anonymous


class Access:
    def __init__(self, auth):
        self.auth = auth
        self.forge = auth.forge

    # Roles

    def _levels(self, db, user):
        """{repository: level} for everything a person who is not a server admin can reach."""
        levels = {}
        rows = db.execute(
            "SELECT r.name, r.owner_user, r.visibility, m.role FROM repos r "
            "LEFT JOIN org_members m ON m.org_id=r.owner_org AND m.user_id=?", (user["id"],))
        for row in rows:
            if row["owner_user"] == user["id"] or row["role"] == "owner":
                levels[row["name"]] = ROLES["admin"]
            elif row["role"] or row["visibility"] == "internal":
                levels[row["name"]] = ROLES["read"]
        for row in db.execute("SELECT repo, role FROM collaborators WHERE user_id=?", (user["id"],)):
            levels[row["repo"]] = max(levels.get(row["repo"], 0), ROLES[row["role"]])
        return levels

    def _level(self, db, user, repo):
        return ROLES["admin"] if user["admin"] else self._levels(db, user).get(repo, 0)

    def require(self, user, repo, needed):
        with self.forge._db() as db:
            level = self._level(db, user, repo)
        if not level:  # the same answer as for a repository that does not exist
            raise HangarError(f"no such repository: {repo}", 404)
        if level < ROLES[needed]:
            raise HangarError(f"you need {needed} access to {repo}", 403)

    def readable(self, user):
        """The names the person may see, or None for a server administrator, who sees all."""
        if user["admin"]:
            return None
        with self.forge._db() as db:
            return set(self._levels(db, user))

    # Ownership

    def _principal(self, db, name):
        """("user" | "org", id) for an account or organisation name."""
        for kind, table in (("user", "users"), ("org", "orgs")):
            row = db.execute(f"SELECT id FROM {table} WHERE name=?", (name,)).fetchone()
            if row:
                return kind, row["id"]
        raise HangarError(f"no such user or organisation: {name}", 404)

    def owns(self, user, repo):
        """True for the owner itself (or an owner of the owning organisation)."""
        with self.forge._db() as db:
            return db.execute(
                "SELECT 1 FROM repos r LEFT JOIN org_members m "
                "ON m.org_id=r.owner_org AND m.user_id=? AND m.role='owner' "
                "WHERE r.name=? AND (r.owner_user=? OR m.user_id IS NOT NULL)",
                (user["id"], repo, user["id"])).fetchone() is not None

    def can_create_under(self, user, owner):
        if user["admin"]:
            return True
        with self.forge._db() as db:
            try:
                kind, number = self._principal(db, owner)
            except HangarError:
                return False
            if kind == "user":
                return number == user["id"]
            return db.execute(
                "SELECT 1 FROM org_members WHERE org_id=? AND user_id=? AND role='owner'",
                (number, user["id"])).fetchone() is not None

    def check_owner(self, name):
        with self.forge._db() as db:
            self._principal(db, name)

    def _row(self, db, repo):
        db.execute("INSERT OR IGNORE INTO repos (name, visibility) VALUES (?, 'private')", (repo,))

    def set_owner(self, repo, owner):
        self.forge.path(repo)
        with self.forge._db(write=True) as db:
            kind, number = self._principal(db, owner)
            self._row(db, repo)
            db.execute("UPDATE repos SET owner_user=?, owner_org=? WHERE name=?",
                       (number if kind == "user" else None,
                        number if kind == "org" else None, repo))
        return self.describe(repo)

    def set_visibility(self, repo, visibility):
        self.forge.path(repo)
        if visibility not in VISIBILITIES:
            raise HangarError("visibility is private or internal")
        with self.forge._db(write=True) as db:
            self._row(db, repo)
            db.execute("UPDATE repos SET visibility=? WHERE name=?", (visibility, repo))
        return self.describe(repo)

    def grant(self, repo, user, role):
        self.forge.path(repo)
        if role not in ROLES:
            raise HangarError("role is read, write or admin")
        with self.forge._db(write=True) as db:
            db.execute("INSERT OR REPLACE INTO collaborators VALUES (?,?,?)",
                       (repo, self.auth._user(db, user)["id"], role))
        return self.describe(repo)

    def revoke(self, repo, user):
        self.forge.path(repo)
        with self.forge._db(write=True) as db:
            gone = db.execute("DELETE FROM collaborators WHERE repo=? AND user_id=?",
                              (repo, self.auth._user(db, user)["id"])).rowcount
        if not gone:
            raise HangarError(f"{user} is not a collaborator", 404)
        return self.describe(repo)

    def _owners(self, db):
        rows = db.execute(
            "SELECT r.name, COALESCE(u.name, o.name) AS owner, r.visibility FROM repos r "
            "LEFT JOIN users u ON u.id=r.owner_user LEFT JOIN orgs o ON o.id=r.owner_org")
        return {r["name"]: (r["owner"], r["visibility"]) for r in rows}

    def describe(self, repo):
        self.forge.path(repo)
        with self.forge._db() as db:
            owner, visibility = self._owners(db).get(repo, (None, "private"))
            collaborators = [dict(r) for r in db.execute(
                "SELECT u.name AS user, c.role FROM collaborators c JOIN users u ON u.id=c.user_id "
                "WHERE c.repo=? ORDER BY u.name", (repo,))]
        return {"owner": owner, "visibility": visibility, "collaborators": collaborators}

    # Stars

    def star(self, user, repo, on=True):
        self.forge.path(repo)
        with self.forge._db(write=True) as db:
            if on:
                db.execute("INSERT OR IGNORE INTO stars VALUES (?,?)", (repo, user["id"]))
            else:
                db.execute("DELETE FROM stars WHERE repo=? AND user_id=?", (repo, user["id"]))

    def starred(self, name):
        """What this person has starred and may still see."""
        with self.forge._db() as db:
            row = self.auth._user(db, name)
            user = {"id": row["id"], "admin": bool(row["admin"])}
            names = [r["repo"] for r in db.execute(
                "SELECT repo FROM stars WHERE user_id=? ORDER BY repo", (user["id"],))]
            levels = None if user["admin"] else self._levels(db, user)
        return [n for n in names if levels is None or n in levels]

    def annotate(self, user, repos):
        """Add role, owner, visibility, stars and the parent (if readable) to repository summaries."""
        with self.forge._db() as db:
            levels = {} if user["admin"] else self._levels(db, user)
            owners = self._owners(db)
            counts = dict(db.execute(
                "SELECT repo, COUNT(*) FROM stars JOIN users ON users.id=stars.user_id GROUP BY repo"))
            mine = {r[0] for r in db.execute("SELECT repo FROM stars WHERE user_id=?", (user["id"],))}
            parents = dict(db.execute("SELECT repo, parent FROM forks"))
        for repo in repos:
            name = repo["name"]
            owner, visibility = owners.get(name, (None, "private"))
            parent = parents.get(name)
            repo["parent"] = parent if parent and (user["admin"] or parent in levels) else None
            repo.update(role=_NAMES.get(ROLES["admin"] if user["admin"] else levels.get(name, 0)),
                        owner=owner, visibility=visibility, stars=counts.get(name, 0),
                        starred=name in mine)
        return repos
