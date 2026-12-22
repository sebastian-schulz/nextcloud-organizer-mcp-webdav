"""Minimal, round-trip-safe vCard model (RFC 6350 / RFC 2426).

Design rule (CardDAV working doc, phase 12): *reads first, never rebuilds* -
a card that is only read must come back byte-identical, and an update may
only touch the properties the caller named. So parsing keeps every original
physical line; :meth:`VCard.serialize` re-emits untouched lines verbatim and
only (re-)folds lines that were actually added or changed.

Only what the contacts module needs is implemented: unfolding/folding,
property access, escaping, structured/multi-value helpers for the writable
field set, group detection (KIND:group / X-ADDRESSBOOKSERVER-KIND) and a
field-dict applier. Anything the parser does not understand is preserved,
never dropped - that is the whole point.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from .errors import InvalidContactDataError

CRLF = "\r\n"

#: Properties whose value is a ';'-separated structured list (N, ADR, ORG).
_STRUCTURED = {"N", "ADR", "ORG"}
#: Properties whose value is a ','-separated multi-value list (vCard 3.0/4.0).
_MULTI = {"CATEGORIES", "NICKNAME"}

#: Tool-level field names understood by :func:`apply_fields` / :func:`build_vcard`.
#: Keys starting with "x-" are passed through as raw X- properties.
KNOWN_FIELDS = {
    "fn",
    "n",
    "nickname",
    "emails",
    "tels",
    "org",
    "title",
    "urls",
    "adr",
    "categories",
    "note",
    "bday",
    "rev",
}


def escape_text(value: str) -> str:
    """Escape a vCard text value (backslash, newline, comma, semicolon)."""
    return (
        value.replace("\\", "\\\\")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
        .replace(",", "\\,")
        .replace(";", "\\;")
    )


_UNESCAPE_RE = re.compile(r"\\(.)", re.DOTALL)


def unescape_text(value: str) -> str:
    """Reverse of :func:`escape_text` (\\n / \\N become a newline)."""

    def repl(match: re.Match[str]) -> str:
        ch = match.group(1)
        return "\n" if ch in ("n", "N") else ch

    return _UNESCAPE_RE.sub(repl, value)


def split_unescaped(value: str, separator: str) -> list[str]:
    """Split a raw (still escaped) value on `separator`, honouring backslash
    escapes, then unescape each part."""
    parts: list[str] = []
    current: list[str] = []
    escaped = False
    for ch in value:
        if escaped:
            current.append("\\" + ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == separator:
            parts.append(unescape_text("".join(current)))
            current = []
        else:
            current.append(ch)
    if escaped:
        current.append("\\")
    parts.append(unescape_text("".join(current)))
    return parts


def fold_line(line: str) -> list[str]:
    """Fold one logical content line at 75 octets (RFC 6350 §3.2).

    Continuation lines start with a single space; folding never splits a
    multi-byte UTF-8 character.
    """
    if len(line.encode("utf-8")) <= 75:
        return [line]
    out: list[str] = []
    current = ""
    limit = 75
    for ch in line:
        if len((current + ch).encode("utf-8")) > limit:
            out.append(current)
            current = " " + ch
            limit = 75  # the leading space counts toward the 75
        else:
            current += ch
    out.append(current)
    return out


def _split_head_value(logical: str) -> tuple[str, str]:
    """Split a logical line into head (name+params) and raw value at the first
    ':' that is not inside a quoted parameter value."""
    in_quotes = False
    for idx, ch in enumerate(logical):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ":" and not in_quotes:
            return logical[:idx], logical[idx + 1 :]
    raise InvalidContactDataError(f"vCard line has no ':' separator: {logical[:60]!r}")


def _split_params(head: str) -> tuple[str, str, str]:
    """Split a head into (group, name, params_raw).

    `group` is the vCard group prefix ("item1" in "item1.EMAIL:..."), "" if
    absent. `params_raw` keeps everything between the property name and the
    value colon verbatim (including quotes) so untouched lines round-trip.
    """
    in_quotes = False
    split_at = -1
    for idx, ch in enumerate(head):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ";" and not in_quotes:
            split_at = idx
            break
    if split_at == -1:
        token = head
        params_raw = ""
    else:
        token = head[:split_at]
        params_raw = head[split_at:]
    if "." in token:
        group, _, name = token.partition(".")
    else:
        group, name = "", token
    return group, name.upper(), params_raw


def parse_params(params_raw: str) -> dict[str, list[str]]:
    """Parse a raw parameter string into {NAME: [values]} (unquoted)."""
    params: dict[str, list[str]] = {}
    if not params_raw:
        return params
    current = ""
    in_quotes = False
    chunks: list[str] = []
    for ch in params_raw:
        if ch == '"':
            in_quotes = not in_quotes
            current += ch
        elif ch == ";" and not in_quotes:
            chunks.append(current)
            current = ""
        else:
            current += ch
    chunks.append(current)
    for chunk in chunks:
        if not chunk:
            continue
        key, sep, raw_val = chunk.partition("=")
        values: list[str] = []
        if sep:
            val_current = ""
            in_q = False
            val_chunks: list[str] = []
            for ch in raw_val:
                if ch == '"':
                    in_q = not in_q
                elif ch == "," and not in_q:
                    val_chunks.append(val_current)
                    val_current = ""
                    continue
                val_current += ch
            val_chunks.append(val_current)
            values = [v.strip('"') for v in val_chunks]
        else:
            values = [""]
        params[key.upper()] = values
    return params


class VCardProperty:
    """One logical vCard property.

    `physical` holds the original physical (possibly folded) lines; while the
    property is untouched, serialize() re-emits exactly those. `dirty` marks
    added/changed properties, which are re-rendered and re-folded.
    """

    __slots__ = ("group", "name", "params_raw", "value", "physical", "dirty")

    def __init__(
        self,
        group: str,
        name: str,
        params_raw: str,
        value: str,
        physical: list[str] | None,
    ) -> None:
        self.group = group
        self.name = name
        self.params_raw = params_raw
        self.value = value  # raw (still escaped) value of the logical line
        self.physical = physical
        self.dirty = physical is None

    def render(self) -> str:
        """Render the logical content line (unfolded) from the current parts."""
        token = f"{self.group}.{self.name}" if self.group else self.name
        return f"{token}{self.params_raw}:{self.value}"

    @property
    def params(self) -> dict[str, list[str]]:
        return parse_params(self.params_raw)

    def unescaped(self) -> str:
        return unescape_text(self.value)


class VCard:
    """A parsed vCard: an ordered list of properties, BEGIN/END included."""

    def __init__(self, props: list[VCardProperty]) -> None:
        self.props = props

    @classmethod
    def parse(cls, text: str) -> VCard:
        """Parse vCard text (CRLF or LF, folded or not) into a VCard."""
        physical = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        logical: list[list[Any]] = []  # [logical line, physical lines]
        for line in physical:
            if line[:1] in (" ", "\t") and logical:
                logical[-1][0] += line[1:]
                logical[-1][1].append(line)
            else:
                logical.append([line, [line]])
        logical = [entry for entry in logical if entry[0] != ""]
        if not logical:
            raise InvalidContactDataError("vCard is empty.")
        first_head, first_value = _split_head_value(logical[0][0])
        if first_head.upper() != "BEGIN" or first_value.strip().upper() != "VCARD":
            raise InvalidContactDataError("Not a vCard: does not start with BEGIN:VCARD.")
        last_head, last_value = _split_head_value(logical[-1][0])
        if last_head.upper() != "END" or last_value.strip().upper() != "VCARD":
            raise InvalidContactDataError("Not a vCard: does not end with END:VCARD.")
        props: list[VCardProperty] = []
        for logical_line, physical_lines in logical:
            head, value = _split_head_value(logical_line)
            group, name, params_raw = _split_params(head)
            props.append(VCardProperty(group, name, params_raw, value, physical_lines))
        return cls(props)

    def get_all(self, name: str) -> list[VCardProperty]:
        name = name.upper()
        return [p for p in self.props if p.name == name]

    def values(self, name: str) -> list[str]:
        """Raw (still escaped) values of all properties with this name."""
        return [p.value for p in self.get_all(name)]

    def unescaped_values(self, name: str) -> list[str]:
        return [p.unescaped() for p in self.get_all(name)]

    @property
    def uid(self) -> str | None:
        vals = self.unescaped_values("UID")
        return vals[0] if vals else None

    @property
    def fn(self) -> str | None:
        vals = self.unescaped_values("FN")
        return vals[0] if vals else None

    def is_group(self) -> bool:
        """True for contact-group cards (KIND:group / X-ADDRESSBOOKSERVER-KIND:group).

        Nextcloud/Apple store groups as X-ADDRESSBOOKSERVER-KIND (vCard 3),
        vCard 4 uses KIND:group. These cards are read-only for this module.
        """
        for name in ("KIND", "X-ADDRESSBOOKSERVER-KIND"):
            for value in self.unescaped_values(name):
                if value.strip().lower() == "group":
                    return True
        return False

    def _insert_index(self) -> int:
        """Index before END:VCARD (new properties go there)."""
        for idx in range(len(self.props) - 1, -1, -1):
            if self.props[idx].name == "END":
                return idx
        return len(self.props)

    def set(self, name: str, raw_value: str, params_raw: str | None = None) -> None:
        """Replace all properties named `name` with a single new one.

        `raw_value` is the already-escaped value. When replacing existing
        properties, the group prefix and (unless `params_raw` is given) the
        parameters of the first existing property are kept.
        """
        name = name.upper()
        existing = self.get_all(name)
        group = existing[0].group if existing else ""
        if params_raw is None and existing:
            params_raw = existing[0].params_raw
        elif params_raw is None:
            params_raw = ""
        new = VCardProperty(group, name, params_raw, raw_value, None)
        kept = [p for p in self.props if p.name != name]
        end = next(
            (i for i in range(len(kept) - 1, -1, -1) if kept[i].name == "END"),
            len(kept),
        )
        kept.insert(end, new)
        self.props = kept

    def add(self, name: str, raw_value: str, params_raw: str = "", group: str = "") -> None:
        """Append one new property (keeps existing ones)."""
        prop = VCardProperty(group, name.upper(), params_raw, raw_value, None)
        self.props.insert(self._insert_index(), prop)

    def remove(self, name: str) -> None:
        name = name.upper()
        self.props = [p for p in self.props if p.name != name]

    def serialize(self) -> str:
        """Serialize back to text with CRLF line endings.

        Untouched properties are emitted as their original physical lines
        (byte-identical); new/changed ones are re-folded at 75 octets.
        """
        out: list[str] = []
        for prop in self.props:
            if prop.dirty or prop.physical is None:
                out.extend(fold_line(prop.render()))
            else:
                out.extend(prop.physical)
        return CRLF.join(out) + CRLF

    def to_fields(self) -> dict[str, Any]:
        """All properties as a {lower-name: [values]} dict (unescaped).

        Structured (N, ADR, ORG) and multi-value (CATEGORIES, NICKNAME)
        properties are split into component lists. Parameters are exposed
        separately in "property_params" so callers can see TYPE= etc.
        """
        fields: dict[str, Any] = {}
        params: dict[str, Any] = {}
        for prop in self.props:
            if prop.name in ("BEGIN", "END"):
                continue
            key = prop.name.lower()
            if prop.name in _STRUCTURED:
                fields.setdefault(key, []).append(split_unescaped(prop.value, ";"))
            elif prop.name in _MULTI:
                fields.setdefault(key, []).append(split_unescaped(prop.value, ","))
            else:
                fields.setdefault(key, []).append(prop.unescaped())
            if prop.params_raw:
                params.setdefault(key, []).append(prop.params)
        result: dict[str, Any] = {"fields": fields}
        if params:
            result["property_params"] = params
        return result


def _raw_structured(components: list[str]) -> str:
    return ";".join(escape_text(c) for c in components)


def apply_fields(card: VCard, fields: dict[str, Any]) -> list[str]:
    """Apply a tool-level field dict to a card, in place. Returns the names of
    the properties that were changed.

    Semantics: a field REPLACES the whole property set of its name (e.g.
    "emails" replaces all EMAIL lines), a value of None or an empty list
    REMOVES the property set, and every property not named in `fields` is
    left byte-identical. "uid" is rejected - UIDs are immutable (changing one
    breaks the DAVx5 mapping).
    """
    # tool-level field key -> vCard property name
    prop_names = {
        "fn": "FN",
        "n": "N",
        "nickname": "NICKNAME",
        "emails": "EMAIL",
        "tels": "TEL",
        "org": "ORG",
        "title": "TITLE",
        "urls": "URL",
        "adr": "ADR",
        "categories": "CATEGORIES",
        "note": "NOTE",
        "bday": "BDAY",
        "rev": "REV",
    }
    changed: list[str] = []
    for key, value in fields.items():
        if key == "uid":
            raise InvalidContactDataError(
                "The UID of a contact cannot be changed (it would break the "
                "DAVx5/Nextcloud mapping)."
            )
        if key in prop_names:
            name = prop_names[key]
        elif key.startswith("x-"):
            name = key.upper()
        else:
            raise InvalidContactDataError(
                f"Unknown contact field: {key!r}. Known fields: "
                f"{', '.join(sorted(KNOWN_FIELDS))} or any 'x-*' property name."
            )
        if value is None or value == [] or value == "":
            card.remove(name)
            changed.append(key)
            continue
        if key == "fn":
            card.set("FN", escape_text(str(value)))
        elif key == "n":
            components = list(value) if isinstance(value, (list, tuple)) else [value]
            components = [str(c) for c in components][:5]
            while len(components) < 5:
                components.append("")
            card.set("N", _raw_structured(components))
        elif key == "nickname":
            values = value if isinstance(value, (list, tuple)) else [value]
            card.set("NICKNAME", ",".join(escape_text(str(v)) for v in values))
        elif key == "emails":
            _set_contact_methods(card, "EMAIL", value, default_type="INTERNET")
        elif key == "tels":
            _set_contact_methods(card, "TEL", value, default_type=None)
        elif key == "org":
            if isinstance(value, (list, tuple)):
                card.set("ORG", _raw_structured([str(c) for c in value]))
            else:
                card.set("ORG", escape_text(str(value)))
        elif key == "title":
            card.set("TITLE", escape_text(str(value)))
        elif key == "urls":
            values = value if isinstance(value, (list, tuple)) else [value]
            card.remove("URL")
            for v in values:
                card.add("URL", escape_text(str(v)))
        elif key == "adr":
            entries = value if isinstance(value, (list, tuple)) else [value]
            card.remove("ADR")
            for entry in entries:
                if isinstance(entry, (list, tuple)):
                    components = [str(c) for c in entry][:7]
                    while len(components) < 7:
                        components.append("")
                    card.add("ADR", _raw_structured(components))
                else:
                    card.add("ADR", escape_text(str(entry)))
        elif key == "categories":
            values = value if isinstance(value, (list, tuple)) else [value]
            card.set("CATEGORIES", ",".join(escape_text(str(v)) for v in values))
        elif key == "note":
            card.set("NOTE", escape_text(str(value)))
        elif key == "bday":
            card.set("BDAY", escape_text(str(value)))
        elif key == "rev":
            card.set("REV", escape_text(str(value)), params_raw=";VALUE=DATE-TIME")
        else:  # x-* property
            card.set(name, escape_text(str(value)))
        changed.append(key)
    return changed


def _set_contact_methods(
    card: VCard, name: str, value: Any, default_type: str | None
) -> None:
    """Set EMAIL/TEL property sets from a list of strings or of
    {"value": ..., "type": ...} dicts."""
    entries = value if isinstance(value, (list, tuple)) else [value]
    card.remove(name)
    for entry in entries:
        if isinstance(entry, dict):
            addr = str(entry.get("value", ""))
            types = entry.get("type") or ([default_type] if default_type else [])
            if isinstance(types, str):
                types = [types]
            params_raw = ";TYPE=" + ",".join(str(t) for t in types) if types else ""
            card.add(name, escape_text(addr), params_raw=params_raw)
        else:
            params_raw = f";TYPE={default_type}" if default_type else ""
            card.add(name, escape_text(str(entry)), params_raw=params_raw)


def build_vcard(fields: dict[str, Any], uid: str, version: str = "3.0") -> VCard:
    """Build a new vCard from a tool-level field dict. `fn` is required;
    UID and REV are set here (REV = now, UTC)."""
    if not isinstance(fields, dict) or not fields:
        raise InvalidContactDataError("create_contact needs a non-empty 'fields' dict.")
    if not str(fields.get("fn", "")).strip():
        raise InvalidContactDataError("create_contact needs at least fields={'fn': ...}.")
    card = VCard.parse(f"BEGIN:VCARD{CRLF}VERSION:{version}{CRLF}END:VCARD{CRLF}")
    card.add("UID", escape_text(uid))
    card.add("REV", datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"), ";VALUE=DATE-TIME")
    apply_fields(card, fields)
    return card


def summary_fields(card: VCard) -> dict[str, Any]:
    """The light field set used by list_contacts/search_contacts."""
    return {
        "uid": card.uid,
        "fn": card.fn,
        "emails": card.unescaped_values("EMAIL"),
        "tels": card.unescaped_values("TEL"),
        "org": card.unescaped_values("ORG"),
        "is_group": card.is_group(),
    }
