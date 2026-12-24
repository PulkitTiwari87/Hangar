"""Project boards: one repository's issues, pull requests and notes in three columns."""

from .gitio import HangarError

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT NOT NULL, title TEXT NOT NULL,
    created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cards (
    id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER NOT NULL, number INTEGER, note TEXT,
    col TEXT NOT NULL, position INTEGER NOT NULL);
"""

COLUMNS = ("todo", "doing", "done")
MAX_NOTE = 500


def _column(name):
    if name not in COLUMNS:
        raise HangarError("column is todo, doing or done")
    return name


class Projects:
    """Mixed into LocalForge. Every lookup matches the repository as well as the id."""

    def _project(self, db, repo, id):
        row = db.execute("SELECT * FROM projects WHERE repo=? AND id=?", (repo, int(id))).fetchone()
        if not row:
            raise HangarError(f"no such project: {id}", 404)
        return row

    def _end(self, db, project, column):
        return db.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM cards "
                          "WHERE project_id=? AND col=?", (project, column)).fetchone()[0]

    def list_projects(self, repo):
        self.path(repo)
        with self._db() as db:
            return [dict(r) for r in db.execute(
                "SELECT p.id, p.title, p.created, COUNT(c.id) AS cards FROM projects p "
                "LEFT JOIN cards c ON c.project_id=p.id WHERE p.repo=? GROUP BY p.id ORDER BY p.id",
                (repo,))]

    def create_project(self, repo, title):
        from .local import now, required
        self.path(repo)
        title = required(title, "title")[:200]
        with self._db(write=True) as db:
            number = db.execute("INSERT INTO projects (repo, title, created) VALUES (?,?,?)",
                                (repo, title, now())).lastrowid
        return self.get_project(repo, number)

    def get_project(self, repo, id):
        self.path(repo)
        with self._db() as db:
            project = self._project(db, repo, id)
            cards = db.execute(
                "SELECT c.id, c.number, c.note, c.col, i.kind, i.title, i.state FROM cards c "
                "LEFT JOIN items i ON i.repo=? AND i.number=c.number "
                "WHERE c.project_id=? ORDER BY c.position, c.id", (repo, project["id"])).fetchall()
        columns = {name: [dict(c) for c in cards if c["col"] == name] for name in COLUMNS}
        return {"id": project["id"], "title": project["title"], "columns": columns}

    def delete_project(self, repo, id):
        self.path(repo)
        with self._db(write=True) as db:
            number = self._project(db, repo, id)["id"]
            db.execute("DELETE FROM cards WHERE project_id=?", (number,))
            db.execute("DELETE FROM projects WHERE id=?", (number,))
        return self.list_projects(repo)

    def add_card(self, repo, id, number=None, note=None, column="todo"):
        """A card is an issue or pull request of this repository, or a short note."""
        self.path(repo)
        column = _column(column or "todo")
        note = (note or "").strip()[:MAX_NOTE] or None
        number = int(number) if number not in (None, "") else None
        if (number is None) == (note is None):
            raise HangarError("give either an issue or pull request number, or a note")
        with self._db(write=True) as db:
            project = self._project(db, repo, id)["id"]
            if number is not None and not db.execute(
                    "SELECT 1 FROM items WHERE repo=? AND number=?", (repo, number)).fetchone():
                raise HangarError(f"no such issue or pull request: #{number}", 404)
            db.execute("INSERT INTO cards (project_id, number, note, col, position) VALUES (?,?,?,?,?)",
                       (project, number, note, column, self._end(db, project, column)))
        return self.get_project(repo, id)

    def move_card(self, repo, id, card, column):
        self.path(repo)
        column = _column(column)
        with self._db(write=True) as db:
            project = self._project(db, repo, id)["id"]
            moved = db.execute("UPDATE cards SET col=?, position=? WHERE id=? AND project_id=?",
                               (column, self._end(db, project, column), int(card), project)).rowcount
            if not moved:
                raise HangarError(f"no such card: {card}", 404)
        return self.get_project(repo, id)

    def remove_card(self, repo, id, card):
        self.path(repo)
        with self._db(write=True) as db:
            project = self._project(db, repo, id)["id"]
            if not db.execute("DELETE FROM cards WHERE id=? AND project_id=?",
                              (int(card), project)).rowcount:
                raise HangarError(f"no such card: {card}", 404)
        return self.get_project(repo, id)
