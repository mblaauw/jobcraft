"""Contain historical log and reading caches and keep recovery files out of deployments."""

import io
import json
import os
import subprocess
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app import account_data, ai_log, config, store, tenancy, vacancy_reader

SENSITIVE = "sensitive-private-history"
ROOT = Path(__file__).resolve().parents[1]


def test_admin_diagnostics_can_be_disabled_after_recording(client, monkeypatch):
    from test_auth_events import _bootstrap_password, _full_app_client

    admin = _full_app_client("admin", _bootstrap_password("admin"))
    with store.connect() as con:
        owner = con.execute("SELECT id FROM users WHERE username='admin'").fetchone()[0]
    with tenancy.scope({"id": owner}):
        monkeypatch.setenv("AI_LOG_CONTENT", "1")
        ai_log.record("writer", "model", [{"content": SENSITIVE}], SENSITIVE, ref=SENSITIVE, error=SENSITIVE)
        row = ai_log.recent(1)[0]
        address = f"/admin/ai/log/{owner}/{row['day']}/{row['offset']}"
        assert SENSITIVE in admin.get(address).text
    assert SENSITIVE not in json.dumps(ai_log.recent(1))
    assert SENSITIVE not in json.dumps(ai_log.read(owner, row["day"], row["offset"]))
    monkeypatch.delenv("AI_LOG_CONTENT")
    body = admin.get(address).text
    assert "logbestand bevat privétekst" in body and SENSITIVE not in body
    assert "alleen gebruiksgegevens bewaard" not in body


@pytest.mark.parametrize("kind", ["parent", "file", "hard"])
def test_diagnostics_and_readings_never_follow_links(kind, tmp_path):
    root = config.DATA_DIR
    day = datetime.now(UTC).strftime("%Y-%m-%d")
    job = {"source_id": "import:legacy", "company": "", "title": "", "content_hash": "job"}
    reading = vacancy_reader._cache(job)
    log = root / "ai-log" / f"{day}.jsonl"
    for path in (reading, log):
        external = tmp_path / path.parent.name
        external.mkdir()
        target = external / path.name
        target.write_text(json.dumps({"at": day, "model": SENSITIVE}))
        if kind == "parent":
            path.parent.parent.mkdir(parents=True, exist_ok=True)
            path.parent.symlink_to(external)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            if kind == "file":
                path.symlink_to(target)
            else:
                os.link(target, path)
    assert ai_log.recent() == [] and ai_log.read("legacy", day, 0) is None
    assert vacancy_reader.load(job) is None and not vacancy_reader.worth_reading(job)
    ai_log.record("task", "model", [])
    with pytest.raises(ValueError):
        vacancy_reader._save(job, {"summary": "new"})
    for path in (reading, log):
        assert json.loads((tmp_path / path.parent.name / path.name).read_text())["model"] == SENSITIVE


def test_bad_old_log_or_failed_cache_write_leaves_no_content(tmp_path):
    path = config.DATA_DIR / "ai-log" / "2025-01-01.jsonl"
    path.parent.mkdir()
    path.write_text("null\n42\n{}\n")
    assert len(ai_log.recent()) == 1 and ai_log.read("legacy", "2025-01-01", 0) is None
    assert ai_log.recent()[0]["duration_ms"] == ai_log.read("legacy", "2025-01-01", 8)["cost_usd"] == 0
    job = {"source_id": "import:legacy", "company": "", "title": "", "content_hash": "job"}
    target = vacancy_reader._cache(job)
    with pytest.raises(TypeError):
        vacancy_reader._save(job, {"sensitive": SENSITIVE, "invalid": object()})
    assert not list(target.parent.iterdir())
    target.write_text("[]")
    assert vacancy_reader.load(job) is None
    with pytest.raises(ValueError):
        vacancy_reader._cache({**job, "source_id": "IMPORT:member"})


def test_exports_avoid_derived_foreign_tokens_and_old_invites():
    config.PROFILE_DIR.mkdir()
    (config.PROFILE_DIR / "feedback.json").write_text(SENSITIVE)
    store.set_feedback_profile({"liked_keywords": [SENSITIVE]})
    store.meta_set("invite:old", SENSITIVE)
    with zipfile.ZipFile(io.BytesIO(account_data.export_zip())) as archive:
        assert all(SENSITIVE.encode() not in archive.read(name) for name in archive.namelist())


def test_deploy_sends_only_committed_runtime_files_and_rejects_dirty_sync(tmp_path):
    # All commands run inside an isolated repository. SSH and rsync are inert recorders.
    def run(*cmd, **kwargs):
        return subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True, text=True, **kwargs)

    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "HOME": str(tmp_path)}
    for binary, script in {
        "ssh": 'echo invoked >> calls; exit 0',
        "rsync": 'test -n "$(find "$3" -name places.csv -perm -004)" || exit 20; find "$3" -type f > sent; exit 19',
    }.items():
        target = tmp_path / binary
        target.write_text("#!/bin/sh\n" + script)
        target.chmod(0o700)
    run("git", "init", "-q", check=True)
    for name in (".dockerignore", "Dockerfile", "compose.yaml", "pyproject.toml", "uv.lock", "app/data/places.csv",
                 "docker/run", "deploy/backup.py", "deploy/compose.vps.yml", "deploy/preflight.sh", "prompts/p", "seeds/s", ".opencode/skills/s", "scripts/deploy_vps.sh"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text((ROOT / name).read_text() if name.endswith(".sh") else "source")
        run("git", "add", name, check=True)
    run("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", "source", check=True)
    for name in ("data.before-restore", "docs/private", ".runtime", "seed", "app/data", "data-docker"):
        path = tmp_path / name
        path.mkdir(parents=True, exist_ok=True)
        (path / SENSITIVE).write_text(SENSITIVE)
    assert run("bash", "scripts/deploy_vps.sh", "fixture").returncode == 19
    sent = (tmp_path / "sent").read_text()
    assert SENSITIVE not in sent and "places.csv" in sent
    # A local, untracked replacement must not supply a migration or be invoked.
    (tmp_path / "deploy/privacy.py").write_text("raise SystemExit(0)")
    env["SYNC_DATA"] = "1"
    assert run("bash", "scripts/deploy_vps.sh", "fixture").returncode != 0
    # Owner check, settings check and folder creation; nothing reaches the host in the second run.
    assert (tmp_path / "calls").read_text().splitlines() == ["invoked"] * 3


def test_deploy_checks_host_settings_before_upload_and_never_deletes_beside_data(tmp_path):
    script = (ROOT / "scripts/deploy_vps.sh").read_text()
    assert script.index("deploy/preflight.sh") < script.index("rsync -az")
    deleting = [line for line in script.splitlines() if "--delete" in line]
    assert deleting == ['  rsync -az --delete --itemize-changes "$stage/source/$folder/" "$HOST:$DIR/$folder/" > "$stage/removed"']
    folders = script.split("for folder in ", 1)[1].split(";", 1)[0].split()
    assert folders == ["app", "docker", "deploy", "prompts", "seeds", ".opencode/skills"]

    # The settings check itself, with an inert docker that knows one proxy container.
    app, new = tmp_path / "app", tmp_path / "new"
    app.mkdir()
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\ncase "$1 $2" in "inspect -f") [ "$4" = proxy ] && echo 10.0.0.7 ;; *) echo "$DIAGNOSTIC" >&2; exit "${COMPOSE_EXIT:-0}" ;; esac\n')
    docker.chmod(0o700)

    def check(folder=app, **extra):
        return subprocess.run(["bash", str(ROOT / "deploy/preflight.sh"), str(new), str(folder)], capture_output=True, text=True,
                              env={"PATH": f"{tmp_path}:{os.environ['PATH']}", **extra})

    # Even on the first deploy the destination must have settings before private data is transferred.
    missing = check(tmp_path / "absent")
    assert missing.returncode != 0 and ".env.local" in missing.stderr
    assert check().returncode == 1 and "ontbreekt" in check().stderr  # a folder without settings
    (app / ".env.local").write_text("APP_PASSWORD=" + SENSITIVE + "\nLLM_MAX_CALL_USD=0\nLLM_MAX_CALL_TOKENS=\n")
    (app / ".env").write_text("PROXY_NETWORK=shared\nJOBCRAFT_PROXY_IP=10.0.0.2\nJOBCRAFT_PROXY_CONTAINER=proxy\nJOBCRAFT_PORT=18080\n")
    result = check()
    assert result.returncode == 0 and SENSITIVE not in result.stdout + result.stderr
    # The address Docker gives the proxy today replaces the stored one; other settings stay.
    assert sorted((app / ".env").read_text().splitlines()) == [
        "JOBCRAFT_PORT=18080", "JOBCRAFT_PROXY_CONTAINER=proxy", "JOBCRAFT_PROXY_IP=10.0.0.7", "PROXY_NETWORK=shared"]
    warned = [line.split()[1] for line in result.stdout.splitlines() if line.startswith("!!")]
    assert warned == ["LLM_MAX_CALL_TOKENS", "SYSTEMONE_MAX_CALL_USD"]  # empty counts as missing
    failed = check(COMPOSE_EXIT="15", DIAGNOSTIC=SENSITIVE)
    assert failed.returncode == 1 and SENSITIVE not in failed.stdout + failed.stderr
    (app / ".env").write_text("PROXY_NETWORK=shared\nJOBCRAFT_PROXY_CONTAINER=gone\n")
    assert check().returncode == 1 and "JOBCRAFT_PROXY_IP" not in (app / ".env").read_text()


@pytest.mark.parametrize(("uid", "allowed"), [(0, True), (1000, True), (1001, False)])
def test_host_owner_preflight_and_seed_mount_do_not_require_public_permissions(uid, allowed):
    script = (ROOT / "scripts/deploy_vps.sh").read_text()
    guard = next(line for line in script.splitlines() if "'case " in line).split("'", 2)[1]
    fixture = f"id() {{ echo {uid}; }}\n"
    check = subprocess.run(["bash", "-c", fixture + guard], capture_output=True)
    assert (check.returncode == 0) == allowed
    assert script.index(guard) < script.index("rsync -az")
    assert "chown -R 1000:1000 seed" in script and "chmod 777" not in script


def test_a_failed_or_interrupted_deploy_never_leaves_the_app_stopped(tmp_path):
    # The part of the script that runs on the host, with an inert docker that records its calls.
    remote = (ROOT / "scripts/deploy_vps.sh").read_text().split("<<'REMOTE'\n", 1)[1].split("\nREMOTE\n", 1)[0]
    host, tools, backups = tmp_path / "apps/jobcraft", tmp_path / "bin", tmp_path / "apps/jobcraft-backups"
    (host / "data").mkdir(parents=True)
    (host / "data/app.db").write_text(SENSITIVE)
    (host / ".env.local").write_text("X=1\n")
    tools.mkdir()
    (tools / "sleep").write_text("#!/bin/sh\nexit 0\n")
    (tools / "docker").write_text("""#!/bin/sh
echo "$*" >> "$CALLS"
case "$*" in
  *" ps -aq app") echo container ;;
  "inspect -f"*) echo sha256:running ;;
  "images jobcraft --no-trunc"*) cat "$TAGS" 2>/dev/null || true ;;
  "images jobcraft --format"*) cut -d" " -f1 "$TAGS" 2>/dev/null || true ;;
  "tag "*) { grep -v "^${3#jobcraft:} " "$TAGS" 2>/dev/null; echo "${3#jobcraft:} $2"; } > "$TAGS.new"; mv "$TAGS.new" "$TAGS" ;;
  *" build") exit "${BUILD_EXIT:-0}" ;;
  *" stop") exit "${STOP_EXIT:-0}" ;;
  "rmi "*) sed -i.bak "/^${2#jobcraft:} /d" "$TAGS" ;;
  *" up -d") exit "${UP_EXIT:-0}" ;;
esac
""")
    for tool in tools.iterdir():
        tool.chmod(0o700)
    calls = tmp_path / "calls"

    def deploy(stdout=subprocess.PIPE, **settings):
        calls.write_text("")
        env = {"PATH": f"{tools}:{os.environ['PATH']}", "CALLS": str(calls), "TAGS": str(tmp_path / "tags"),
               "REVISION": "abc123", "FULL_COPY": "1", **settings}
        done = subprocess.run(["bash", "-se"], input=remote.encode(), cwd=host, env=env, stdout=stdout, stderr=subprocess.PIPE)
        deploy.said = done.stderr.decode()
        return done.returncode, [line.split("compose.vps.yml ")[-1] for line in calls.read_text().splitlines() if line.startswith("compose ")]

    code, steps = deploy(UP_EXIT="1")  # the new version does not come up
    assert code != 0 and steps[-3:] == ["build", "up -d", "start"] and "stop" in steps
    assert "deels de nieuwe versie" in deploy.said  # no claim that the old version is back
    code, steps = deploy(UP_EXIT="1", FULL_COPY="0")  # the same without a full copy: `up -d` took the old one down
    assert code != 0 and steps[-2:] == ["up -d", "start"]
    code, steps = deploy(STOP_EXIT="1")  # stopping failed halfway
    assert code != 0 and steps[-2:] == ["stop", "start"] and "vorige versie draait weer" in deploy.said
    assert len(list(backups.glob("jobcraft-full-*.tgz"))) == 1 and not list(backups.glob("*.part"))
    assert not (host / "REVISION").exists()

    closed, writer = os.pipe()
    os.close(closed)
    code, steps = deploy(stdout=writer)  # the connection is gone: the first line the script prints fails
    os.close(writer)
    assert code != 0 and steps[-2:] == ["stop", "start"]
    assert "trap '' HUP PIPE" in remote  # a dropped connection sends these; the handler above must still run

    code, steps = deploy(BUILD_EXIT="1", FULL_COPY="0")
    assert code != 0 and "stop" not in steps and "start" not in steps  # the old version never stopped

    code, steps = deploy()
    assert code == 0 and "start" not in steps and (host / "REVISION").read_text().startswith("abc123 ")
    # One roll-back name for the image that was running, however many attempts it took.
    assert len((tmp_path / "tags").read_text().splitlines()) == 1
    # Other images keep their names up to three in all, and the running one is never the one to go.
    (tmp_path / "tags").write_text("".join(f"rollback-2026010{n}T000000Z sha256:old{n}\n" for n in range(1, 5))
                                   + "rollback-20250101T000000Z sha256:running\n")
    assert deploy(FULL_COPY="0")[0] == 0
    kept = sorted(line.split()[1] for line in (tmp_path / "tags").read_text().splitlines())
    assert kept == ["sha256:old3", "sha256:old4", "sha256:running"]

