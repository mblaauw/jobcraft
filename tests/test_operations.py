"""Exercise the documented first run and cleanup in disposable directories."""

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_documented_start_preserves_existing_settings(tmp_path):
    readme = (ROOT / "README.md").read_text()
    for section in ("Quick start", "Docker"):
        commands = readme.split(f"## {section}\n")[1].split("```sh\n")[1].split("```")[0]
        setup = next(line for line in commands.splitlines() if "cp -n .env.example" in line)
        (tmp_path / ".env.example").write_text("APP_USER=example")
        settings = tmp_path / ".env.local"
        settings.write_text("APP_USER=existing")
        subprocess.run(["bash", "-ec", setup], cwd=tmp_path, check=True)
        assert settings.read_text() == "APP_USER=existing"
        if section == "Quick start":
            assert "source .env.local" not in commands and "--env-file .env.local" in commands
    assert "MATCH_SAMPLE" in readme


@pytest.mark.parametrize("failure", ["build", "up"])
def test_failed_smoke_only_cleans_its_own_project(tmp_path, failure):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy/nginx.conf.example").touch()
    (tmp_path / "compose.yaml").write_text((ROOT / "compose.yaml").read_text())
    script = scripts / "container_smoke.sh"
    script.write_text((ROOT / "scripts/container_smoke.sh").read_text())
    docker = tmp_path / "docker"
    docker.write_text("""#!/bin/bash
echo "$*" >>"$TRACE"
if [[ $1 == compose && " $* " == *" build "* ]]; then
    cp "$TMPDIR"/jobcraft-smoke-*/smoke.yaml "$TRACE.yaml" || exit 2
fi
if [[ " $* " == *" $FAIL_STEP "* ]]; then exit 23; fi
""")
    docker.chmod(0o700)
    trace = tmp_path / "trace"
    env = dict(
        os.environ,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        TMPDIR=str(tmp_path),
        TRACE=str(trace),
        FAIL_STEP=failure,
        COMPOSE_PROJECT_NAME="shared",
        COMPOSE_FILE="unrelated.yml",
    )
    run = subprocess.run(["bash", script], env=env, capture_output=True, text=True, timeout=15)
    assert run.returncode == 23
    calls = trace.read_text().splitlines()
    build = next(line for line in calls if line.endswith(" build"))
    project = build.split(" -p ")[1].split()[0]
    assert project.startswith("jobcraft-smoke-")
    assert all(f" -p {project} " in call for call in calls if call.startswith("compose "))
    assert not any("jobcraft:local" in call or "jobcraft-smoke-proxy" in call for call in calls)
    config = (tmp_path / "trace.yaml").read_text()
    assert "127.0.0.1:0:80" in config
    assert config.count("image: ${SMOKE_IMAGE}") == 2
    assert (f"image rm {project}:local" in calls) == (failure == "up")
    assert any(" down " in line for line in calls) == (failure == "up")
    assert not list(tmp_path.glob("jobcraft-smoke-*"))
    assert not any((tmp_path / name).exists() for name in (".env.local", "data", "seed"))


def test_documented_restore_checks_for_idle_writers_and_failed_stops(tmp_path):
    from test_backup import _data

    guide = (ROOT / "docs/backup-restore.md").read_text()
    restore = guide.split("## Restore\n")[1].split("```sh\n")[1].split("```")[0]
    app = tmp_path / "apps/jobcraft"
    app.mkdir(parents=True)
    (app / "deploy").symlink_to(ROOT / "deploy", target_is_directory=True)
    data, db = _data(app)
    db.execute("CREATE TABLE tasks (status TEXT, finished_at TEXT, error TEXT)")
    db.commit()
    db.close()
    env = dict(
        os.environ,
        HOME=str(tmp_path),
        PATH=f"{tmp_path}:{Path(sys.executable).parent}:{os.environ['PATH']}",
    )
    docker = tmp_path / "docker"
    docker.write_text("""#!/bin/sh
case "$*" in
  *" stop "*) [ "$FAIL" != stop ] ;;
  *" ps "*) if [ "$FAIL" = busy ]; then echo fixture; fi ;;
  *" up "*) touch started ;;
  *) exit 99 ;;
esac
""")
    docker.chmod(0o700)
    # The first backup itself creates the directory cron will use for its log.
    first = guide.split("## Daily schedule\n")[1].split("```sh\n")[1].split("```")[0]
    subprocess.run(
        ["bash", "-ec", first.replace("/usr/bin/python3", "python3")], env=env, check=True
    )
    folder = tmp_path / "apps/jobcraft-backups"
    env["ARCHIVE"] = str(next(folder.glob("jobcraft-daily-*.tgz")))
    marker = data / "retained"
    marker.touch()
    for failure in ("stop", "busy", "tasks", "none"):
        with closing(sqlite3.connect(data / "app.db")) as db, db:
            if failure == "tasks":
                db.execute("INSERT INTO tasks(status) VALUES ('running')")
            if failure == "none":
                db.execute("DELETE FROM tasks")
        result = subprocess.run(["bash", "-c", restore], env={**env, "FAIL": failure})
        assert (result.returncode == 0) == (failure == "none")
        assert (app / "started").exists() == (failure == "none")
        assert marker.exists() == (failure != "none")
    assert len(list(folder.glob("restore.*/previous/retained"))) == 1
