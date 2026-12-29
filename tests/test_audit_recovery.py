"""Restoration must recover actual document bytes for both account layouts."""

import io
import json
import sqlite3
import tarfile
import zipfile
from contextlib import closing

import pytest
from docx import Document
from pypdf import PdfReader, PdfWriter

from app import account_data, auth, config, store, tenancy
from deploy import backup


@pytest.fixture()
def two_accounts():
    auth.init_auth()
    auth._insert_user("member", "member", "Lid", "user", "member-password-1")
    job_id, _ = store.upsert_job({
        "source_id": "test", "url": "https://example.test/1", "title": "Adviseur",
        "description": "Maak een advies.", "content_hash": "job",
    })
    for owner in ("legacy", "member"):
        with tenancy.scope({"id": owner}):
            folder = config.jobs_dir() / "application"
            folder.mkdir(parents=True)
            docx = folder / "resume-v1.docx"
            pdf = folder / "resume-v1.pdf"
            doc = Document()
            doc.add_paragraph(owner)
            doc.save(docx)
            with PdfWriter() as writer:
                writer.add_blank_page(width=200, height=300)
                writer.add_metadata({"/Title": owner})
                writer.write(pdf)
            store.add_document(
                job_id, "resume", 1, str(docx.relative_to(config.DATA_DIR)),
                str(pdf.relative_to(config.DATA_DIR)), "{}",
            )
            root = config.workspace_dir()
            (root / "templates" / ".cv-previews").mkdir(parents=True)
            (root / "templates" / ".cv-previews" / "pending.json").write_text("pending")
            (root / "templates" / "identity.json").write_text(owner)
    return config.DATA_DIR


def test_restore_opens_every_file_from_the_restored_database(two_accounts, tmp_path):
    made = backup.backup(two_accounts, tmp_path / "out", "daily", 2)
    assert backup.verify(made)["documents"] == 2
    restored = tmp_path / "restored"
    with tarfile.open(made) as archive:
        assert not any(".cv-previews" in name for name in archive.getnames())
        archive.extractall(restored, filter="data")
    with closing(sqlite3.connect(restored / "app.db")) as con:
        for owner, docx, pdf in con.execute("SELECT owner, docx_path, pdf_path FROM documents"):
            assert Document(restored / docx).paragraphs[0].text == owner
            assert PdfReader(restored / pdf).metadata.title == owner
            for name in (docx, pdf):
                assert (restored / name).read_bytes() == (two_accounts / name).read_bytes()
    assert (restored / "templates" / "identity.json").read_text() == "legacy"


def test_optional_pdf_and_staging_do_not_prevent_backups(two_accounts, tmp_path):
    with store.connect() as con:
        con.execute("UPDATE documents SET pdf_path=NULL WHERE owner='legacy'")
    (two_accounts / "jobs/application/resume-v1.pdf").unlink()
    staging = two_accounts / "jobs/application/.pending-document"
    staging.mkdir()
    (staging / "draft.docx").write_bytes(b"unfinished")
    made = backup.backup(two_accounts, tmp_path / "out", "daily", 2)
    with tarfile.open(made) as archive:
        assert not any(".pending-" in name for name in archive.getnames())
    assert backup.main(["--verify", str(made)]) == 0


@pytest.mark.parametrize("owner", ["legacy", "member"])
def test_exports_include_only_the_owners_published_files(two_accounts, owner):
    (two_accounts / "profile").mkdir(exist_ok=True)
    (two_accounts / "profile" / "notes.md").write_text("legacy")
    (two_accounts / "profile" / "alias").symlink_to(two_accounts / "users")
    (two_accounts / "jobs" / "alias").symlink_to(two_accounts / "app.db")
    (two_accounts / "activity").symlink_to(two_accounts / "users" / "member")
    with tenancy.scope({"id": owner}):
        raw = account_data.export_zip()
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        names = {name for name in archive.namelist() if name.startswith("bestanden/")}
        expected = {
            "bestanden/jobs/application/resume-v1.docx",
            "bestanden/jobs/application/resume-v1.pdf",
            "bestanden/templates/identity.json",
        }
        if owner == "legacy":
            expected.add("bestanden/profile/notes.md")
        assert names == expected
        assert archive.read("bestanden/templates/identity.json").decode() == owner
        assert Document(io.BytesIO(archive.read("bestanden/jobs/application/resume-v1.docx"))).paragraphs[0].text == owner
        assert [row["owner"] for row in json.loads(archive.read("gegevens/documents.json"))] == [owner]


def test_member_root_link_cannot_export_or_delete_another_workspace(two_accounts):
    other = two_accounts / "users" / "member"
    (two_accounts / "users" / "alias").symlink_to(other)
    with tenancy.scope({"id": "alias"}):
        with pytest.raises(ValueError):
            account_data.export_zip()
        with pytest.raises(ValueError):
            account_data.delete_account()
    assert other.is_dir()


@pytest.mark.parametrize("change", ["missing", "foreign", "traversal", "symlink", "empty"])
def test_bad_reference_cannot_publish_or_prune_an_archive(two_accounts, tmp_path, change):
    dest = tmp_path / "backups"
    dest.mkdir()
    prior = dest / "jobcraft-daily-0000.tgz"
    prior.write_bytes(b"earlier backup")
    path = two_accounts / "jobs/application/resume-v1.pdf"
    if change == "missing":
        path.unlink()
    elif change == "empty":
        path.write_bytes(b"")
    elif change == "symlink":
        path.unlink()
        path.symlink_to(two_accounts / "app.db")
    else:
        prefix = "jobs/../" if change == "traversal" else ""
        with store.connect() as con:
            con.execute(
                "UPDATE documents SET pdf_path=? WHERE owner='legacy'",
                (prefix + "users/member/jobs/application/resume-v1.pdf",),
            )
    with pytest.raises(ValueError):
        backup.backup(two_accounts, dest, "daily", 1)
    assert list(dest.iterdir()) == [prior]


@pytest.mark.parametrize("change", ["missing", "changed", "manifest", "extra_link", "duplicate", "unexpected"])
def test_archive_corruption_fails_verification_even_with_intact_db(two_accounts, tmp_path, change):
    made = backup.backup(two_accounts, tmp_path / "backups", "daily", 2)
    broken = tmp_path / "broken.tgz"
    with tarfile.open(made) as source, tarfile.open(broken, "w:gz") as target:
        for entry in source:
            if change == "manifest" and entry.name == backup.MANIFEST:
                continue
            if entry.name == "jobs/application/resume-v1.docx":
                if change == "missing":
                    continue
                if change == "changed":
                    target.addfile(entry, io.BytesIO(b"x" * entry.size))
                    continue
                if change == "duplicate":
                    target.addfile(entry, source.extractfile(entry))
            target.addfile(entry, source.extractfile(entry) if entry.isfile() else None)
        if change == "extra_link":
            link = tarfile.TarInfo("jobs/alias")
            link.type = tarfile.SYMTYPE
            link.linkname = "app.db"
            target.addfile(link)
        if change == "unexpected":
            target.addfile(tarfile.TarInfo("runtime/temporary"))
    with pytest.raises(ValueError):
        backup.verify(broken)
    assert backup.main(["--verify", str(broken)]) == 1
