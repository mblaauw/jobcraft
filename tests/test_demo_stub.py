"""Exercise the local demo with the application's actual prompts, schemas and renderer."""

import ast
import io
import re
from pathlib import Path
from types import SimpleNamespace

import httpx
from bs4 import BeautifulSoup
from docx import Document

from app import (
    docs,
    document_pipeline,
    employer_research,
    insights,
    llm,
    matching,
    profile,
    runtime,
    store,
)
from app.llm_client import OpenAICompatClient
from scripts import dev_ai_stub


def test_local_demo_renders_cv_letter_and_preparation(client, monkeypatch):
    def respond(request):
        result = []
        handler = SimpleNamespace(
            path=request.url.path, headers=request.headers, rfile=io.BytesIO(request.content),
            _send=lambda status, data: result.append(httpx.Response(status, json=data)),
        )
        dev_ai_stub.Handler.do_POST(handler)
        return result[0]

    monkeypatch.setattr(dev_ai_stub, "control", lambda: {"delay": 0, "mode": "ok"})
    monkeypatch.setattr(employer_research, "gather", lambda job: [])
    monkeypatch.setattr(docs, "convert_pdf", lambda path: None)
    monkeypatch.setenv("LLM_MAX_CALL_TOKENS", "32768")
    monkeypatch.setenv("LLM_MAX_CALL_USD", "0")
    manager = llm.ServerManager()
    manager.client = OpenAICompatClient(base_url="https://stub.test/v1", api_key="stub", model="demo")
    manager.client.close()
    monkeypatch.setattr(runtime, "manager", manager)
    profile.write_profile("## Over mij\nIk maak een planning voor het team.", "demo")
    job_id, _ = store.upsert_job({"url": "https://example.test/plan", "title": "Planner", "company": "Atlas",
                                  "description": "Maak een planning.", "source_id": "demo", "content_hash": "sample"})
    job = dict(store.get_job(job_id))
    with httpx.Client(base_url="https://stub.test/v1", transport=httpx.MockTransport(respond)) as stub:
        manager.client._client = stub
        document_pipeline.create_all(manager, job, ("resume", "motivatie"))
        for kind in ("prep", "gap"):
            assert insights.generate(kind, job)
        # The deeper assessment has no answer shape in the request: the stand-in must still answer it.
        assert matching._parse_verdict(manager.generate(matching.verdict_prompt(job, {"tracks": []}, "profiel"), agent="matcher")[0])["score"] == 70
    for tab, expected in (("cv", "2021 – heden"), ("brief", "Beste sollicitatiecommissie,")):
        page = BeautifulSoup(client.get(f"/jobs/{job_id}/sollicitatie?tab={tab}").text, "html.parser")
        link = page.select_one("#studio-docx")
        assert link and expected in str(page)
        preview = BeautifulSoup(client.get(link["href"]).text, "html.parser")
        confirm = preview.select_one('a[href^="?checked="]')
        document = Document(io.BytesIO(client.get(link["href"] + confirm["href"]).content))
        assert expected in document.element.xml
    detail = client.get(f"/jobs/{job_id}").text
    assert "Hoe maak je een planning?" in detail and "Hoe groot is het team?" in detail
    assert "Een team begeleiden" in detail
    assert {row["kind"]: row["version"] for row in store.list_documents(job_id)} == {"resume": 1, "motivatie": 1}


def test_examples_cover_application_environment_reads():
    root = Path(__file__).resolve().parents[1]
    example = (root / ".env.example").read_text()
    examples = set(re.findall(r"^(?:# )?([A-Z_<>0-9]+)=", example, re.M))
    required = {"LLM_MODEL_<TASK>", "LLM_REASONING_<TASK>"}
    required.update(f"MATCH_WEIGHT_{key}" for key in ("RULE", "FIT", "LLM", "TASTE"))
    for source in (root / "app").rglob("*.py"):
        for node in ast.walk(ast.parse(source.read_text())):
            if isinstance(node, ast.Call) and node.args and ast.unparse(node.func) in {
                "os.environ.get", "os.getenv", "env", "_env_path", "_path", "_minimum", "number",
            }:
                key = node.args[0]
            elif isinstance(node, ast.Subscript) and ast.unparse(node.value) == "os.environ":
                key = node.slice
            else:
                continue
            for value in ast.walk(key):
                if (isinstance(value, ast.Constant) and isinstance(value.value, str)
                        and value.value.isupper() and not value.value.endswith("_")):
                    required.add(value.value)
    assert not required - examples
