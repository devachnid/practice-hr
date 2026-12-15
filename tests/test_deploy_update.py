"""deploy/update: the redeploy steps in one command, with a copy of the
database taken before it is migrated."""
import os
import re
import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parent.parent / "deploy"

# --- deploy/update -------------------------------------------------------------
# Run for real against a throwaway origin and a clone standing in for
# /srv/practice-hr. `id`, `systemctl`, pip and deploy/manage are stand-ins
# that write what they were asked to a log; git is real.

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.org", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env={**os.environ, **GIT_ENV})


def _stub(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


@pytest.fixture
def box(tmp_path):
    """origin (a work tree that pushes), the box (a clone), installed units, stand-ins."""
    origin, box, units, bin_ = (tmp_path / n for n in ("origin", "box", "units", "bin"))
    log = tmp_path / "log"
    (origin / "deploy").mkdir(parents=True)
    (origin / "deploy" / "update").write_text((DEPLOY / "update").read_text())
    (origin / "deploy" / "update").chmod(0o755)
    _stub(origin / "deploy" / "manage", f'echo "manage $*" >> {log}\n[ "$1 $2" != "check --deploy" ] || [ ! -e {tmp_path}/fail-check ]\n')
    (origin / "deploy" / "gunicorn.service").write_text("[Service]\nExecStart=old\n")
    (origin / "deploy" / "hr-nightly.timer").write_text("[Timer]\nOnCalendar=old\n")
    (origin / "deploy" / "hr-pbs.service").write_text("[Service]\n")
    (origin / "deploy" / "hr-backup-pbs.conf").write_text("[Service]\nold\n")
    (origin / "requirements.txt").write_text("django\n")
    (origin / ".gitignore").write_text(".venv/\n")
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "add", ".")
    _git(origin, "commit", "-q", "-m", "first")
    _git(tmp_path, "clone", "-q", str(origin), str(box))
    _stub(box / ".venv" / "bin" / "pip", f'echo "pip $*" >> {log}\n')
    _stub(bin_ / "id", 'echo 0\n')
    _stub(bin_ / "systemctl", f'echo "systemctl $*" >> {log}\n')
    _stub(bin_ / "systemd-run", f'echo "systemd-run $*" >> {log}\n[ ! -e {tmp_path}/fail-backup ]\n')
    (units / "hr-backup.service.d").mkdir(parents=True)
    for src, name in (("gunicorn.service", "practice-hr.service"), ("hr-nightly.timer", "hr-nightly.timer")):
        (units / name).write_text((origin / "deploy" / src).read_text())
    (units / "hr-backup.service.d" / "pbs.conf").write_text((origin / "deploy" / "hr-backup-pbs.conf").read_text())

    def run():
        env = {**os.environ, **GIT_ENV, "PATH": f"{bin_}:{os.environ['PATH']}", "PRACTICE_HR_UNITS": str(units)}
        r = subprocess.run(["sh", str(box / "deploy" / "update")], capture_output=True, text=True, env=env)
        lines = log.read_text().splitlines() if log.exists() else []
        log.unlink(missing_ok=True)
        return r, lines

    return {"origin": origin, "box": box, "units": units, "tmp": tmp_path, "run": run}


def test_update_pulls_then_runs_the_redeploy_steps_in_order(box):
    (box["origin"] / "requirements.txt").write_text("django\nopenpyxl\n")
    _git(box["origin"], "commit", "-q", "-am", "second")
    r, log = box["run"]()
    assert r.returncode == 0, r.stderr
    assert (box["box"] / "requirements.txt").read_text() == "django\nopenpyxl\n"
    backup = log.pop(1)
    assert log == ["pip install --quiet --disable-pip-version-check -r requirements.txt", "manage migrate --noinput",
                   "manage collectstatic --noinput", "manage check --deploy", "systemctl restart practice-hr"]
    assert backup.startswith("systemd-run ") and backup.endswith(f"{box['box']}/deploy/backup.sh before-update")
    assert "--uid=practice-hr" in backup and "StateDirectory=practice-hr" in backup and "UMask=0077" in backup
    assert "Practice HR updated:" in r.stdout


def test_update_copies_changed_installed_units_and_names_new_ones(box):
    o = box["origin"] / "deploy"
    (o / "gunicorn.service").write_text("[Service]\nExecStart=new\n")
    (o / "hr-nightly.timer").write_text("[Timer]\nOnCalendar=new\n")
    (o / "hr-backup-pbs.conf").write_text("[Service]\nnew\n")
    (o / "hr-pbs.service").write_text("[Service]\nchanged\n")           # not installed here: left alone
    (o / "hr-new.timer").write_text("[Timer]\n")
    _git(box["origin"], "add", ".")
    _git(box["origin"], "commit", "-q", "-m", "units")
    r, log = box["run"]()
    assert r.returncode == 0, r.stderr
    u = box["units"]
    assert (u / "practice-hr.service").read_text().endswith("new\n")              # gunicorn.service, installed under its name
    assert (u / "hr-nightly.timer").read_text().endswith("new\n")
    assert (u / "hr-backup.service.d" / "pbs.conf").read_text().endswith("new\n")
    assert not (u / "hr-pbs.service").exists() and not (u / "hr-new.timer").exists()
    assert "new unit, not installed: deploy/hr-new.timer" in r.stdout
    assert "hr-pbs.service" not in "".join(line for line in r.stdout.splitlines() if line.startswith("  "))
    assert log[-3:] == ["systemctl daemon-reload", "systemctl try-restart hr-nightly.timer", "systemctl restart practice-hr"]


def test_a_failed_check_stops_before_the_restart_and_a_rerun_finishes(box):
    (box["origin"] / "deploy" / "gunicorn.service").write_text("[Service]\nExecStart=new\n")
    _git(box["origin"], "commit", "-q", "-am", "second")
    (box["tmp"] / "fail-check").touch()
    r, log = box["run"]()
    assert r.returncode != 0 and log[-1] == "manage check --deploy"
    assert not any(line.startswith("systemctl") for line in log)
    assert (box["units"] / "practice-hr.service").read_text().endswith("old\n")
    (box["tmp"] / "fail-check").unlink()
    r, log = box["run"]()                     # nothing new to pull: the unit is still put right
    assert r.returncode == 0, r.stderr
    assert (box["units"] / "practice-hr.service").read_text().endswith("new\n")
    assert log[-2:] == ["systemctl daemon-reload", "systemctl restart practice-hr"]
    assert "nothing new to pull" in r.stdout


def test_a_failed_backup_stops_before_the_database_is_migrated(box):
    (box["tmp"] / "fail-backup").touch()
    r, log = box["run"]()
    assert r.returncode != 0 and log[-1].startswith("systemd-run ")
    assert not any(line.startswith(("manage", "systemctl")) for line in log)


def test_local_edits_stop_the_pull_and_everything_after_it(box):
    (box["origin"] / "requirements.txt").write_text("django\nopenpyxl\n")
    _git(box["origin"], "commit", "-q", "-am", "second")
    (box["box"] / "requirements.txt").write_text("edited on the box\n")
    r, log = box["run"]()
    assert r.returncode != 0 and log == []


def test_update_is_executable_and_runs_as_one_function():
    """sh reads a script as it goes: a pull that rewrites this file mid-run would
    otherwise run the rest of the new file from the old offset."""
    assert os.access(DEPLOY / "update", os.X_OK)
    text = (DEPLOY / "update").read_text()
    assert text.rstrip().endswith('main "$@"; exit')


@pytest.mark.skipif(os.geteuid() == 0, reason="the refusal is for non-root callers")
def test_update_refuses_to_run_without_root():
    r = subprocess.run(["sh", str(DEPLOY / "update")], capture_output=True, text=True)
    assert r.returncode == 1 and "run as root" in r.stderr


def test_an_edit_the_pull_does_not_touch_stops_the_update_too(box):
    """git pull refuses only when the pull changes the edited file. An edit to
    any other tracked file, or with nothing to pull, would otherwise be restarted
    into service: code running on the box that is in no commit."""
    (box["origin"] / "requirements.txt").write_text("django\nopenpyxl\n")
    _git(box["origin"], "commit", "-q", "-am", "second")
    (box["box"] / "deploy" / "gunicorn.service").write_text("[Service]\nExecStart=edited on the box\n")
    r, log = box["run"]()
    assert r.returncode != 0 and log == []
    assert "deploy/gunicorn.service" in r.stderr and "edited on this box" in r.stderr
    assert (box["box"] / "requirements.txt").read_text() == "django\n"            # not even pulled
    _git(box["box"], "checkout", "--", "deploy/gunicorn.service")
    r, log = box["run"]()
    assert r.returncode == 0 and log[-1] == "systemctl restart practice-hr"


def test_untracked_files_on_the_box_do_not_stop_the_update(box):
    (box["box"] / "notes.txt").write_text("the database and the media are untracked too\n")
    r, log = box["run"]()
    assert r.returncode == 0, r.stderr


# --- the copy deploy/update takes ---------------------------------------------

def test_a_named_copy_sits_beside_the_nightly_one_and_leaves_the_uploads(tmp_path):
    """deploy/update's copy: its own name and time, so neither replaces the other."""
    import shutil
    import sqlite3
    if not shutil.which("sqlite3"):
        pytest.skip("sqlite3 CLI not installed")
    with sqlite3.connect(tmp_path / "db.sqlite3") as conn:
        conn.execute("create table t (x)")
    (tmp_path / "media").mkdir()
    env = {**os.environ, "STATE_DIRECTORY": str(tmp_path)}
    subprocess.run(["sh", str(DEPLOY / "backup.sh")], env=env, check=True, capture_output=True)
    r = subprocess.run(["sh", str(DEPLOY / "backup.sh"), "before-update"], env=env, check=True, capture_output=True, text=True)
    names = sorted(p.name for p in (tmp_path / "backups").glob("db-*.sqlite3"))
    assert len(names) == 2 and re.fullmatch(r"db-before-update-\d{4}-\d\d-\d\d-\d{6}\.sqlite3", names[1]), names
    assert names[1] in r.stdout
    copy = tmp_path / "backups" / names[1]
    assert copy.stat().st_mode & 0o077 == 0
    with sqlite3.connect(copy) as conn:
        assert conn.execute("select name from sqlite_master").fetchall() == [("t",)]
    assert len(list((tmp_path / "backups").glob("media-*"))) == 1            # the nightly run's only


def test_a_named_copy_of_no_database_makes_none(tmp_path):
    r = subprocess.run(["sh", str(DEPLOY / "backup.sh"), "before-update"], env={**os.environ, "STATE_DIRECTORY": str(tmp_path)},
                       capture_output=True, text=True)
    assert r.returncode == 0 and "nothing to copy" in r.stdout
    assert not (tmp_path / "db.sqlite3").exists() and not list((tmp_path / "backups").iterdir())
