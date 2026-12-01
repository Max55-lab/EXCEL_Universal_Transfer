"""Clean-room adapteri za vanjske GitHub workflow formate."""
from __future__ import annotations

import io
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as backend  # noqa: E402
from services import workflow_adapters as wa  # noqa: E402

client = backend.app.test_client()


def test_catalog_lists_supported_sources():
    names = {x["source"] for x in wa.catalog()}
    assert names == set(wa.SUPPORTED)


def test_n8n_maps_set_and_http_nodes():
    draft = wa.normalize("n8n", {
        "name": "Test flow",
        "nodes": [
            {"type": "n8n-nodes-base.set", "parameters": {
                "assignments": {"values": [
                    {"name": "email", "value": "={{ $json.mail }}"},
                    {"name": "status", "value": "aktivan"},
                ]}
            }},
            {"type": "n8n-nodes-base.httpRequest", "parameters": {
                "url": "https://api.example.test/records", "method": "PATCH"
            }},
        ],
    })
    assert draft["source"] == "n8n"
    assert "email ←" in draft["rules_text"]
    assert draft["target_config"]["imported_target_url"] == "https://api.example.test/records"
    assert draft["target_config"]["imported_method"] == "PATCH"


def test_automa_maps_http_block_url():
    draft = wa.normalize("automa", {
        "workflow": {"name": "Automa test", "blocks": [
            {"type": "http-request", "data": {"url": "https://api.example.test/x", "method": "PUT"}},
            {"type": "text", "data": {"content": "status ← aktivan"}},
        ]}
    })
    assert draft["target_config"]["imported_method"] == "PUT"
    assert "status ← aktivan" in draft["rules_text"]


def test_airbyte_never_returns_token():
    draft = wa.normalize("airbyte", {
        "name": "sync",
        "source": {"configuration": {"url": "https://api.example.test/source", "streams": [
            {"name": "email"}, {"name": "qty"},
        ]}},
        "destination": {"configuration": {"url": "https://api.example.test/dest", "token": "super-tajna"}},
    })
    assert draft["target_config"]["_token_redacted"] is True
    assert "super-tajna" not in repr(draft)
    assert draft["dedupe_key"] == ["email", "qty"]


def test_tagui_flow_conversion():
    draft = wa.normalize("tagui", "# comment\ntype email_field a@b.test\nclick submit\n")
    assert draft["rules_text"] == "email_field ← a@b.test"
    assert any("runtime nije uključen" in w for w in draft["warnings"])


def test_robot_suite_conversion():
    draft = wa.normalize("robotframework", "*** Test Cases ***\nTest\n  Should Be Equal  ${a}  1\n")
    assert "Should Be Equal" in draft["rules_text"]


def test_unknown_source_returns_400():
    r = client.post("/api/adapters/import", json={"source": "unknown", "payload": {}})
    assert r.status_code == 400
    assert "Nepodržan izvor" in r.json["error"]


def test_import_endpoint_returns_contract():
    r = client.post("/api/adapters/import", json={
        "source": "tagui", "payload": "type naziv Test\n"
    })
    assert r.status_code == 200, r.json
    assert r.json["source"] == "tagui"
    assert r.json["rules_text"] == "naziv ← Test"
    assert any("Clean-room" in w for w in r.json["warnings"])
