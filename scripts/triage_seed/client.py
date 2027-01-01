"""Thin client for the public Tracecat REST API used by the seed and eval."""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Self

import httpx
import orjson
from pydantic import BaseModel, Field, TypeAdapter

from tracecat.cases.enums import CaseVerdict
from tracecat.triage.schemas import CaseTriageRead

DEFAULT_API_URL = "http://localhost/api"
SEED_UID_PATH = ("finding_info", "uid")
PAGE_SIZE = 200
_TRIAGE_ADAPTER: TypeAdapter[CaseTriageRead | None] = TypeAdapter(CaseTriageRead | None)


class SeedEnvironmentError(RuntimeError):
    """The seed tooling was pointed at an environment it must not touch."""


class FindingInfo(BaseModel):
    uid: str | None = Field(default=None)


class SeedPayload(BaseModel):
    finding_info: FindingInfo | None = Field(default=None)


class SeededCase(BaseModel):
    """The slice of a case list item the seed tooling reads."""

    id: str
    short_id: str
    verdict: CaseVerdict | None = Field(default=None)
    payload: SeedPayload | None = Field(default=None)

    @property
    def seed_key(self) -> str | None:
        if self.payload is None or self.payload.finding_info is None:
            return None
        return self.payload.finding_info.uid


class CasePage(BaseModel):
    items: list[SeededCase]
    next_cursor: str | None = Field(default=None)


@dataclass(frozen=True, slots=True)
class ApiSettings:
    api_url: str
    workspace_id: str
    api_key: str | None
    email: str
    password: str

    @classmethod
    def from_env(cls, *, workspace_id: str, api_url: str | None) -> Self:
        return cls(
            api_url=(
                api_url or os.environ.get("TRACECAT__PUBLIC_API_URL") or DEFAULT_API_URL
            ).rstrip("/"),
            workspace_id=workspace_id,
            api_key=os.environ.get("TRACECAT__SEED_API_KEY") or None,
            email=os.environ.get("TRACECAT__DEV_USER_EMAIL") or "dev@tracecat.com",
            password=os.environ.get("TRACECAT__DEV_USER_PASSWORD") or "password1234",
        )


def ensure_not_production() -> None:
    app_env = (os.environ.get("TRACECAT__APP_ENV") or "development").strip().lower()
    if app_env == "production":
        raise SeedEnvironmentError(
            "Refusing to run: TRACECAT__APP_ENV is production. "
            "The triage seed is for development stacks only."
        )


class TracecatClient:
    """Workspace-scoped REST client. Authenticates like any other API user."""

    def __init__(self, settings: ApiSettings, http: httpx.Client | None = None) -> None:
        self._settings = settings
        self._http = http or httpx.Client(base_url=settings.api_url, timeout=60)
        self._http.params = self._http.params.set("workspace_id", settings.workspace_id)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self._http.close()

    def login(self) -> None:
        if api_key := self._settings.api_key:
            self._http.headers["Authorization"] = f"Bearer {api_key}"
            return
        response = self._http.post(
            "/auth/login",
            data={
                "username": self._settings.email,
                "password": self._settings.password,
            },
        )
        response.raise_for_status()

    def iter_cases(self) -> Iterator[SeededCase]:
        cursor: str | None = None
        while True:
            params = {
                "limit": str(PAGE_SIZE),
                "payload_paths": orjson.dumps([list(SEED_UID_PATH)]).decode(),
            }
            if cursor:
                params["cursor"] = cursor
            response = self._http.get("/cases", params=params)
            response.raise_for_status()
            page = CasePage.model_validate_json(response.content)
            yield from page.items
            cursor = page.next_cursor
            if not cursor:
                return

    def seeded_cases(self) -> dict[str, SeededCase]:
        """Map seed key to the oldest case carrying it."""
        seeded: dict[str, SeededCase] = {}
        for case in self.iter_cases():
            if key := case.seed_key:
                seeded[key] = case
        return seeded

    def disable_past_case_search(self) -> None:
        """Stop the triage agent searching past cases in this workspace.

        Eval cases are triaged side by side, so one case's answer would
        otherwise leak into another's investigation.
        """
        response = self._http.patch(
            "/case-triage/settings", json={"search_past_cases": False}
        )
        response.raise_for_status()

    def disable_hypothesis_card_search(self) -> None:
        """Stop the triage agent searching hypothesis cards in this workspace."""
        response = self._http.patch(
            "/case-triage/settings", json={"search_hypothesis_cards": False}
        )
        response.raise_for_status()

    def create_hypothesis_cards(self, cards: list[dict[str, Any]]) -> int:
        """Create workspace cards that are not there yet. Returns how many.

        ``cards`` are JSON forms of ``HypothesisCardCreate``; a 409 means the
        slug already exists.
        """
        created = 0
        for card in cards:
            response = self._http.post("/hypothesis-cards", json=card)
            if response.status_code == httpx.codes.CONFLICT:
                continue
            response.raise_for_status()
            created += 1
        return created

    def create_case(self, body: dict[str, Any]) -> None:
        """Create a case; the body is the JSON form of ``CaseCreate``."""
        response = self._http.post("/cases", json=body)
        response.raise_for_status()

    def get_triage(self, case_id: str) -> CaseTriageRead | None:
        response = self._http.get(f"/cases/{case_id}/triage")
        if response.status_code == httpx.codes.NOT_FOUND:
            return None
        response.raise_for_status()
        # The endpoint answers 200 with null for a case that was never queued.
        return _TRIAGE_ADAPTER.validate_json(response.content)
