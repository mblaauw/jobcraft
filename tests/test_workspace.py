from app import config, tenancy


def test_workspace_keeps_legacy_paths_and_scopes_new_accounts():
    for owner in [tenancy.LEGACY_ID, "member-id"]:
        with tenancy.scope({"id": owner}):
            root = config.DATA_DIR if owner == tenancy.LEGACY_ID else config.DATA_DIR / "users" / owner
            assert config.workspace_dir() == root
            assert config.profile_dir() == root / "profile"
            assert config.jobs_dir() == root / "jobs"
            assert config.user_path(config.DATA_DIR / "templates" / "cv.docx", "templates") == root / "templates" / "cv.docx"
