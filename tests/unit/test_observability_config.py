"""Provisioned observability config matches the code (FR10, D25)."""

import json
import re
from pathlib import Path

import pytest
import yaml
from prometheus_client import Counter, Gauge, Histogram

from app import metrics as app_metrics
from services import observability as fake_metrics

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
OBS = ROOT / "observability"
DASHBOARD = OBS / "grafana" / "dashboards" / "agent-runtime.json"
PROMQL_FUNCTIONS = {"histogram_quantile", "label_replace", "count_over_time"}


def defined_series() -> set[str]:
    """Every series name the code can expose."""
    names = set()
    for module in (app_metrics, fake_metrics):
        for value in vars(module).values():
            if isinstance(value, Counter):
                names.add(f"{value._name}_total")
            elif isinstance(value, Histogram):
                names |= {
                    f"{value._name}_{s}" for s in ("bucket", "count", "sum")
                }
            elif isinstance(value, Gauge):
                names.add(value._name)
    return names


def panels() -> list[dict]:
    return [
        p
        for p in json.loads(DASHBOARD.read_text())["panels"]
        if p["type"] != "row"
    ]


def test_dashboard_only_queries_metrics_the_code_defines():
    known = defined_series()
    for panel in panels():
        if panel["datasource"]["uid"] != "prometheus":
            continue  # LogQL / TraceQL are checked elsewhere
        for target in panel["targets"]:
            if "expr" not in target:
                continue
            used = {
                token
                for token in re.findall(r"[a-z_][a-z0-9_]*", target["expr"])
                if "_" in token and token not in PROMQL_FUNCTIONS
            }
            assert used, f"{panel['title']}: no metric in {target['expr']}"
            assert used <= known, f"{panel['title']}: unknown {used - known}"


def test_every_panel_has_a_title_description_and_known_datasource():
    datasources = yaml.safe_load(
        (OBS / "grafana/provisioning/datasources/datasources.yml").read_text()
    )["datasources"]
    uids = {d["uid"] for d in datasources}
    assert uids == {"prometheus", "tempo", "loki"}
    for panel in panels():
        assert panel["title"]
        assert panel.get("description"), panel["title"]
        assert panel["datasource"]["uid"] in uids


def test_dashboard_covers_the_flow_end_to_end():
    titles = " ".join(p["title"].lower() for p in panels())
    for topic in (
        "run duration",
        "first token",
        "llm",
        "payment",
        "refund",
        "approval",
        "resumed",
        "superseded",
        "fault",
        "traces",
    ):
        assert topic in titles, topic
    trace_panels = [p for p in panels() if p["datasource"]["uid"] == "tempo"]
    assert trace_panels and "run" in trace_panels[0]["targets"][0]["query"]


def test_prometheus_scrapes_every_service_and_finds_all_workers():
    config = yaml.safe_load((OBS / "prometheus.yml").read_text())
    jobs = {job["job_name"]: job for job in config["scrape_configs"]}
    assert set(jobs) >= {"api", "worker", "fake-llm", "fake-payments"}
    [discovery] = jobs["worker"]["dns_sd_configs"]
    assert discovery["names"] == ["worker"] and discovery["port"] == 9100


def test_compose_wires_tracing_metrics_and_seed_data():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    services = compose["services"]
    for name in ("api", "worker", "fake-llm", "fake-payments"):
        env = services[name]["environment"]
        assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://tempo:4318", name
    assert services["worker"]["environment"]["METRICS_PORT"] == "9100"
    assert services["api"]["environment"]["SEED_DEMO_DATA"] == "1"
    images = {
        s: services[s]["image"] for s in ("prometheus", "grafana", "tempo")
    }
    assert images == {
        "prometheus": "prom/prometheus:v2.55.1",
        "grafana": "grafana/grafana:11.3.1",
        "tempo": "grafana/tempo:2.6.1",
    }


def test_gauges_shared_by_every_process_are_scoped_to_their_owner():
    # All processes import the same metrics module, so an api-only gauge
    # is also exported (as 0) by every worker. Queries must pick the
    # process that owns it, or a stat shows several conflicting values.
    owners = {
        "approvals_pending": 'job="api"',
        "runs_by_status": 'job="api"',
        "worker_active_runs": 'job="worker"',
    }
    for panel in panels():
        for target in panel["targets"]:
            for gauge, selector in owners.items():
                if gauge in target.get("expr", ""):
                    assert selector in target["expr"], (panel["title"], gauge)


def test_t91_exemplars_are_stored_and_link_to_tempo():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    command = compose["services"]["prometheus"]["command"]
    assert "--enable-feature=exemplar-storage" in command
    datasources = yaml.safe_load(
        (OBS / "grafana/provisioning/datasources/datasources.yml").read_text()
    )["datasources"]
    prometheus = next(d for d in datasources if d["uid"] == "prometheus")
    [link] = prometheus["jsonData"]["exemplarTraceIdDestinations"]
    assert link == {"name": "trace_id", "datasourceUid": "tempo"}
    latency = [
        p
        for p in panels()
        if "latency" in p["title"].lower() or "duration" in p["title"].lower()
    ]
    assert latency
    for panel in latency:
        assert all(t.get("exemplar") for t in panel["targets"]), panel["title"]


def test_t92_logs_flow_to_loki_and_link_to_traces():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    services = compose["services"]
    assert services["loki"]["image"] == "grafana/loki:3.2.1"
    assert services["alloy"]["image"] == "grafana/alloy:v1.4.3"
    assert any("docker.sock" in v for v in services["alloy"]["volumes"])
    # Workers start after Alloy; the 1m default refresh hid them.
    assert 'refresh_interval = "5s"' in (OBS / "alloy.alloy").read_text()
    for name in ("api", "worker", "fake-llm", "fake-payments"):
        assert services[name]["environment"]["LOG_JSON"] == "1", name
    datasources = {
        d["uid"]: d
        for d in yaml.safe_load(
            (
                OBS / "grafana/provisioning/datasources/datasources.yml"
            ).read_text()
        )["datasources"]
    }
    [field] = datasources["loki"]["jsonData"]["derivedFields"]
    assert field["datasourceUid"] == "tempo"
    assert (
        datasources["tempo"]["jsonData"]["tracesToLogsV2"]["datasourceUid"]
        == "loki"
    )
    logs = [p for p in panels() if p["datasource"]["uid"] == "loki"]
    assert logs and logs[0]["type"] == "logs"


def test_tempo_streams_search_results_to_grafana():
    # Grafana 11 runs TraceQL searches as streams; without this the
    # "Recent run traces" panel fails while direct Tempo calls work.
    tempo = yaml.safe_load((OBS / "tempo.yaml").read_text())
    assert tempo["stream_over_http_enabled"] is True
