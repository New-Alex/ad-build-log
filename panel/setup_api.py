"""Panel endpoints for creating a project and card without a handwritten brief."""
from pathlib import Path

import project_setup
from check_evidence import outside_repo


def inspect(data):
    return project_setup.inspect(data["repo"], data.get("query", ""))


def save(app, data):
    repo = project_setup.git_root(data["repo"])
    outside_repo(app.database, repo)
    return {"config": str(project_setup.save(repo, data["config"], data["check"]))}


def create(app, data):
    repo = project_setup.git_root(data["repo"])
    config = Path(data["config"]).resolve(strict=True)
    brief = {**data["brief"], "repo": str(repo), "config": str(config)}
    return {"id": app.create(brief, config.parent)}


def link(app, data):
    task = app.task(data["task"])
    test = data["test"]
    discovered = inspect({"repo": task["repo"], "query": test})["tests"]
    if test not in discovered:
        raise ValueError("Choose a discovered test before linking it")
    with app.db:
        app.db.execute("BEGIN IMMEDIATE")
        if app.tree_blocker(task["repo"]):
            raise ValueError("Wait until the current check has stopped")
        result = app.db.execute("""UPDATE criteria SET test=?,pending_test=0
                                   WHERE task=? AND id=? AND pending_test=1""",
                                (test, task["id"], data["criterion"]))
        if result.rowcount != 1:
            raise ValueError("The criterion is no longer waiting for a test")
    return {"saved": True}
