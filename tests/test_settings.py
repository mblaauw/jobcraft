from app import config


def test_settings_expose_application_paths():
    assert config.DB_PATH == config.DATA_DIR / "app.db"
    assert config.PROMPTS_DIR.name == "prompts"
    assert config.TEMPLATES_DIR.name == "templates"
    assert config.STATIC_DIR.name == "static"
