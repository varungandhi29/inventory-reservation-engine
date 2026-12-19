"""Thread-safe internationalization helper supporting English, Hindi, and Gujarati."""

from __future__ import annotations

import json
import re
from importlib import resources
from pathlib import Path
from typing import Any, Mapping

SUPPORTED_LOCALES: tuple[str, ...] = ("en", "hi", "gu")
DEFAULT_LOCALE: str = "en"
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def extract_placeholders(template: str) -> frozenset[str]:
    """Return the set of named placeholders inside a message template."""
    return frozenset(_PLACEHOLDER_RE.findall(template))


class Localizer:
    """Loads JSON message catalogs and formats localized messages with BCP-47 fallback."""

    def __init__(
        self,
        locales_dir: Path | None = None,
        *,
        supported_locales: tuple[str, ...] = SUPPORTED_LOCALES,
        default_locale: str = DEFAULT_LOCALE,
    ) -> None:
        if default_locale not in supported_locales:
            raise ValueError(f"default_locale '{default_locale}' must be in supported_locales")
        self.supported_locales = supported_locales
        self.default_locale = default_locale
        self._catalogs: dict[str, dict[str, str]] = {}

        for locale in supported_locales:
            if locales_dir is not None:
                path = locales_dir / f"{locale}.json"
                raw_text = path.read_text(encoding="utf-8")
            else:
                raw_text = (
                    resources.files("reservation_engine.locales")
                    .joinpath(f"{locale}.json")
                    .read_text(encoding="utf-8")
                )
            data = json.loads(raw_text)
            if not isinstance(data, dict):
                raise ValueError(f"Locale catalog '{locale}' must be a JSON object")
            self._catalogs[locale] = {str(k): str(v) for k, v in data.items()}

    def catalog(self, locale: str) -> Mapping[str, str]:
        """Return the raw catalog dictionary for an exact supported locale."""
        resolved = self.negotiate_locale(locale)
        return dict(self._catalogs[resolved])

    def negotiate_locale(self, candidate: str | None) -> str:
        """Resolve a BCP-47 tag or HTTP Accept-Language header to a supported locale."""
        if not candidate or not candidate.strip():
            return self.default_locale

        weighted: list[tuple[float, int, str]] = []
        for index, part in enumerate(candidate.split(",")):
            token = part.strip()
            if not token:
                continue
            pieces = token.split(";")
            tag = pieces[0].strip().lower().replace("_", "-")
            quality = 1.0
            for param in pieces[1:]:
                p = param.strip().lower()
                if p.startswith("q="):
                    try:
                        quality = float(p[2:])
                    except ValueError:
                        quality = 0.0
            if quality <= 0.0:
                continue
            weighted.append((quality, -index, tag))

        weighted.sort(reverse=True)
        for _, _, tag in weighted:
            if tag in self._catalogs:
                return tag
            base = tag.split("-", 1)[0]
            if base in self._catalogs:
                return base
        return self.default_locale

    def is_explicitly_supported(self, locale: str) -> bool:
        """Return True if the exact tag or its primary subtag maps to a catalog."""
        if not locale or not locale.strip():
            return False
        tag = locale.strip().lower().replace("_", "-")
        if tag in self._catalogs:
            return True
        base = tag.split("-", 1)[0]
        return base in self._catalogs

    def translate(
        self,
        key: str,
        locale: str | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> str:
        """Translate a message key into the requested locale with fallback to default."""
        resolved = self.negotiate_locale(locale)
        template = self._catalogs.get(resolved, {}).get(key)
        if template is None:
            template = self._catalogs[self.default_locale].get(key)
        if template is None:
            # Missing key falls back to the key identifier itself (never a hard-coded English sentence).
            return key

        if not params:
            return template

        rendered_params: dict[str, Any] = {}
        for name, value in params.items():
            # Allow nested message keys such as status_key / reason_key to translate automatically.
            if name.endswith("_key") and isinstance(value, str):
                rendered_params[name[:-4] + "_text"] = self.translate(value, locale=resolved)
            elif name in ("current_status", "target_status") and isinstance(value, str):
                status_key = f"status.{value.lower()}"
                rendered_params[name] = self.translate(status_key, locale=resolved)
            else:
                rendered_params[name] = value

        class _SafeDict(dict[str, Any]):
            def __missing__(self, missing_key: str) -> str:
                return "{" + missing_key + "}"

        return template.format_map(_SafeDict(rendered_params))

    def list_keys(self, locale: str | None = None) -> frozenset[str]:
        """Return all message keys defined for the given (or default) locale."""
        resolved = self.negotiate_locale(locale)
        return frozenset(self._catalogs[resolved].keys())


_DEFAULT_LOCALIZER: Localizer | None = None


def get_default_localizer() -> Localizer:
    """Return a lazily initialized process-wide default Localizer."""
    global _DEFAULT_LOCALIZER
    if _DEFAULT_LOCALIZER is None:
        _DEFAULT_LOCALIZER = Localizer()
    return _DEFAULT_LOCALIZER
