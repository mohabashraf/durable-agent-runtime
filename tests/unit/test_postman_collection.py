"""The Postman collection is a faithful, self-checking demo (FR11, D26)."""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

POSTMAN = Path(__file__).resolve().parents[2] / "postman"
COLLECTION = POSTMAN / "agent-runtime.postman_collection.json"
ENVIRONMENTS = ["localhost", "docker"]
CASE = re.compile(r"\b(FR\d+|T\d{2}|A\d+|D\d+)\b")


def collection() -> dict:
    return json.loads(COLLECTION.read_text())


def folders() -> list[dict]:
    return collection()["item"]


def requests() -> list[dict]:
    return [r for f in folders() for r in f["item"]]


def test_the_committed_json_is_what_the_builder_produces(tmp_path):
    subprocess.run(
        [sys.executable, str(POSTMAN / "build.py"), str(tmp_path)], check=True
    )
    for name in [COLLECTION.name] + [
        f"{e}.postman_environment.json" for e in ENVIRONMENTS
    ]:
        assert (tmp_path / name).read_text() == (POSTMAN / name).read_text()


def test_it_is_a_postman_v2_1_collection_with_a_guide():
    info = collection()["info"]
    assert info["schema"].endswith("/v2.1.0/collection.json")
    assert "Grafana" in info["description"]


def test_every_folder_explains_what_it_demonstrates():
    for folder in folders():
        assert CASE.search(folder["description"]), folder["name"]
        assert (
            "Grafana" in folder["description"] or "Postman" in folder["name"]
        )


def test_every_request_names_its_case_and_asserts_the_outcome():
    for request in requests():
        description = request["request"]["description"]
        assert CASE.search(description), request["name"]
        tests = [e for e in request.get("event", []) if e["listen"] == "test"]
        assert tests, f"{request['name']}: no tests"
        assert "pm.test(" in "\n".join(tests[0]["script"]["exec"])


def test_request_names_are_unique_for_polling():
    names = [r["name"] for r in requests()]
    assert len(names) == len(set(names))


def test_no_hard_coded_hosts_and_every_variable_is_defined():
    # Prose may tell people to open http://localhost:3000; what is
    # *sent* (URLs, headers, bodies, scripts) must use variables.
    for item in requests():
        sent = json.dumps(
            {k: v for k, v in item["request"].items() if k != "description"}
        ) + json.dumps(item.get("event", []))
        assert "localhost" not in sent, item["name"]
    text = COLLECTION.read_text()
    used = set(re.findall(r"\{\{(\w+)\}\}", text))
    defined_in_collection = {v["key"] for v in collection()["variable"]}
    for env_name in ENVIRONMENTS:
        env = json.loads(
            (POSTMAN / f"{env_name}.postman_environment.json").read_text()
        )
        defined = {v["key"] for v in env["values"]} | defined_in_collection
        assert used <= defined, (env_name, used - defined)


def test_it_covers_the_demonstrable_test_cases():
    text = COLLECTION.read_text()
    for case in (
        "T01",
        "T02",
        "T04",
        "T05",
        "T06",
        "T08",
        "T10",
        "T21",
        "T22",
        "T23",
        "T27",
        "T35",
        "T37",
        "T38",
        "T45",
        "T47",
        "T87",
    ):
        assert case in text, case
