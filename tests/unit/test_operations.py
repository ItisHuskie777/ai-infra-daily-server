"""The files that run the service name settings, metrics, headings and packages that are
defined elsewhere, and nothing complains when one of them is renamed. These tests do."""

import json
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from app import metrics
from app import settings
from app.settings import Command

_ROOT = Path(__file__).resolve().parents[2]
_KUBERNETES = _ROOT / "deploy" / "k8s"
_MONITORING = _ROOT / "deploy" / "monitoring"
_DOCKERFILE = (_ROOT / "deploy" / "Dockerfile").read_text()
_COMMANDS: tuple[Command, ...] = ("serve", "deliver", "content", "maintain", "migrate")
# Set by the image that holds the model.
_IN_THE_IMAGE = {"content": {"EMBEDDING_MODEL"}}
_SUFFIXES = ("_bucket", "_sum", "_count")

type _Document = dict[str, object]


def _documents(path: Path) -> list[_Document]:
    return list(yaml.safe_load_all(path.read_text()))


def _base(name: str, kind: str) -> _Document:
    return next(
        document
        for document in _documents(_KUBERNETES / "base" / name)
        if document["kind"] == kind
    )


def _at(value: Any, *path: str | int) -> Any:
    for step in path:
        value = value[step]

    return value


def _kubernetes_settings(command: Command) -> set[str]:
    kustomization = _documents(_KUBERNETES / "base" / "kustomization.yaml")[0]

    generated = {
        str(_at(entry, "name")): {
            literal.partition("=")[0] for literal in _at(entry, "literals")
        }
        for entry in _at(kustomization, "configMapGenerator")
    }

    secret = {
        str(_at(document, "metadata", "name")): set(_at(document, "stringData"))
        for document in _documents(_KUBERNETES / "secrets.example.yaml")
    }

    name = f"aid-{command}"
    given = generated.get(name, set()) | secret[name]

    # The one setting that stands beside the number it has to equal.
    return given | {"DELIVERY_WORKERS"} if command == "deliver" else given


def _compose_settings(command: Command) -> set[str]:
    compose = _documents(_ROOT / "compose.yaml")[0]
    service = "api" if command == "serve" else command

    return set(_at(compose, "services", service, "environment"))


class TestSettings:
    @pytest.mark.parametrize("command", _COMMANDS)
    @pytest.mark.parametrize("source", [_kubernetes_settings, _compose_settings])
    def test_a_command_gets_what_it_requires_and_nothing_it_does_not_read(
        self, command: Command, source: Callable[[Command], set[str]]
    ) -> None:
        given = source(command) | _IN_THE_IMAGE.get(command, set())
        required = set(settings.REQUIRED[command])

        assert required - given == set()
        assert given - required - set(settings.OPTIONAL[command]) == set()


class TestManifests:
    def test_the_workers_share_the_rate_by_their_real_number(self) -> None:
        deployment = _base("deliver.yaml", "Deployment")
        container = _at(deployment, "spec", "template", "spec", "containers", 0)

        assert _at(container, "env") == [
            {
                "name": "DELIVERY_WORKERS",
                "value": str(_at(deployment, "spec", "replicas")),
            }
        ]

        assert _at(deployment, "spec", "strategy") == {"type": "Recreate"}

    def test_a_stopped_worker_may_finish_its_batch(self) -> None:
        deployment = _base("deliver.yaml", "Deployment")

        # The adapter gives a batch 60 seconds.
        assert (
            _at(deployment, "spec", "template", "spec", "terminationGracePeriodSeconds")
            > 60
        )

    def test_a_content_run_ends_itself_before_the_cluster_does(self) -> None:
        job = _at(_base("content.yaml", "CronJob"), "spec")
        deadline = _at(job, "jobTemplate", "spec", "activeDeadlineSeconds")

        assert settings.CONTENT_RUN_DEADLINE_MINUTES * 60 < deadline < 3_600
        assert _at(job, "jobTemplate", "spec", "backoffLimit") == 0
        assert _at(job, "concurrencyPolicy") == "Forbid"

    def test_the_paths_that_take_tokens_have_no_access_log(self) -> None:
        ingress = _base("ingress.yaml", "Ingress")
        paths = _at(ingress, "spec", "rules", 0, "http", "paths")

        assert {_at(path, "path") for path in paths} == {
            "/confirm",
            "/login",
            "/unsubscribe",
            "/feedback",
            "/quiz",
        }

        assert (
            _at(ingress, "metadata", "annotations")[
                "traefik.ingress.kubernetes.io/router.observability.accesslogs"
            ]
            == "false"
        )


class TestImages:
    def test_every_base_image_is_pinned_by_its_digest(self) -> None:
        stages = set(re.findall(r"^FROM \S+ AS (\S+)$", _DOCKERFILE, re.MULTILINE))
        bases = set(re.findall(r"^FROM (\S+)", _DOCKERFILE, re.MULTILINE)) - stages

        assert len(bases) == 2
        assert all(re.search(r"@sha256:[0-9a-f]{64}$", base) for base in bases)

    def test_the_model_is_pinned_to_a_commit_and_checked(self) -> None:
        stage = _DOCKERFILE.partition(" AS model\n")[2].partition("\nFROM ")[0]
        fetched = set(re.findall(r"[\w/]+\.(?:json|onnx_data|onnx)\b", stage))

        checked = {
            name for _, name in re.findall(r"^ +([0-9a-f]{64}) (\S+)", stage, re.M)
        }

        assert re.search(r"^ARG EMBEDDING_REVISION=[0-9a-f]{40}$", stage, re.MULTILINE)
        assert "sha256sum -c" in stage
        assert "onnx/model.onnx_data" in checked
        assert fetched == checked
        assert "HF_HUB_OFFLINE=1 python" in stage

    def test_the_runtime_image_leaves_out_what_only_the_model_and_browser_need(
        self,
    ) -> None:
        lock = tomllib.loads((_ROOT / "uv.lock").read_text())

        needs = {
            package["name"]: [
                entry["name"] for entry in package.get("dependencies", [])
            ]
            for package in lock["package"]
        }

        def reached(*, without: set[str]) -> set[str]:
            found: set[str] = set()
            waiting = list(needs["ai-infra-daily"])

            while waiting:
                name = waiting.pop()

                if name not in found | without:
                    found.add(name)
                    waiting.extend(needs[name])

            return found

        listed = re.search(r'LEFT_OUT="([^"]+)"', _DOCKERFILE)

        assert listed is not None

        assert set(listed[1].split()) == reached(without=set()) - reached(
            without={"fastembed", "playwright"}
        )

    def test_the_model_is_loaded_with_the_modules_that_were_copied(
        self, tmp_path: Path
    ) -> None:
        """The stage copies a few files by name, so that other edits keep its layer."""

        stage = _DOCKERFILE.split(" AS model\n")[1].split("\nFROM ")[0]
        copied = re.findall(r"^COPY (.+) (\S+)$", stage, flags=re.MULTILINE)

        for sources, target in copied:
            folder = tmp_path / target
            folder.mkdir(parents=True, exist_ok=True)

            for source in sources.split():
                shutil.copy(_ROOT / source, folder)

        imported = subprocess.run(
            [sys.executable, "-c", "import app.adapters.embeddings"],
            cwd=tmp_path,
            env={},
            capture_output=True,
            text=True,
            check=False,
        )

        assert copied != []
        assert imported.returncode == 0, imported.stderr

    def test_no_image_gets_the_tests_the_scripts_or_the_whole_folder(self) -> None:
        copied = [
            source
            for line in re.findall(r"^COPY (?!--from)(.+)$", _DOCKERFILE, re.MULTILINE)
            for source in line.split()[:-1]
        ]

        assert copied != []

        assert {source.split("/")[0] for source in copied} == {
            "README.md",
            "app",
            "migrations",
            "pyproject.toml",
            "templates",
            "uv.lock",
        }


def _rules() -> list[_Document]:
    groups = _at(_documents(_MONITORING / "alerts.yaml")[0], "groups")

    return [rule for group in groups for rule in _at(group, "rules")]


def _alerts() -> list[_Document]:
    return [rule for rule in _rules() if "alert" in rule]


def _dashboard_expressions() -> Iterator[str]:
    dashboard = json.loads((_MONITORING / "morning-delivery.json").read_text())

    for panel in dashboard["panels"]:
        for target in panel.get("targets", []):
            yield target["expr"]


def _expressions() -> list[str]:
    return [*(str(rule["expr"]) for rule in _rules()), *_dashboard_expressions()]


def _slugs(path: Path) -> set[str]:
    """The anchors GitHub gives the headings of a page."""

    headings = re.findall(r"^#+ (.+)$", path.read_text(), re.MULTILINE)

    return {
        re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")
        for heading in headings
    }


class TestMonitoring:
    def test_only_metrics_of_the_service_are_used(self) -> None:
        known = {metric.name for metric in metrics.ALL}

        histograms = {
            metric.name
            for metric in metrics.ALL
            if isinstance(metric, metrics.Histogram)
        }

        known |= {name + suffix for name in histograms for suffix in _SUFFIXES}
        known -= histograms

        used = {
            name
            for expression in _expressions()
            for name in re.findall(r"\baid_\w+", expression)
        }

        assert len(used) > 20
        assert used - known == set()

    def test_every_label_value_in_a_selector_exists(self) -> None:
        by_name = {metric.name: metric for metric in metrics.ALL}
        checked = 0

        for expression in _expressions():
            for name, body in re.findall(r"\b(aid_\w+)\{([^}]*)\}", expression):
                for label, operator, value in re.findall(
                    r'(\w+)(=~|!~|=)"([^"]*)"', body
                ):
                    # The one is a bucket, the other comes from the scraper.
                    if label in {"le", "job"}:
                        continue

                    allowed = by_name[name].labels[label]
                    pattern = re.escape(value) if operator == "=" else value

                    for wanted in pattern.split("|"):
                        checked += 1
                        assert any(re.fullmatch(wanted, entry) for entry in allowed)

        assert checked > 20

    def test_every_alert_names_a_section_of_a_runbook_and_how_urgent_it_is(
        self,
    ) -> None:
        for alert in _alerts():
            page, _, anchor = str(_at(alert, "annotations", "runbook")).partition("#")

            assert anchor in _slugs(_ROOT / page), alert["alert"]
            assert _at(alert, "labels", "severity") in {"page", "ticket"}

        assert len(_alerts()) > 20

    def test_the_section_of_an_alert_names_it(self) -> None:
        for alert in _alerts():
            page = str(_at(alert, "annotations", "runbook")).partition("#")[0]

            assert f"`{alert['alert']}`" in (_ROOT / page).read_text()


def _links() -> Iterator[tuple[Path, str]]:
    pages = [
        *_ROOT.glob("*.md"),
        *(_ROOT / "docs").rglob("*.md"),
        _ROOT / "migrations" / "README.md",
    ]

    for page in pages:
        for target in re.findall(r"\]\(([^)\s]+)\)", page.read_text()):
            if not target.startswith("https://"):
                yield page, target


def test_every_link_between_the_documents_has_a_target() -> None:
    links = list(_links())

    for page, target in links:
        if target.startswith("https://"):
            continue

        file, _, anchor = target.partition("#")
        linked = (page.parent / file).resolve() if file != "" else page

        assert linked.exists(), (page.name, target)
        assert anchor == "" or anchor in _slugs(linked), (page.name, target)

    assert len(links) > 30


def test_the_reference_of_the_settings_is_complete() -> None:
    reference = (_ROOT / "docs" / "environment.md").read_text()

    rows = re.findall(
        r"^\| `([A-Z][A-Z0-9_]+)` \|.*\| ([a-z, -]+) \|$", reference, re.M
    )

    described = {name: set(commands.split(", ")) for name, commands in rows}

    read = {
        name: {
            command
            for command in settings.REQUIRED
            if name in {*settings.REQUIRED[command], *settings.OPTIONAL[command]}
        }
        for names in (*settings.REQUIRED.values(), *settings.OPTIONAL.values())
        for name in names
    }

    assert described == read
