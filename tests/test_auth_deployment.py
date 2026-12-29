"""Deployment defaults and process isolation, on disposable paths without live services."""

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from app import auth, config, document_conversion
from app.auth import invites
from app.auth.constants import DEFAULT_PASSWORD

ROOT = Path(__file__).resolve().parents[1]


def test_vps_overlay_fails_closed_and_nginx_does_not_log_account_links():
    overlay = yaml.safe_load((ROOT / "deploy/compose.vps.yml").read_text())
    for name in ("app", "worker"):
        assert overlay["services"][name]["environment"]["APP_COOKIE_SECURE"] == "1"
        proxy = overlay["services"][name]["environment"]["FORWARDED_ALLOW_IPS"]
        assert proxy.startswith("${JOBCRAFT_PROXY_IP:?") and "*" not in proxy
    assert overlay["networks"]["proxy"]["name"].startswith("${PROXY_NETWORK:?")
    example = (ROOT / "deploy/nginx.conf.example").read_text()
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in example
    assert "$proxy_add_x_forwarded_for" not in example
    assert "access_log off;" in example.split("location /jobcraft/ {", 1)[1]
    assert "--no-access-log" in (ROOT / "Dockerfile").read_text()


@pytest.mark.parametrize("proxy", ["*", "0.0.0.0", "10.0.0.0/8", "192.0.2.3,192.0.2.4", "proxy"])
def test_secure_deployment_requires_specific_proxy_when_forwarding_is_enabled(env, monkeypatch, proxy):
    monkeypatch.setenv("APP_COOKIE_SECURE", "1")
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", proxy)
    with pytest.raises(RuntimeError, match="FORWARDED_ALLOW_IPS"):
        auth.init_auth()
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "192.0.2.1")
    auth.init_auth()


def test_local_fallback_warns_and_cannot_be_carried_into_a_hosted_install(make_env, monkeypatch, caplog):
    make_env(app_password="")
    assert "loopback" in caplog.text and DEFAULT_PASSWORD not in caplog.text
    monkeypatch.setenv("APP_COOKIE_SECURE", "1")
    monkeypatch.setattr(config, "APP_PASSWORD", DEFAULT_PASSWORD)
    with pytest.raises(RuntimeError, match="APP_PASSWORD"):
        auth.init_auth()
    # Changing the variable alone does not replace an existing password.
    monkeypatch.setattr(config, "APP_PASSWORD", "replace-me")
    with pytest.raises(RuntimeError, match="APP_PASSWORD"):
        auth.init_auth()
    monkeypatch.setattr(config, "APP_PASSWORD", "changed-for-new-installations")
    with pytest.raises(RuntimeError, match="existing owner"):
        auth.init_auth()


def test_local_uvicorn_access_log_omits_request_targets(env):
    logger = logging.getLogger("uvicorn.access")
    for path in ("/uitnodiging/secret", "/wachtwoord-herstellen/secret", "/login?username=secret"):
        record = logger.makeRecord(
            logger.name, logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1", "GET", path, "1.1", 200), None,
        )
        assert logger.filter(record)
        assert "secret" not in record.getMessage() and "200" in record.getMessage()


def test_hosted_links_stay_on_https_even_if_the_internal_connection_uses_http(monkeypatch):
    monkeypatch.setenv("APP_COOKIE_SECURE", "1")
    request = SimpleNamespace(
        headers={"x-forwarded-prefix": "/jobcraft"}, url=SimpleNamespace(scheme="http", netloc="example.test")
    )
    assert invites._public_base(request) == "https://example.test/jobcraft"


def test_office_conversion_gets_a_private_profile_and_minimal_environment(tmp_path, monkeypatch):
    docx = tmp_path / "example.docx"
    docx.write_bytes(b"fixture")
    monkeypatch.setattr(document_conversion, "_soffice", lambda: "/usr/bin/soffice")
    monkeypatch.setenv("LLM_API_KEY", "synthetic")
    monkeypatch.setenv("APP_PASSWORD", "synthetic")
    profiles = []

    def convert(command, *, env, **options):
        assert set(env) == {"PATH", "HOME", "TMPDIR", "LANG"}
        assert "synthetic" not in str(env)
        profile = Path(env["HOME"])
        assert profile.is_dir() and str(profile) == env["TMPDIR"]
        assert f"-env:UserInstallation=file://{profile}" in command
        profiles.append(profile)
        docx.with_suffix(".pdf").touch()

    monkeypatch.setattr(document_conversion.subprocess, "run", convert)
    assert document_conversion.convert_pdf(docx) == docx.with_suffix(".pdf")
    assert len(profiles) == 1 and not profiles[0].exists()
