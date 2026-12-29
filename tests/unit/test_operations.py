"""The files that run the service name settings, metrics, headings and packages that are
defined elsewhere, and nothing complains when one of them is renamed. These tests do."""

import argparse
import json
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import pytest
import yaml

from app import metrics
from app import settings
from app.commands import admin
from app.settings import Command

_ROOT = Path(__file__).resolve().parents[2]
_KUBERNETES = _ROOT / "deploy" / "k8s"
_WORKFLOWS = _ROOT / ".github" / "workflows"
_MONITORING = _ROOT / "deploy" / "monitoring"
_OPERATIONS = _ROOT / "docs" / "operations"
_KUBERNETES_PAGE = (_OPERATIONS / "kubernetes.md").read_text()
_DOCKERFILE = (_ROOT / "deploy" / "Dockerfile").read_text()
_COMMANDS: tuple[Command, ...] = ("serve", "deliver", "content", "maintain", "migrate")
# Set by the image that holds the model.
_IN_THE_IMAGE = {"content": {"EMBEDDING_MODEL"}}
_SUFFIXES = ("_bucket", "_sum", "_count")

type _Document = dict[str, object]


def _documents(path: Path) -> list[_Document]:
    return list(yaml.safe_load_all(path.read_text()))


def _object(path: str, kind: str) -> _Document:
    return next(
        document
        for document in _documents(_KUBERNETES / path)
        if document["kind"] == kind
    )


def _base(name: str, kind: str) -> _Document:
    return _object(f"base/{name}", kind)


def _at(value: Any, *path: str | int) -> Any:
    for step in path:
        value = value[step]

    return value


def _kubernetes_settings(command: Command) -> set[str]:
    kustomization = _documents(_KUBERNETES / "settings" / "kustomization.yaml")[0]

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


def _pods() -> Iterator[_Document]:
    for path in sorted(_KUBERNETES.rglob("*.yaml")):
        for document in _documents(path):
            match document.get("kind"):
                case "Deployment" | "Job":
                    yield _at(document, "spec", "template", "spec")
                case "CronJob":
                    yield _at(
                        document, "spec", "jobTemplate", "spec", "template", "spec"
                    )
                case "Pod":
                    yield _at(document, "spec")
                case _:
                    continue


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

    def test_the_operator_reads_the_same_word_about_the_standbys_as_a_worker(
        self,
    ) -> None:
        """`aid admin status` would else call a server unsafe that is not."""

        maps = _at(
            _documents(_KUBERNETES / "settings" / "kustomization.yaml")[0],
            "configMapGenerator",
        )

        in_cluster = {
            _at(entry, "name"): dict(
                literal.split("=", 1) for literal in _at(entry, "literals")
            ).get("DATABASE_REPLICATION")
            for entry in maps
        }

        services = _at(_documents(_ROOT / "compose.yaml")[0], "services")

        in_compose = {
            name: _at(services, name, "environment").get("DATABASE_REPLICATION")
            for name in ("deliver", "operator")
        }

        assert in_cluster["aid-operator"] == in_cluster["aid-deliver"] == "synchronous"
        assert in_compose == {"deliver": "none", "operator": "none"}

        for command in ("deliver", "admin", "import-legacy"):
            assert "DATABASE_REPLICATION" in settings.OPTIONAL[command]


class TestContentOnOneHost:
    def test_no_process_beside_the_content_run_holds_its_secrets(self) -> None:
        """A shell or an init that starts it keeps its variables readable in `/proc`
        for the processes that read the pages of strangers."""

        content = _at(_documents(_ROOT / "compose.yaml")[0], "services", "content")

        assert _at(content, "command") == ["aid", "content"]
        assert _at(content, "init") is False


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

    def test_a_release_leaves_the_number_of_api_pods_to_the_autoscaler(self) -> None:
        deployment = _base("api.yaml", "Deployment")
        autoscaler = _at(_base("api.yaml", "HorizontalPodAutoscaler"), "spec")

        assert "replicas" not in _at(deployment, "spec")

        assert _at(autoscaler, "scaleTargetRef") == {
            "apiVersion": deployment["apiVersion"],
            "kind": "Deployment",
            "name": _at(deployment, "metadata", "name"),
        }

        # A share of the request, so without one there is nothing to scale by.
        container = _at(deployment, "spec", "template", "spec", "containers", 0)
        assert _at(container, "resources", "requests", "cpu") == "1"
        assert 1 < _at(autoscaler, "minReplicas") < _at(autoscaler, "maxReplicas")

    def test_the_connections_that_the_documents_add_up_are_those_of_the_manifests(
        self,
    ) -> None:
        """And the check of a release compares that sum with the server."""

        kustomization = _documents(_KUBERNETES / "settings" / "kustomization.yaml")[0]

        pools = {
            _at(entry, "name"): int(
                dict(literal.split("=", 1) for literal in _at(entry, "literals"))[
                    "DATABASE_POOL_MAX"
                ]
            )
            for entry in _at(kustomization, "configMapGenerator")
        }

        api = _at(_base("api.yaml", "HorizontalPodAutoscaler"), "spec", "maxReplicas")

        surge = _at(
            _base("api.yaml", "Deployment"),
            *("spec", "strategy", "rollingUpdate", "maxSurge"),
        )

        workers = _at(_base("deliver.yaml", "Deployment"), "spec", "replicas")

        job = _at(_object("check/job.yaml", "Job"), "spec", "template", "spec")
        checks = _at(job, "containers")

        # A run has one more for its lease, a check opens one, and so does `psql`.
        needed = [
            (api + surge) * pools["aid-serve"],
            workers * pools["aid-deliver"],
            pools["aid-content"] + 1,
            pools["aid-maintain"] + 1,
            len(checks),
            pools["aid-operator"] + 1,
        ]

        rows = re.findall(
            r"^\| (?P<name>[^|]+) \|[^\n]*\| (?P<sum>\d+) \|$",
            _KUBERNETES_PAGE.partition("| Process | Pods |")[2].partition("\n\n")[0],
            re.MULTILINE,
        )

        *parts, total = [int(number) for _, number in rows]

        given = [
            arguments[arguments.index("--connections") + 1]
            for arguments in (_at(check, "args") for check in checks)
            if "--connections" in arguments
        ]

        assert parts == needed
        assert total == sum(needed)
        assert given == [str(total)]
        # What the page tells to set, of which four fifths are for the service.
        assert total < 200 * 0.8

    @pytest.mark.parametrize("path", ["check/job.yaml", "migrate/job.yaml"])
    def test_a_job_ends_itself_and_leaves_time_for_its_image(self, path: str) -> None:
        # The first pod on a node waits for an image of 2 GB, and whoever releases
        # waits for the Job.
        assert _at(_object(path, "Job"), "spec", "activeDeadlineSeconds") >= 900
        assert _at(_object(path, "Job"), "spec", "backoffLimit") == 0

    def test_a_missing_worker_is_noticed_from_the_number_that_should_run(self) -> None:
        replicas = _at(_base("deliver.yaml", "Deployment"), "spec", "replicas")
        rule = next(r for r in _alerts() if r["alert"] == "AidDeliveryWorkerMissing")

        assert str(rule["expr"]).endswith(f"< {replicas}")

    @pytest.mark.parametrize("name", ["api.yaml", "deliver.yaml"])
    def test_a_pod_that_is_not_ready_is_still_measured(self, name: str) -> None:
        service = next(
            document
            for document in _documents(_KUBERNETES / "base" / name)
            if str(_at(document, "metadata", "name")).endswith("-internal")
        )

        assert _at(service, "spec", "publishNotReadyAddresses") is True

    def test_the_check_of_a_release_has_what_each_command_has(self) -> None:
        job = _object("check/job.yaml", "Job")
        found: dict[str, tuple[object, object]] = {}

        for container in _at(job, "spec", "template", "spec", "containers"):
            *check, command = _at(container, "args")

            if command == "serve":
                del check[4:6]

            assert check == ["aid", "config", "check", "--database", "--command"]
            found[command] = (_at(container, "image"), _at(container, "envFrom"))

        spec = ("spec", "template", "spec")
        of_job = ("spec", "jobTemplate", *spec)

        expected = {
            command: (
                _at(_object(path, kind), *where, "containers", 0, "image"),
                _at(_object(path, kind), *where, "containers", 0, "envFrom"),
            )
            for command, path, kind, where in (
                ("serve", "base/api.yaml", "Deployment", spec),
                ("deliver", "base/deliver.yaml", "Deployment", spec),
                ("import-legacy", "base/operator.yaml", "Deployment", spec),
                ("content", "base/content.yaml", "CronJob", of_job),
                ("maintain", "base/maintain.yaml", "CronJob", of_job),
                ("migrate", "migrate/job.yaml", "Job", spec),
            )
        }

        assert found == expected

    def test_the_file_that_the_addresses_name_is_mounted_in_every_pod(self) -> None:
        secrets = _documents(_KUBERNETES / "secrets.example.yaml")

        named = {
            parse_qs(urlsplit(url).query)["sslrootcert"][0]
            for secret in secrets
            if (url := _at(secret, "stringData").get("DATABASE_URL"))
        }

        assert len(named) == 1
        folder, _, file = named.pop().rpartition("/")
        assert file == "ca.crt"
        pods = [*_pods()]
        assert len(pods) == 8

        for pod in pods:
            volumes = {_at(entry, "name"): entry for entry in _at(pod, "volumes")}
            source = _at(volumes, "database-ca", "configMap", "name")
            assert source == "aid-database-ca"

            for container in _at(pod, "containers"):
                mounted = {
                    _at(entry, "name"): _at(entry, "mountPath")
                    for entry in _at(container, "volumeMounts")
                }

                assert mounted["database-ca"] == folder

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

    def test_the_way_to_the_identity_provider_is_that_of_the_workers_but_for_the_api(
        self,
    ) -> None:
        policy = _object(
            "components/single-sign-on/networkpolicy.yaml", "NetworkPolicy"
        )

        workers = next(
            document
            for document in _documents(_KUBERNETES / "base" / "networkpolicies.yaml")
            if _at(document, "metadata", "name") == "allow-public-https"
        )

        assert _at(policy, "spec", "egress") == _at(workers, "spec", "egress")
        chosen = _at(policy, "spec", "podSelector", "matchLabels")
        api = _at(_base("api.yaml", "Deployment"), "spec", "template", "metadata")
        assert chosen.items() <= _at(api, "labels").items()

    def test_the_paths_that_take_tokens_have_no_access_log(self) -> None:
        ingress = _base("ingress.yaml", "Ingress")
        paths = _at(ingress, "spec", "rules", 0, "http", "paths")

        assert {_at(path, "path") for path in paths} == {
            "/confirm",
            "/login",
            "/unsubscribe",
            "/feedback",
            "/quiz",
            "/oidc",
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


class TestWorkflows:
    def test_every_action_is_pinned_to_a_commit(self) -> None:
        used = [
            line
            for path in sorted(_WORKFLOWS.glob("*.yml"))
            for line in re.findall(r"uses: (.+)", path.read_text())
        ]

        assert len(used) > 10
        assert all(re.fullmatch(r"[\w/-]+@[0-9a-f]{40} # v\S+", line) for line in used)

    def test_a_release_is_started_by_a_person_or_a_version_and_by_nothing_else(
        self,
    ) -> None:
        release = _documents(_WORKFLOWS / "release.yml")[0]

        # YAML reads the key `on` as true.
        assert release[True] == {  # type: ignore[index]  # As above.
            "workflow_dispatch": None,
            "push": {"tags": ["v[0-9]+.[0-9]+.[0-9]+"]},
        }

        assert _at(release, "permissions") == {}

    def test_a_release_gets_the_name_of_its_version_after_the_signature(self) -> None:
        """A run that failed at the signature can then be started again."""

        release = _documents(_WORKFLOWS / "release.yml")[0]
        steps = _at(release, "jobs", "image", "steps")
        script = [str(step.get("run", "")) for step in steps]

        named = [i for i, run in enumerate(script) if "$GITHUB_REF_NAME" in run]
        signed = [i for i, run in enumerate(script) if "cosign sign" in run]
        verified = [i for i, run in enumerate(script) if "cosign verify" in run]
        pushed = [i for i, run in enumerate(script) if "docker push" in run]

        assert len(pushed) == 2
        assert "exists already" in script[pushed[0]]
        assert named[-1] == pushed[1]
        assert pushed[0] < signed[0] < verified[0] < pushed[1]

    def test_the_daily_audit_accepts_what_ci_accepts(self) -> None:
        audits = {
            name: re.findall(
                r"uv run pip-audit.*", (_WORKFLOWS / f"{name}.yml").read_text()
            )
            for name in ("ci", "audit")
        }

        assert len(audits["ci"]) == 1
        assert audits["ci"] == audits["audit"]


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


def _operator_commands() -> Iterator[tuple[str, list[str]]]:
    """What the pages tell to type. A name of a command in a sentence, without any
    argument, is not one of them."""

    for page in sorted((_ROOT / "docs").rglob("*.md")):
        text = page.read_text()

        blocks = [
            line
            for block in re.findall(r"```bash\n(.*?)```", text, re.DOTALL)
            for line in block.replace("\\\n", " ").splitlines()
        ]

        inline = [
            " ".join(quoted.split())
            for quoted in re.findall(r"`(aid admin [^`]+)`", text)
            if re.search(r"[<$]| \S+_paused", quoted)
        ]

        for line in (*blocks, *inline):
            if found := re.search(r"aid admin (.+)", line):
                command = found[1].partition(" > ")[0].partition(" < ")[0]

                yield (
                    page.name,
                    shlex.split(
                        command.replace("YYYY-MM-DD", "2026-01-31"), comments=True
                    ),
                )


def test_every_operator_command_of_the_documents_is_one(
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = argparse.ArgumentParser(exit_on_error=False)
    admin.configure(parser)
    wrong: list[tuple[str, list[str], str]] = []
    commands = [*_operator_commands()]

    for page, words in commands:
        try:
            parser.parse_args(words)
        except SystemExit, argparse.ArgumentError:
            wrong.append((page, words, capsys.readouterr().err))

    assert wrong == []
    assert len(commands) > 10


def _choices(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    return {
        name: child
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
        for name, child in action.choices.items()
    }


def test_the_readme_lists_every_operator_command() -> None:
    parser = argparse.ArgumentParser()
    admin.configure(parser)

    commands = {
        f"{area} {action}".strip()
        for area, child in _choices(parser).items()
        for action in (_choices(child) or [""])
    }

    table = (_ROOT / "README.md").read_text().partition("| `aid admin` |")[2]
    listed: set[str] = set()

    for cell in re.findall(r"^\| (`.+?`) \|", table.partition("\n\n")[0], re.M):
        area = ""

        # A row names the area once: `edition hold`, `release`.
        for name in re.findall(r"`([^`]+)`", cell):
            words = [word for word in name.split() if not word.isupper()]

            if len(words) == 2:
                area = f"{words[0]} "

            listed.add(words[0] if area == "" else f"{area}{words[-1]}")

    assert listed == commands


def test_the_smoke_test_is_called_with_what_it_requires() -> None:
    script = (_ROOT / "scripts" / "smoke_test.py").read_text()
    required = set(re.findall(r'"(--[a-z-]+)", required=True', script))
    called = re.search(r"scripts\.smoke_test (.+)", (_ROOT / "README.md").read_text())

    assert called is not None
    assert required != set()
    assert set(re.findall(r"--[a-z-]+", called[1])) == required


def test_a_new_secret_reaches_every_process_that_runs_all_the_time() -> None:
    running = {
        str(_at(document, "metadata", "name"))
        for path in (_KUBERNETES / "base").glob("*.yaml")
        for document in _documents(path)
        if document["kind"] == "Deployment"
    }

    page = (_OPERATIONS / "runbooks" / "secret-rotation.md").read_text()

    for text in (page, _KUBERNETES_PAGE):
        restarts = re.findall(r"rollout restart ((?:\\\n|.)+)", text)

        assert set(re.findall(r"deployment/(\S+)", restarts[0])) == running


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


class TestWaitForJob:
    """The script of a release, with a `kubectl` that answers from a list."""

    def _run(
        self, folder: Path, *answers: str, status: int = 0
    ) -> subprocess.CompletedProcess[str]:
        for number, answer in enumerate(answers):
            (folder / f"{number}").write_text(answer)

        fake = folder / "kubectl"

        fake.write_text(
            "#!/bin/sh\n"
            f"cd {folder}\n"
            'case "$*" in\n'
            '  *" logs "*) echo "[pod/aid-check] database: not ready"; exit 0 ;;\n'
            '  *message*) echo "Job has reached the limit"; exit 0 ;;\n'
            "esac\n"
            f"[ {status} -eq 0 ] || exit {status}\n"
            "asked=$(cat asked 2>/dev/null || echo 0)\n"
            "echo $((asked + 1)) > asked\n"
            'cat "$asked"\n'
        )

        fake.chmod(0o755)

        return subprocess.run(
            [_KUBERNETES / "wait-for-job.sh", "aid-check"],
            env={"PATH": f"{folder}:/usr/bin:/bin", "POLL_SECONDS": "0"},
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

    def test_it_waits_for_the_end_and_prints_the_logs(self, tmp_path: Path) -> None:
        ended = self._run(
            tmp_path, "", "SuccessCriteriaMet", "SuccessCriteriaMet Complete"
        )

        assert ended.returncode == 0
        assert "[pod/aid-check]" in ended.stdout
        assert ended.stdout.endswith("aid-check ended well\n")

    def test_a_job_that_failed_ends_it_at_once(self, tmp_path: Path) -> None:
        ended = self._run(tmp_path, "", "FailureTarget Failed")

        assert ended.returncode == 1
        assert "database: not ready" in ended.stdout
        assert ended.stderr == "aid-check FAILED: Job has reached the limit\n"

    def test_a_cluster_that_does_not_answer_ends_it(self, tmp_path: Path) -> None:
        assert self._run(tmp_path, status=7).returncode == 7

    def test_the_steps_of_a_release_stop_at_a_job_that_failed(self) -> None:
        steps = _KUBERNETES_PAGE.partition("\n## Release\n")[2].partition("\n## ")[0]
        jobs = steps.partition("```bash\n")[2].partition("```")[0]
        chain = jobs.partition("\n")[2].replace("\n", " ").split(" && ")

        assert [step.split()[-1].rpartition("/")[2] for step in chain] == [
            "migrate",
            "aid-migrate",
            "check",
            "aid-check",
        ]

        assert "kubectl -n ai-infra-daily wait" not in steps
