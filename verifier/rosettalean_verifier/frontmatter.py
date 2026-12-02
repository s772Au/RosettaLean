"""Read and write the YAML frontmatter of paired Markdown artifacts.

PyYAML is used when available. A small, deterministic fallback parser is kept
for constrained environments (bare CI images, offline worker installs) so that
pair conformance never silently degrades to "no frontmatter found". The writer
always emits its own canonical form: sorted-key-independent, two-space
indentation, JSON-style quoting where necessary, with a trailing newline. That
makes `run -> regenerate -> diff` stable, which CI relies on.
"""

from __future__ import annotations

import datetime as _datetime
import json
import re
from dataclasses import dataclass, field
from typing import Any

try:  # pragma: no cover - exercised implicitly by both branches
    import yaml  # type: ignore

    HAVE_PYYAML = True
except Exception:  # noqa: BLE001 - PyYAML is optional
    yaml = None  # type: ignore
    HAVE_PYYAML = False


DELIMITER = "---"


class FrontmatterError(ValueError):
    """Raised when a Markdown file has malformed frontmatter."""


@dataclass
class ParsedFrontmatter:
    mapping: dict[str, Any]
    body: str
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def split_frontmatter(text: str) -> tuple[str, str]:
    """Return (frontmatter_yaml_text, body). Raises when delimiters are missing."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.startswith(DELIMITER + "\n"):
        raise FrontmatterError("file must start with a '---' YAML delimiter line")
    rest = normalized[len(DELIMITER):]
    # Find the closing delimiter: a line consisting only of '---'.
    match = re.search(r"\n---\s*\n", rest)
    if not match:
        if rest.rstrip("\n").endswith("---"):
            close_start = rest.rfind("\n---")
            return rest[:close_start], ""
        raise FrontmatterError("frontmatter is missing its closing '---' delimiter line")
    close_start = match.start()
    body = rest[match.end():]
    return rest[:close_start], body


def _parse_scalar(token: str) -> Any:
    token = token.strip()
    if token == "" or token == "~" or token.lower() == "null":
        return None
    if token.startswith('"') and token.endswith('"') and len(token) >= 2:
        try:
            return json.loads(token)
        except json.JSONDecodeError:
            return token[1:-1]
    if token.startswith("'") and token.endswith("'") and len(token) >= 2:
        return token[1:-1].replace("''", "'")
    lower = token.lower()
    if lower in ("true", "yes", "on"):
        return True
    if lower in ("false", "no", "off"):
        return False
    if token.startswith("[") and token.endswith("]"):
        inner = token[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in _split_flow(inner)]
    if token.startswith("{") and token.endswith("}"):
        inner = token[1:-1].strip()
        if not inner:
            return {}
        out: dict[str, Any] = {}
        for part in _split_flow(inner):
            key, sep, value = part.partition(":")
            if not sep:
                raise FrontmatterError(f"invalid flow mapping entry {part!r}")
            out[key.strip()] = _parse_scalar(value)
        return out
    try:
        if re.fullmatch(r"-?(?:0|[1-9]\d*)", token):
            return int(token)
        if re.fullmatch(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?", token):
            return float(token)
    except ValueError:  # pragma: no cover - defensive
        pass
    return token


def _looks_like_map_item(text: str) -> bool:
    """True when a sequence item starts an inline mapping ('key: value')."""
    if text.startswith(("-", "http://", "https://")):
        return False
    key, sep, _ = text.partition(":")
    if not sep:
        return False
    key = key.strip()
    if not key or key[0] in "[{'#\"":
        return False
    return True


def _split_flow(inner: str) -> list[str]:
    """Split a flow-style list/object body on commas that are not nested."""
    parts: list[str] = []
    depth = 0
    current = ""
    in_quote: str | None = None
    for ch in inner:
        if in_quote:
            current += ch
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ('\"', "'"):
            in_quote = ch
            current += ch
            continue
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(current)
            current = ""
        else:
            current += ch
    if current.strip():
        parts.append(current)
    return parts


class _MiniYamlParser:
    """Indentation-sensitive parser for the YAML subset used in frontmatter."""

    def __init__(self, text: str) -> None:
        self.raw_lines = text.split("\n")
        self.pos = 0

    def _next_meaningful(self) -> tuple[int, str] | None:
        while self.pos < len(self.raw_lines):
            line = self.raw_lines[self.pos]
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                self.pos += 1
                continue
            indent = len(line) - len(line.lstrip(" "))
            if line.lstrip(" ").startswith("\t"):
                raise FrontmatterError("tabs are not allowed for YAML indentation")
            return indent, line.strip()
        return None

    def parse(self) -> Any:
        first = self._next_meaningful()
        if first is None:
            return {}
        indent, _ = first
        value = self._parse_block(indent)
        remaining = self._next_meaningful()
        if remaining is not None:
            raise FrontmatterError(f"unexpected content at line ~{self.pos + 1}: {remaining[1]!r}")
        return value

    def _parse_block(self, indent: int) -> Any:
        peek = self._next_meaningful()
        if peek is None:
            return None
        peek_indent, content = peek
        if peek_indent != indent:
            raise FrontmatterError(f"bad indentation near line {self.pos + 1}")
        if content.startswith("- "):
            return self._parse_sequence(indent)
        if content.startswith("-") and content.strip() == "-":
            return self._parse_sequence(indent)
        return self._parse_mapping(indent)

    def _parse_mapping(self, indent: int) -> dict[str, Any]:
        out: dict[str, Any] = {}
        while True:
            peek = self._next_meaningful()
            if peek is None:
                break
            line_indent, content = peek
            if line_indent != indent:
                break
            if content.startswith("- "):
                break
            key_part, sep, value_part = content.partition(":")
            if not sep:
                raise FrontmatterError(f"expected 'key: value' near line {self.pos + 1}: {content!r}")
            key_raw = key_part.strip()
            if key_raw.startswith(('"', "'")):
                key = str(_parse_scalar(key_raw))
            else:
                key = key_raw
            self.pos += 1
            if value_part.strip() == "":
                nxt = self._next_meaningful()
                if nxt is None:
                    out[key] = None
                    break
                nxt_indent, nxt_content = nxt
                if nxt_indent > indent:
                    out[key] = self._parse_block(nxt_indent)
                elif nxt_indent == indent and (nxt_content.startswith("- ") or nxt_content == "-"):
                    out[key] = self._parse_sequence(indent)
                else:
                    out[key] = None
            else:
                out[key] = _parse_scalar(value_part)
        return out

    def _parse_sequence(self, indent: int) -> list[Any]:
        out: list[Any] = []
        while True:
            peek = self._next_meaningful()
            if peek is None:
                break
            line_indent, content = peek
            if line_indent != indent:
                break
            if not (content.startswith("- ") or content == "-"):
                break
            item_text = content[1:].strip()
            self.pos += 1
            if item_text == "":
                nxt = self._next_meaningful()
                if nxt is not None and nxt[0] > indent:
                    out.append(self._parse_block(nxt[0]))
                else:
                    out.append(None)
                continue
            # 'key: value' inline start of a mapping item
            if _looks_like_map_item(item_text):
                sub_indent = indent + 2
                synthetic = " " * sub_indent + item_text
                # parse the inline first key, then the continuation lines
                self.raw_lines.insert(self.pos, synthetic)
                mapping = self._parse_mapping(sub_indent)
                out.append(mapping)
                continue
            out.append(_parse_scalar(item_text))
        return out


def parse_yaml(text: str) -> Any:
    if HAVE_PYYAML:
        try:
            return yaml.safe_load(text)  # type: ignore[union-attr]
        except Exception as exc:  # noqa: BLE001 - convert to our exception type
            raise FrontmatterError(f"invalid YAML: {exc}") from exc
    try:
        return _MiniYamlParser(text).parse()
    except FrontmatterError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise FrontmatterError(f"invalid YAML (fallback parser): {exc}") from exc


def parse_frontmatter_text(text: str) -> ParsedFrontmatter:
    """Parse a Markdown document's frontmatter without raising on schema issues."""
    errors: list[str] = []
    try:
        raw, body = split_frontmatter(text)
    except FrontmatterError as exc:
        return ParsedFrontmatter({}, text, [str(exc)])
    try:
        data = parse_yaml(raw)
    except FrontmatterError as exc:
        return ParsedFrontmatter({}, body, [str(exc)])
    if data is None:
        data = {}
    if not isinstance(data, dict):
        errors.append(f"frontmatter must be a YAML mapping, got {type(data).__name__}")
        return ParsedFrontmatter({}, body, errors)
    return ParsedFrontmatter(
        {str(key): _normalize_yaml_scalars(value) for key, value in data.items()}, body, errors
    )


def _normalize_yaml_scalars(value: Any) -> Any:
    """YAML resolves ISO timestamps to datetime objects; the schema expects strings."""
    if isinstance(value, (_datetime.datetime, _datetime.date)):
        if isinstance(value, _datetime.datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=_datetime.timezone.utc)
            return value.astimezone(_datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _normalize_yaml_scalars(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize_yaml_scalars(item) for item in value]
    return value


def _needs_quotes(value: str) -> bool:
    if value == "":
        return True
    if value.strip() != value:
        return True
    if value.lower() in ("true", "false", "yes", "no", "null", "on", "off", "~"):
        return True
    if value[0] in "-?:,[]{}#&*!|>'\"%@`":
        return True
    if re.fullmatch(r"-?(?:0|[1-9]\d*)(?:\.\d+)?", value):
        return True
    if re.fullmatch(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?", value) and any(c.isdigit() for c in value):
        return True
    if ": " in value or " #" in value or value.endswith(":"):
        return True
    if "\n" in value or "\t" in value:
        return True
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)", value):
        return True
    return False


def _scalar_to_yaml(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value) if isinstance(value, float) else str(value)
    text = str(value)
    if _needs_quotes(text):
        return json.dumps(text, ensure_ascii=False)
    return text


def dump_frontmatter(mapping: dict[str, Any]) -> str:
    """Render a canonical frontmatter block including the `---` delimiters."""
    lines: list[str] = [DELIMITER]
    _dump_mapping(mapping, 0, lines)
    lines.append(DELIMITER)
    return "\n".join(lines) + "\n"


def _dump_mapping(mapping: dict[str, Any], indent: int, lines: list[str]) -> None:
    pad = " " * indent
    for key, value in mapping.items():
        if isinstance(value, dict):
            lines.append(f"{pad}{key}:")
            _dump_mapping(value, indent + 2, lines)
        elif isinstance(value, (list, tuple)):
            if not value:
                lines.append(f"{pad}{key}: []")
                continue
            lines.append(f"{pad}{key}:")
            _dump_sequence(list(value), indent + 2, lines)
        else:
            lines.append(f"{pad}{key}: {_scalar_to_yaml(value)}")


def _dump_sequence(items: list[Any], indent: int, lines: list[str]) -> None:
    pad = " " * indent
    for item in items:
        if isinstance(item, dict):
            if not item:
                lines.append(f"{pad}- {{}}")
                continue
            first_key = next(iter(item))
            first_value = item[first_key]
            if isinstance(first_value, (dict, list)):
                lines.append(f"{pad}- {first_key}:")
                if isinstance(first_value, dict):
                    _dump_mapping(first_value, indent + 4, lines)
                else:
                    _dump_sequence(list(first_value), indent + 4, lines)
            else:
                lines.append(f"{pad}- {first_key}: {_scalar_to_yaml(first_value)}")
            rest = {k: v for k, v in item.items() if k != first_key}
            if rest:
                _dump_mapping(rest, indent + 2, lines)
        elif isinstance(item, (list, tuple)):
            lines.append(f"{pad}-")
            _dump_sequence(list(item), indent + 2, lines)
        else:
            lines.append(f"{pad}- {_scalar_to_yaml(item)}")


def render_document(frontmatter: dict[str, Any], body: str) -> str:
    """Compose a complete paired `.md` document."""
    body = body.lstrip("\n")
    return dump_frontmatter(frontmatter) + "\n" + body.rstrip("\n") + "\n"
