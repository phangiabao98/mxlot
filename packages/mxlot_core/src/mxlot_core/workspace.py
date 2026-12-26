import asyncio
import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TypedDict
from uuid import UUID

import yaml
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError, ValidationError

from .models import Artifact, Payload

ROLES = ("portfolio", "ml", "research")
SCHEMAS = (
    "portfolio_input",
    "snapshot",
    "forecast_tool",
    "research_tool",
    "forecast_input",
    "research_input",
    "forecast_result",
    "research_result",
    "portfolio_result",
)
FORMATS = FormatChecker()
SNAPSHOT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")
RESOURCE_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


class _KnowledgeBundle(TypedDict):
    description: str
    entrypoint: str
    files: dict[str, str]


def validate(schema: Payload, value) -> None:
    Draft202012Validator(schema, format_checker=FORMATS).validate(value)


def timestamp(value: str) -> datetime:
    if not isinstance(value, str) or not FORMATS.conforms(value, "date-time"):
        raise ValueError("Expected an RFC 3339 timestamp.")
    return datetime.fromisoformat(value.replace("t", "T").replace("z", "Z"))


def object_json(path: Path | Traversable):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def canonical_json(value) -> bytes:
    return json.dumps(
        value, sort_keys=True, allow_nan=False, ensure_ascii=False
    ).encode("utf-8")


@dataclass(frozen=True)
class PortfolioInput:
    as_of: datetime
    horizon: str
    portfolio_snapshot_id: str
    question: str

    @classmethod
    def parse(cls, payload) -> "PortfolioInput":
        fields = {"as_of", "horizon", "portfolio_snapshot_id", "question"}
        if not isinstance(payload, dict) or set(payload) != fields:
            raise ValueError(
                "Expected as_of, horizon, portfolio_snapshot_id, and question."
            )
        return cls(
            timestamp(payload["as_of"]),
            payload["horizon"],
            payload["portfolio_snapshot_id"],
            payload["question"],
        )

    def payload(self) -> Payload:
        if not isinstance(
            self.as_of, datetime
        ) or self.as_of.utcoffset() != UTC.utcoffset(None):
            raise ValueError("as_of must use UTC.")
        return dict(asdict(self), as_of=self.as_of.isoformat().replace("+00:00", "Z"))


class Workspace:
    def __init__(self, project: Path, root: Path):
        self.project = project.resolve()
        self.root = root.resolve()

    def _write(self, folder: Path, value) -> Artifact:
        data = canonical_json(value)
        digest = hashlib.sha256(data).hexdigest()
        target = folder / f"{digest}.json"
        folder.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            with NamedTemporaryFile(dir=folder, delete=False) as file:
                file.write(data)
                temporary = Path(file.name)
            try:
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)
        return Artifact(target.relative_to(self.root).as_posix(), digest)

    async def write_input(self, run_id: UUID, value) -> Artifact:
        return await asyncio.to_thread(
            self._write, self.root / str(run_id) / "inputs", value
        )

    async def seal_result(self, run_id: UUID, attempt_id: UUID, value) -> Artifact:
        folder = self.root / str(run_id) / "results" / str(attempt_id)
        return await asyncio.to_thread(self._write, folder, value)

    async def write_feedback(
        self, run_id: UUID, attempt_id: UUID, note: str
    ) -> Artifact:
        folder = self.root / str(run_id) / "feedback" / str(attempt_id)
        return await asyncio.to_thread(self._write, folder, note)

    async def seal_parquet(self, source: Path, folder: Path) -> Artifact:
        def seal() -> Artifact:
            with source.open("rb") as file:
                digest = hashlib.file_digest(file, "sha256").hexdigest()
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / f"{digest}.parquet"
            try:
                target.hardlink_to(source)
            except FileExistsError:
                # Another attempt already published these bytes.
                pass
            source.unlink()
            return Artifact(target.relative_to(self.root).as_posix(), digest)

        return await asyncio.to_thread(seal)

    async def staging(self, run_id: UUID, attempt_id: UUID) -> Path:
        path = self.root / str(run_id) / "staging" / str(attempt_id)
        await asyncio.to_thread(path.mkdir, parents=True, exist_ok=True)
        return path

    def _read(self, artifact: Artifact):
        path = (self.root / artifact.ref).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("Artifact reference escapes the workspace.")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != artifact.digest:
            raise ValueError("Pinned artifact failed digest verification.")
        return json.loads(data)

    async def read(self, artifact: Artifact):
        return await asyncio.to_thread(self._read, artifact)

    def _project_path(self, relative: str) -> Path:
        path = (self.project / relative).resolve()
        if not path.is_relative_to(self.project):
            raise ValueError("Configured path escapes the project.")
        return path

    def _config(self, path: str) -> Payload:
        value = yaml.safe_load(self._project_path(path).read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise TypeError(f"Expected a YAML mapping in {path}.")
        return value

    def _knowledge_bundle(self, bundle_id: str, config) -> _KnowledgeBundle:
        if (
            not isinstance(config, dict)
            or set(config) != {"description", "path", "entrypoint"}
            or any(
                not isinstance(value, str) or not value.strip()
                for value in config.values()
            )
        ):
            raise ValueError(
                f"Invalid knowledge bundle {bundle_id!r}: expected description, path, and entrypoint."
            )
        relative = Path(config["path"])
        if relative.anchor or not relative.parts or ".." in relative.parts:
            raise ValueError(
                f"Knowledge bundle {bundle_id!r} requires a project-relative path."
            )
        folder = self._project_path(config["path"])
        if folder == self.project or not folder.is_dir():
            raise ValueError(
                f"Invalid knowledge directory for {bundle_id!r}: {relative}."
            )

        def raise_walk_error(error: OSError) -> None:
            raise error

        documents = {}
        for directory, subdirectories, filenames in folder.walk(
            on_error=raise_walk_error
        ):
            for name in (*subdirectories, *filenames):
                path = directory / name
                if path.is_symlink() or path.is_junction():
                    raise ValueError(
                        f"Knowledge bundle {bundle_id!r} contains a link: {path}."
                    )
            for name in filenames:
                path = directory / name
                if not path.is_file():
                    raise ValueError(
                        f"Knowledge bundle {bundle_id!r} contains a non-file: {path}."
                    )
                documents[path.relative_to(folder).as_posix()] = path.read_text(
                    encoding="utf-8"
                )
        entrypoint = config["entrypoint"]
        if entrypoint not in documents:
            raise ValueError(
                f"Knowledge bundle {bundle_id!r} is missing entrypoint {entrypoint!r}."
            )
        return {
            "description": config["description"],
            "entrypoint": entrypoint,
            "files": documents,
        }

    def _pin_knowledge(
        self, folder: Path, bundles: dict[str, _KnowledgeBundle]
    ) -> Payload:
        return {
            name: {
                "description": bundle["description"],
                "entrypoint": bundle["entrypoint"],
                "snapshot": asdict(self._write(folder, bundle["files"])),
            }
            for name, bundle in bundles.items()
        }

    def _profiles(
        self, runtime: Payload, selected: tuple[str, ...] = ROLES
    ) -> tuple[Payload, Payload, dict[str, list[str]], dict[str, _KnowledgeBundle]]:
        if not isinstance(runtime["routes"], dict):
            raise TypeError("routes must map roles to Codex profiles.")
        profiles = self._config("config/harnesses/codex.yaml")["profiles"]
        roles = {}
        guidance = {}
        mounted = {}
        catalog: Payload = {}
        bundles: dict[str, _KnowledgeBundle] = {}
        for role in selected:
            route = runtime["routes"].get(role)
            harness, _, profile_name = (
                route.partition("/") if isinstance(route, str) else ("", "", "")
            )
            profile = profiles.get(profile_name) if isinstance(profiles, dict) else None
            if (
                harness != "codex"
                or not isinstance(profile, dict)
                or set(profile) != {"model", "scope"}
                or (
                    profile["scope"] != "tool_only"
                    and not (role == "ml" and profile["scope"] == "full_access")
                )
                or not isinstance(profile["model"], str)
                or not profile["model"].strip()
            ):
                raise ValueError(f"Unsupported Codex permission profile for {role}.")
            role_config = self._config(f"config/agents/{role}.yaml")
            skills = role_config.get("skills", [])
            knowledge = role_config.get("knowledge", [])
            feedback = role_config.get("feedback", False)
            if (
                set(role_config) - {"instructions", "skills", "knowledge", "feedback"}
                or not isinstance(role_config.get("instructions"), str)
                or not isinstance(feedback, bool)
                or any(
                    not isinstance(ids, list)
                    or any(
                        not isinstance(name, str) or not RESOURCE_ID.fullmatch(name)
                        for name in ids
                    )
                    or len(set(ids)) != len(ids)
                    for ids in (skills, knowledge)
                )
            ):
                raise ValueError(f"Unsupported agent configuration for {role}.")
            if knowledge and not catalog:
                catalog = self._config("config/knowledge.yaml")
            for name in knowledge:
                if name not in bundles:
                    if name not in catalog:
                        raise ValueError(
                            f"Unknown knowledge bundle {name!r} for {role}."
                        )
                    bundles[name] = self._knowledge_bundle(name, catalog[name])
            roles[role] = dict(
                profile,
                harness=harness,
                name=profile_name,
                knowledge=knowledge,
                feedback=feedback,
            )
            instructions = self._project_path(role_config["instructions"]).read_text(
                encoding="utf-8"
            )
            guidance[role] = "\n\n".join(
                [
                    instructions,
                    *(
                        self._project_path(f"skills/{skill}/SKILL.md").read_text(
                            encoding="utf-8"
                        )
                        for skill in skills
                    ),
                ]
            )
            mounted[role] = skills
        return roles, guidance, mounted, bundles

    def pin_data(
        self, run_id: UUID, request: Payload
    ) -> tuple[Payload, Artifact, float]:
        try:
            runtime = self._config("config/runtime.yaml")
            roles, guidance, skills, bundles = self._profiles(runtime, ("data",))
            deadline, lease, attempts = self._runtime_limits(runtime)
        except (KeyError, TypeError, OSError, yaml.YAMLError) as exc:
            raise ValueError(f"Could not pin Data run: {exc}") from exc
        if "tradingview-chart-history" not in skills["data"]:
            raise ValueError(
                "Data Agent must mount tradingview-chart-history for chart history."
            )
        folder = self.root / str(run_id) / "inputs"
        pinned = {
            "roles": roles,
            "lease_seconds": lease,
            "max_attempts": attempts,
            "guidance": asdict(self._write(folder, guidance)),
            "knowledge": self._pin_knowledge(folder, bundles),
        }
        return pinned, self._write(folder, request), deadline

    @staticmethod
    def _runtime_limits(runtime: Payload) -> tuple[float, float, int]:
        deadline, lease, attempts = (
            runtime[key]
            for key in ("deadline_seconds", "lease_seconds", "max_attempts")
        )
        if any(
            type(value) not in (int, float) or not math.isfinite(value) or value <= 0
            for value in (deadline, lease)
        ):
            raise ValueError(
                "deadline_seconds and lease_seconds must be positive numbers."
            )
        if type(attempts) is not int or attempts <= 0:
            raise ValueError("max_attempts must be a positive integer.")
        return deadline, lease, attempts

    def _pin(
        self, run_id: UUID, request: PortfolioInput
    ) -> tuple[Payload, Artifact, float]:
        try:
            runtime = self._config("config/runtime.yaml")
            roles, guidance, _, bundles = self._profiles(runtime)
            deadline, lease, attempts = self._runtime_limits(runtime)
            runtime.setdefault(
                "consultation_deadline_seconds", runtime["deadline_seconds"]
            )
            value = runtime["consultation_deadline_seconds"]
            if (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError(
                    "consultation_deadline_seconds must be a positive number."
                )
            resources = files("mxlot_core")
            schema_dir = resources.joinpath("contracts", "handoffs")
            schemas = {
                name: object_json(schema_dir.joinpath(f"{name}.schema.json"))
                for name in SCHEMAS
            }
            for schema in schemas.values():
                Draft202012Validator.check_schema(schema)
            payload = request.payload()
            validate(schemas["portfolio_input"], payload)
            snapshot_id = request.portfolio_snapshot_id
            if not SNAPSHOT_ID.fullmatch(snapshot_id):
                raise ValueError("Expected a logical snapshot ID.")
            fixtures = resources.joinpath("fixtures")
            snapshot = object_json(
                fixtures.joinpath("snapshots", f"{snapshot_id}.json")
            )
            validate(schemas["snapshot"], snapshot)
            if snapshot["snapshot_id"] != snapshot_id:
                raise ValueError("Snapshot ID does not match the requested ID.")
            forecast = object_json(fixtures.joinpath("forecast.json"))
            validate(schemas["forecast_result"], forecast["result"])
            research = object_json(fixtures.joinpath("research.json"))
            if not isinstance(research, list):
                raise TypeError("Expected a list of research fixtures.")
            for source in research:
                if (
                    not isinstance(source["text"], str)
                    or not FORMATS.conforms(source["url"], "uri")
                    or timestamp(source["published_at"])
                    > timestamp(source["retrieved_at"])
                ):
                    raise ValueError("Invalid research fixture.")
            timestamp(forecast["as_of"])
            canonical_json([snapshot, forecast, research])
        except (
            KeyError,
            TypeError,
            OSError,
            ValidationError,
            SchemaError,
            yaml.YAMLError,
        ) as exc:
            detail = (
                exc.message
                if isinstance(exc, (ValidationError, SchemaError))
                else str(exc)
            )
            raise ValueError(f"Could not pin Portfolio run: {detail}") from exc

        directory = self.root / str(run_id) / "inputs"
        pinned = {
            "roles": roles,
            "lease_seconds": lease,
            "consultation_deadline_seconds": runtime["consultation_deadline_seconds"],
            "max_attempts": attempts,
            "guidance": asdict(self._write(directory, guidance)),
            "knowledge": self._pin_knowledge(directory, bundles),
            "schemas": asdict(self._write(directory, schemas)),
            "snapshot": asdict(self._write(directory, snapshot)),
            "fixtures": asdict(
                self._write(directory, {"forecast": forecast, "research": research})
            ),
        }
        return pinned, self._write(directory, payload), deadline

    async def pin(
        self, run_id: UUID, request: PortfolioInput
    ) -> tuple[Payload, Artifact, float]:
        return await asyncio.to_thread(self._pin, run_id, request)
