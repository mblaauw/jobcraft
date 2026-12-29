"""Central settings for the Jobcraft."""

from __future__ import annotations

import os
from pathlib import Path

from . import tenancy

BASE_DIR = Path(__file__).resolve().parent.parent


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value).expanduser().resolve() if value else default.resolve()


DATA_DIR = _env_path("APP_DATA_DIR", BASE_DIR / "data")
RUNTIME_DIR = _env_path("APP_RUNTIME_DIR", BASE_DIR / ".runtime")
SEED_DIR = Path(os.environ.get("APP_SEED_DIR") or BASE_DIR / "seed").expanduser().absolute()

PROFILE_DIR = DATA_DIR / "profile"
JOBS_DIR = DATA_DIR / "jobs"
DB_PATH = DATA_DIR / "app.db"

PROMPTS_DIR = BASE_DIR / "prompts"
TEMPLATES_DIR = BASE_DIR / "app" / "templates"
STATIC_DIR = BASE_DIR / "app" / "static"

LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
LLM_MODEL = os.environ.get("LLM_MODEL", "deepseek-v4.1-flash")
LLM_TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "120"))
LLM_MAX_RETRIES = int(os.environ.get("LLM_MAX_RETRIES", "2"))
LLM_STRUCTURED = os.environ.get("LLM_STRUCTURED", "json_schema")

APP_USER = os.environ.get("APP_USER", "owner")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
APP_SKIP_LLM = os.environ.get("APP_SKIP_LLM", "0") == "1"

AGENT_INTERVIEWER = "interviewer"
AGENT_WRITER = "writer"

KICKOFF_TEXT = "Start het gesprek met één concrete vraag."

SEED_FILES = {
    "dossier": "dossier.md",
    "profile_sketch": "profile-sketch.md",
    "strategy": "strategy.md",
    "cv": "cv.docx",
    "photo": "photo.jpg",
}

MODEL_LABEL = LLM_MODEL


def role_model(role: str) -> str:
    return os.environ.get(f"LLM_MODEL_{role.upper()}", LLM_MODEL)


def role_reasoning(role: str) -> str:
    """How hard this task's model may think: low, medium, high or off; empty is the model's own default."""
    return os.environ.get(f"LLM_REASONING_{role.upper()}", "").strip().lower()


def workspace_dir() -> Path:
    owner = tenancy.user_id()
    return DATA_DIR if owner == tenancy.LEGACY_ID else DATA_DIR / "users" / owner


def profile_dir() -> Path:
    return PROFILE_DIR if tenancy.user_id() == tenancy.LEGACY_ID else workspace_dir() / "profile"


def jobs_dir() -> Path:
    return JOBS_DIR if tenancy.user_id() == tenancy.LEGACY_ID else workspace_dir() / "jobs"


def seed_dir() -> Path:
    return SEED_DIR if tenancy.user_id() == tenancy.LEGACY_ID else workspace_dir() / "seed"


def seed_files() -> dict:
    return SEED_FILES if tenancy.user_id() == tenancy.LEGACY_ID else {"cv": "cv.docx"}


def seed_file(name: str) -> Path:
    from .workspace_paths import regular

    path = seed_dir() / name
    root = SEED_DIR if tenancy.user_id() == tenancy.LEGACY_ID else DATA_DIR
    if name not in seed_files().values() or not regular(path, missing_ok=True, root=root):
        raise ValueError("Invalid seed file")
    return path


def user_path(legacy_path: Path, section: str = "profile") -> Path:
    """Keep legacy artifacts in place; resolve new-user artifacts per operation."""
    from .workspace_paths import regular

    path = (legacy_path if tenancy.user_id() == tenancy.LEGACY_ID else workspace_dir() / section / legacy_path.name)
    # The named files here are profile, interview, and template inputs. Directory
    # callers perform their own checks before creating children or walking history.
    if path.suffix and not regular(path, missing_ok=True):
        raise ValueError("Invalid workspace file")
    return path
