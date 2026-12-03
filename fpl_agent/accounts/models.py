"""Request bodies and stored settings. Every field is typed and bounded, and
unknown fields are rejected, so nothing unchecked reaches the store."""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

CHIP_NAMES = ("wildcard", "freehit", "bboost", "3xc")
ChipName = Literal["wildcard", "freehit", "bboost", "3xc"]
Gameweek = Annotated[int, Field(ge=1, le=38)]
PlayerId = Annotated[int, Field(ge=1, le=10_000)]
FplId = Annotated[int, Field(ge=1, le=1_000_000_000)]

MAX_TEAMS_PER_ACCOUNT = 10
PASSWORD_MIN, PASSWORD_MAX = 10, 128
# Deliberately loose: one @, something either side, a dot in the domain. We
# never send mail, so the address is really a username that looks like one.
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]+$")


def normalise_email(value: str) -> str:
    return value.strip().lower()


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_max_length=512)


class Credentials(_Strict):
    email: str = Field(max_length=254)
    password: str = Field(max_length=PASSWORD_MAX)

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        v = normalise_email(v)
        if not _EMAIL.match(v):
            raise ValueError("Enter an email address.")
        return v


class SignUp(Credentials):
    password: str = Field(min_length=PASSWORD_MIN, max_length=PASSWORD_MAX)

    @model_validator(mode="after")
    def _not_email(self) -> SignUp:
        if self.password.strip().lower() == self.email:
            raise ValueError("Choose a password that isn't your email address.")
        return self


class PasswordChange(_Strict):
    current_password: str = Field(max_length=PASSWORD_MAX)
    new_password: str = Field(min_length=PASSWORD_MIN, max_length=PASSWORD_MAX)


class PasswordConfirm(_Strict):
    password: str = Field(max_length=PASSWORD_MAX)


def check_pins(pins: dict[str, int]) -> dict[str, int]:
    """At most one chip per gameweek."""
    weeks = list(pins.values())
    if len(weeks) != len(set(weeks)):
        raise ValueError("Only one chip can be pinned to each gameweek.")
    return pins


class TeamSettings(_Strict):
    """The web app's ``TeamSettings`` (web/lib/settings.ts), same field names."""
    horizon: int = Field(6, ge=1, le=8)
    chip: Literal["none", "wildcard", "freehit"] = "none"
    freeTransfers: int | None = Field(None, ge=0, le=5)
    bank: float | None = Field(None, ge=0, le=100)
    ftValue: float = Field(1.0, ge=0, le=3)
    benchWeight: float = Field(0.1, ge=0, le=0.5)
    consistency: float = Field(0.5, ge=0, le=2)
    chase: float = Field(0.0, ge=-0.1, le=0.1)
    locked: list[PlayerId] = Field(default_factory=list, max_length=15)
    banned: list[PlayerId] = Field(default_factory=list, max_length=100)
    league: FplId | None = None
    rival: FplId | None = None
    chipPins: dict[ChipName, Gameweek] = Field(default_factory=dict, max_length=len(CHIP_NAMES))

    @field_validator("locked", "banned")
    @classmethod
    def _dedupe(cls, v: list[int]) -> list[int]:
        return list(dict.fromkeys(v))

    @field_validator("chipPins")
    @classmethod
    def _pins(cls, v: dict[str, int]) -> dict[str, int]:
        return check_pins(v)

    @model_validator(mode="after")
    def _lock_or_ban(self) -> TeamSettings:
        if set(self.locked) & set(self.banned):
            raise ValueError("A player can't be both locked and banned.")
        return self


class TeamSettingsBody(_Strict):
    settings: TeamSettings


def parse_pins(text: str | None) -> dict[str, int]:
    """``"bboost:24,3xc:30"`` → ``{"bboost": 24, "3xc": 30}``. Raises ValueError."""
    if not text:
        return {}
    pins: dict[str, int] = {}
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        name, sep, gw = part.partition(":")
        if not sep or name not in CHIP_NAMES or not gw.isdigit() or not 1 <= int(gw) <= 38:
            raise ValueError("Pins look like bboost:24,3xc:30 (chip:gameweek).")
        if name in pins:
            raise ValueError(f"{name} is pinned twice.")
        pins[name] = int(gw)
    return check_pins(pins)
