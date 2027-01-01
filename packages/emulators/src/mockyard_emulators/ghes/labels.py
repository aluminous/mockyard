"""Repository labels and the labels of pull requests (issue numbers).

Every repository has its labels (default set on first use, ``labels.defaults``); an issue
number (in the emulator always a pull request) holds an ordered set of label ids, so renaming
or recolouring a label shows on every PR that has it and deleting it removes it there. Names
compare case-insensitively. Adding a name the repository does not have creates the label
(colour ``ededed``). Adding and removing labels on a PR raises ``pull_request`` ``labeled`` /
``unlabeled`` (one event per label), re-emits the PR entity with a timeline entry and bumps
``updated_at``. The repository's labels are the entity ``ghes/repos/<owner>/<repo>/labels``,
emitted on every change (absent while the repository still has only its untouched defaults).
"""

from __future__ import annotations

import copy
import itertools
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import quote

from mockyard_emulators.core import entity_path
from mockyard_emulators.ghes.domain import PullRequestChanged, RepoRef
from mockyard_emulators.ghes.identity import Identity
from mockyard_emulators.ghes.repos import RepoMeta, legacy_node_id

if TYPE_CHECKING:
    from mockyard_emulators.ghes.pulls import PullRequest
    from mockyard_emulators.ghes.rest.render import Renderer
    from mockyard_emulators.ghes.service import GhesService

DEFAULT_LABELS: tuple[tuple[str, str, str], ...] = (
    ("bug", "d73a4a", "Something isn't working"),
    ("documentation", "0075ca", "Improvements or additions to documentation"),
    ("duplicate", "cfd3d7", "This issue or pull request already exists"),
    ("enhancement", "a2eeef", "New feature or request"),
    ("good first issue", "7057ff", "Good for newcomers"),
    ("help wanted", "008672", "Extra attention is needed"),
    ("invalid", "e4e669", "This doesn't seem right"),
    ("question", "d876e3", "Further information is requested"),
    ("wontfix", "ffffff", "This will not be worked on"),
)
"""GitHub's default repository labels (assumed for GHES 3.16; ``labels.defaults: false``
turns them off)."""

AUTO_COLOR = "ededed"
"""Colour of a label created without one, or created by adding its name to an issue."""

_COLOR = re.compile(r"[0-9a-fA-F]{6}")
MAX_DESCRIPTION = 100


@dataclass
class Label:
    id: int
    repo_id: int
    name: str
    color: str
    description: str | None = None
    default: bool = False

    def snapshot(self) -> Label:
        return copy.copy(self)


@dataclass(frozen=True)
class PullRequestLabeled(PullRequestChanged):
    """``pull_request`` ``labeled``/``unlabeled``; ``label`` is a snapshot."""

    kind: ClassVar[str] = "pull_request"
    label: Any = None

    def webhook_extra(self, r: Renderer, repo: RepoMeta) -> dict[str, Any]:
        return {"label": render_label(r, repo, self.label)}


@dataclass
class _State:
    repos: dict[int, dict[int, Label]] = field(default_factory=dict)
    issues: dict[tuple[int, int], list[int]] = field(default_factory=dict)
    ids: itertools.count = field(default_factory=lambda: itertools.count(1))


def render_label(r: Renderer, repo: RepoMeta, label: Label) -> dict[str, Any]:
    return {
        "id": label.id,
        "node_id": legacy_node_id("Label", label.id),
        "url": f"{r.u.repo_api(repo)}/labels/{quote(label.name, safe='')}",
        "name": label.name,
        "color": label.color,
        "default": label.default,
        "description": label.description,
    }


def _error(status: int, message: str, errors: list[dict[str, Any]] | None = None) -> Exception:
    from mockyard_emulators.ghes.service import ServiceError

    return ServiceError(status, message, errors)


def _invalid(field_name: str, code: str = "invalid") -> Exception:
    return _error(422, "Validation Failed",
                  [{"resource": "Label", "code": code, "field": field_name}])


class LabelService:
    def __init__(self, service: GhesService) -> None:
        self.svc = service
        self.state = _State()

    def reset(self) -> None:
        self.state = _State()

    def drop_repo(self, repo: RepoMeta) -> None:
        st = self.state
        st.repos.pop(repo.id, None)
        st.issues = {k: v for k, v in st.issues.items() if k[0] != repo.id}

    # ------------------------------------------------------------------- repository

    def _labels(self, repo: RepoMeta) -> dict[int, Label]:
        labels = self.state.repos.get(repo.id)
        if labels is None:
            labels = {}
            if self.svc.config.labels.defaults:
                for name, color, description in DEFAULT_LABELS:
                    lid = next(self.state.ids)
                    labels[lid] = Label(lid, repo.id, name, color, description, True)
            self.state.repos[repo.id] = labels
        return labels

    def for_repo(self, repo: RepoMeta) -> list[Label]:
        return sorted(self._labels(repo).values(), key=lambda lb: (lb.name.casefold(), lb.id))

    def get(self, repo: RepoMeta, name: str) -> Label | None:
        key = name.casefold()
        return next((lb for lb in self._labels(repo).values() if lb.name.casefold() == key),
                    None)

    @staticmethod
    def _check(color: Any, description: Any) -> None:
        if color is not None and (not isinstance(color, str) or not _COLOR.fullmatch(color)):
            raise _invalid("color")
        if description is not None and (not isinstance(description, str)
                                        or len(description) > MAX_DESCRIPTION):
            raise _invalid("description")

    def create(self, repo: RepoMeta, identity: Identity, name: Any, color: Any = None,
               description: Any = None, request_id: str | None = None) -> Label:
        if not isinstance(name, str) or not name.strip():
            raise _invalid("name", "missing_field")
        self._check(color, description)
        if self.get(repo, name) is not None:
            raise _invalid("name", "already_exists")
        lid = next(self.state.ids)
        label = Label(lid, repo.id, name, color or AUTO_COLOR, description)
        self._labels(repo)[lid] = label
        self._emit(repo, "created", identity, request_id, label)
        return label

    def update(self, repo: RepoMeta, label: Label, identity: Identity, body: dict[str, Any],
               request_id: str | None = None) -> Label:
        new_name = body.get("new_name")
        if new_name is not None:
            if not isinstance(new_name, str) or not new_name.strip():
                raise _invalid("name", "missing_field")
            other = self.get(repo, new_name)
            if other is not None and other is not label:
                raise _invalid("name", "already_exists")
        self._check(body.get("color"), body.get("description"))
        if new_name is not None:
            label.name = new_name
        if body.get("color") is not None:
            label.color = body["color"]
        if "description" in body:
            label.description = body["description"]
        self._emit(repo, "updated", identity, request_id, label)
        return label

    def delete(self, repo: RepoMeta, label: Label, identity: Identity,
               request_id: str | None = None) -> None:
        self._labels(repo).pop(label.id, None)
        for key, ids in self.state.issues.items():
            if key[0] == repo.id and label.id in ids:
                ids.remove(label.id)
        self._emit(repo, "deleted", identity, request_id, label)

    @staticmethod
    def entity(repo: RepoMeta) -> str:
        return entity_path("ghes", "repos", repo.owner, repo.name, "labels")

    def _emit(self, repo: RepoMeta, action: str, identity: Identity, request_id: str | None,
              label: Label) -> None:
        self.svc.sink.emit(
            f"ghes.label.{action}",
            {"repo": repo.full_name, "id": label.id, "name": label.name,
             "actor": identity.to_event(), "request_id": request_id},
            entity=self.entity(repo),
            state={"labels": [
                {"id": lb.id, "name": lb.name, "color": lb.color,
                 "description": lb.description, "default": lb.default}
                for lb in self.for_repo(repo)
            ]},
            correlation=request_id,
        )

    # ---------------------------------------------------------------------- issues

    def on_issue(self, repo: RepoMeta, number: int) -> list[Label]:
        labels = self._labels(repo)
        ids = self.state.issues.get((repo.id, number), [])
        found = [labels[i] for i in ids if i in labels]
        return sorted(found, key=lambda lb: (lb.name.casefold(), lb.id))

    def names(self, repo: RepoMeta, number: int) -> list[str]:
        return [lb.name for lb in self.on_issue(repo, number)]

    def render_for(self, r: Renderer, repo: RepoMeta, number: int) -> list[dict[str, Any]]:
        return [render_label(r, repo, lb) for lb in self.on_issue(repo, number)]

    @staticmethod
    def parse_names(raw: Any, *, allow_string: bool) -> list[str]:
        """The request body forms of add/set labels: ``{"labels": [...]}`` (names or
        ``{"name": ...}`` objects), a bare array of either, or (set only) one string."""
        if isinstance(raw, dict):
            if "labels" not in raw:
                raise _error(422, "Invalid request.\n\n\"labels\" wasn't supplied.")
            raw = raw["labels"]
        if isinstance(raw, str) and allow_string:
            raw = [raw]
        if not isinstance(raw, list):
            raise _error(422, "Invalid request.\n\nFor 'labels', expected an array.")
        names: list[str] = []
        for item in raw:
            name = item.get("name") if isinstance(item, dict) else item
            if not isinstance(name, str) or not name.strip():
                raise _invalid("name", "missing_field")
            if name.casefold() not in {n.casefold() for n in names}:
                names.append(name)
        return names

    async def add(self, repo: RepoMeta, pr: PullRequest, identity: Identity, names: list[str],
                  request_id: str | None) -> list[Label]:
        ids = self.state.issues.setdefault((repo.id, pr.number), [])
        added = []
        for name in names:
            label = self.get(repo, name) or self.create(repo, identity, name,
                                                        request_id=request_id)
            if label.id not in ids:
                ids.append(label.id)
                added.append(label)
        for label in added:
            await self._changed(repo, pr, "labeled", identity, label, request_id)
        return self.on_issue(repo, pr.number)

    async def remove(self, repo: RepoMeta, pr: PullRequest, identity: Identity,
                     labels: list[Label], request_id: str | None) -> list[Label]:
        ids = self.state.issues.setdefault((repo.id, pr.number), [])
        for label in labels:
            if label.id in ids:
                ids.remove(label.id)
                await self._changed(repo, pr, "unlabeled", identity, label, request_id)
        return self.on_issue(repo, pr.number)

    async def set(self, repo: RepoMeta, pr: PullRequest, identity: Identity, names: list[str],
                  request_id: str | None) -> list[Label]:
        keep = {n.casefold() for n in names}
        gone = [lb for lb in self.on_issue(repo, pr.number) if lb.name.casefold() not in keep]
        await self.remove(repo, pr, identity, gone, request_id)
        return await self.add(repo, pr, identity, names, request_id)

    async def _changed(self, repo: RepoMeta, pr: PullRequest, action: str, identity: Identity,
                       label: Label, request_id: str | None) -> None:
        pr.updated_at = self.svc.clock()
        self.svc.pulls.note(repo, pr, action, identity, {"label": label.name})
        await self.svc.events.publish(PullRequestLabeled(
            RepoRef(repo.id, repo.owner, repo.name), identity, "rest", request_id,
            action=action, number=pr.number, pull=pr.snapshot(), label=label.snapshot(),
        ))
