"""Per-brand configuration (G2): tone, allowed actions, reply languages.

Loaded once at startup from YAML (`yaml.safe_load` only). A brand that is not listed gets the defaults, and
a listed brand overrides only the fields it names. A bad file fails startup loudly: silently ignoring a
brand's "no prepaid" rule would be worse than not starting.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from .templates import LANGS

log = logging.getLogger(__name__)

Action = Literal["reattempt", "address", "prepaid", "rto"]
Lang = Literal["en", "hinglish", "hi", "ta"]
ALL_ACTIONS: tuple[Action, ...] = ("reattempt", "address", "prepaid", "rto")


class BrandConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tone: Literal["friendly", "formal"] = "friendly"
    allowed_actions: frozenset[Action] = Field(default=frozenset(ALL_ACTIONS), min_length=1)
    languages: tuple[Lang, ...] = Field(default=tuple(LANGS), min_length=1)

    def allows(self, action: str) -> bool:
        return action in self.allowed_actions

    def reply_language(self, lang: str) -> str:
        """The language we may reply in: the customer's if the brand allows it, else English, else the brand's first."""
        if lang in self.languages:
            return lang
        return "en" if "en" in self.languages else self.languages[0]


class BrandRegistry:
    def __init__(self, default: BrandConfig | None = None, brands: dict[str, BrandConfig] | None = None) -> None:
        self._default = default or BrandConfig()
        self._brands = {name.casefold(): cfg for name, cfg in (brands or {}).items()}

    @classmethod
    def defaults(cls) -> "BrandRegistry":
        return cls()

    def for_brand(self, name: str | None) -> BrandConfig:
        return self._brands.get((name or "").casefold(), self._default)

    def __len__(self) -> int:
        return len(self._brands)


def load_brands(path: str | Path) -> BrandRegistry:
    """Parse and validate the brand file. Raises on any problem (unknown key, bad tone, empty language list)."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict) or set(raw) - {"default", "brands"}:
        raise ValueError("brands file may only contain 'default' and 'brands'")
    base = raw.get("default") or {}
    overrides = raw.get("brands") or {}
    if not isinstance(base, dict) or not isinstance(overrides, dict):
        raise ValueError("'default' and 'brands' must be mappings")
    default = BrandConfig(**base)
    brands: dict[str, BrandConfig] = {}
    seen: set[str] = set()
    for name, fields in overrides.items():
        if not isinstance(fields, dict) and fields is not None:
            raise ValueError(f"brand {name!r} must be a mapping")
        folded = str(name).casefold()
        if folded in seen:  # lookups are case-insensitive, so "A" and "a" would silently shadow each other
            raise ValueError(f"brand {name!r} is listed twice")
        seen.add(folded)
        brands[str(name)] = BrandConfig(**{**base, **(fields or {})})
    return BrandRegistry(default, brands)


def load_brands_or_defaults(path: str | Path) -> BrandRegistry:
    """Missing file means defaults for every brand (a deliberate choice, logged); a broken file raises."""
    if not Path(path).exists():
        log.warning("brand config not found; using defaults for every brand", extra={"path": str(path)})
        return BrandRegistry.defaults()
    registry = load_brands(path)
    log.info("brand config loaded", extra={"brands": len(registry)})
    return registry
