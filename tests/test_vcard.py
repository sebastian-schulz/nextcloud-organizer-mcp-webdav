"""Unit tests for the round-trip-safe vCard model (vcard.py).

The core acceptance criterion from the phase-12 working doc: a card that is
only read must serialize back byte-identical, and an update may only touch the
properties the caller named.
"""

from __future__ import annotations

import pytest

from nextcloud_organizer_mcp import vcard as vc
from nextcloud_organizer_mcp.errors import InvalidContactDataError

CARD = (
    "BEGIN:VCARD\r\n"
    "VERSION:3.0\r\n"
    "PRODID:-//Sabre//Sabre VObject 4.5.6//EN\r\n"
    "UID:4b45d19c-4011-4c38-b89e-e9fbbdc02847\r\n"
    "REV;VALUE=DATE-TIME:20261213T192806Z\r\n"
    "FN:Antje Krause\r\n"
    "N:Krause;Antje;;;\r\n"
    "EMAIL;TYPE=INTERNET,WORK:a.krause@agentur.lvm.de\r\n"
    "TEL;TYPE=WORK:+49(0)421/1651670\r\n"
    "ORG:LVM\r\n"
    "CATEGORIES:myContacts,Haus und Bau\r\n"
    "END:VCARD\r\n"
)

FOLDED_PHOTO = (
    "BEGIN:VCARD\r\n"
    "VERSION:3.0\r\n"
    "UID:admin\r\n"
    "FN;X-NC-SCOPE=v2-federated:admin\r\n"
    "PHOTO;ENCODING=b;TYPE=image/png;0=v2-federated:iVBORw0KGgoAAAANSUhEUgAAAgAA\r\n"
    " AAIACAYAAAD0eNT6AAAACXBIWXMAAA7EAAAOxAGVKw4bAAAc60lEQVR4nO3dx5qcd3bY4\r\n"
    "END:VCARD\r\n"
)


def test_parse_and_serialize_roundtrip_is_byte_identical() -> None:
    assert vc.VCard.parse(CARD).serialize() == CARD
    assert vc.VCard.parse(FOLDED_PHOTO).serialize() == FOLDED_PHOTO


def test_parse_accepts_lf_only_and_serializes_crlf() -> None:
    card = vc.VCard.parse(CARD.replace("\r\n", "\n"))
    assert card.serialize() == CARD
    assert card.fn == "Antje Krause"
    assert card.uid == "4b45d19c-4011-4c38-b89e-e9fbbdc02847"


def test_parse_rejects_garbage() -> None:
    with pytest.raises(InvalidContactDataError):
        vc.VCard.parse("")
    with pytest.raises(InvalidContactDataError):
        vc.VCard.parse("hello world\r\n")
    with pytest.raises(InvalidContactDataError, match="END"):
        vc.VCard.parse("BEGIN:VCARD\r\nFN:x\r\n")


def test_untouched_properties_stay_byte_identical_on_update() -> None:
    card = vc.VCard.parse(CARD)
    vc.apply_fields(card, {"fn": "Antje Krause-Schulz"})
    out = card.serialize()
    assert "FN:Antje Krause-Schulz\r\n" in out
    # everything except the FN line is untouched
    for line in CARD.split("\r\n"):
        if line.startswith("FN:"):
            continue
        assert line + "\r\n" in out or line == ""
    # re-parsing the patched card is stable
    assert vc.VCard.parse(out).serialize() == out


def test_escaping_of_comma_semicolon_newline_in_note() -> None:
    """vCard 3.0 trap: an unescaped comma in NOTE would be parsed as a
    multi-value - the writer must escape."""
    card = vc.VCard.parse(CARD)
    vc.apply_fields(card, {"note": "Zeile1, Zeile2; mehr\nZeile3"})
    out = card.serialize()
    assert "NOTE:Zeile1\\, Zeile2\\; mehr\\nZeile3\r\n" in out
    reparsed = vc.VCard.parse(out)
    assert reparsed.unescaped_values("NOTE") == ["Zeile1, Zeile2; mehr\nZeile3"]


def test_structured_n_and_adr_components() -> None:
    card = vc.VCard.parse(CARD)
    vc.apply_fields(card, {"n": ["Schulz", "Sebastian", "", "Dr.", ""], "org": ["Acme", "IT"]})
    out = card.serialize()
    assert "N:Schulz;Sebastian;;Dr.;\r\n" in out
    assert "ORG:Acme;IT\r\n" in out
    reparsed = vc.VCard.parse(out)
    assert reparsed.to_fields()["fields"]["n"] == [["Schulz", "Sebastian", "", "Dr.", ""]]
    assert reparsed.to_fields()["fields"]["org"] == [["Acme", "IT"]]


def test_adr_components_and_escaping() -> None:
    card = vc.VCard.parse(CARD)
    vc.apply_fields(card, {"adr": [["", "", "Musterstr. 1; echt", "Ort", "", "12345", "DE"]]})
    out = card.serialize()
    assert "ADR:;;Musterstr. 1\\; echt;Ort;;12345;DE\r\n" in out


def test_multi_value_categories_and_nickname() -> None:
    card = vc.VCard.parse(CARD)
    vc.apply_fields(card, {"categories": ["a", "b,c"], "nickname": ["Tje", "Antje"]})
    out = card.serialize()
    assert "CATEGORIES:a,b\\,c\r\n" in out
    assert "NICKNAME:Tje,Antje\r\n" in out


def test_emails_replace_whole_set_with_types() -> None:
    card = vc.VCard.parse(CARD)
    vc.apply_fields(
        card,
        {"emails": ["x@y.de", {"value": "w@z.de", "type": ["work", "internet"]}]},
    )
    out = card.serialize()
    assert "EMAIL;TYPE=INTERNET:x@y.de\r\n" in out
    assert "EMAIL;TYPE=work,internet:w@z.de\r\n" in out
    assert "a.krause@agentur.lvm.de" not in out  # old set replaced


def test_remove_field_with_none_or_empty_list() -> None:
    card = vc.VCard.parse(CARD)
    vc.apply_fields(card, {"org": None, "categories": []})
    out = card.serialize()
    assert "ORG:" not in out
    assert "CATEGORIES:" not in out


def test_uid_is_immutable() -> None:
    card = vc.VCard.parse(CARD)
    with pytest.raises(InvalidContactDataError, match="UID"):
        vc.apply_fields(card, {"uid": "other"})


def test_unknown_field_rejected() -> None:
    card = vc.VCard.parse(CARD)
    with pytest.raises(InvalidContactDataError, match="Unknown contact field"):
        vc.apply_fields(card, {"foo": "bar"})


def test_group_prefix_properties_are_preserved() -> None:
    raw = (
        "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:u\r\nFN:Rainer Schulz\r\n"
        "ITEM1.EMAIL;TYPE=INTERNET:r@gmail.com\r\n"
        "ITEM1.X-ABLABEL:\r\n"
        "END:VCARD\r\n"
    )
    card = vc.VCard.parse(raw)
    assert card.unescaped_values("EMAIL") == ["r@gmail.com"]  # group prefix ignored
    vc.apply_fields(card, {"fn": "Neu"})
    out = card.serialize()
    assert "ITEM1.EMAIL;TYPE=INTERNET:r@gmail.com\r\n" in out
    assert "ITEM1.X-ABLABEL:\r\n" in out


def test_group_card_detection() -> None:
    assert vc.VCard.parse(
        "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:g\r\nFN:Familie\r\nKIND:group\r\nEND:VCARD\r\n"
    ).is_group()
    assert vc.VCard.parse(
        "BEGIN:VCARD\r\nVERSION:4.0\r\nUID:g\r\nFN:Familie\r\n"
        "X-ADDRESSBOOKSERVER-KIND:group\r\nEND:VCARD\r\n"
    ).is_group()
    assert not vc.VCard.parse(CARD).is_group()


def test_build_vcard_requires_fn_and_sets_uid_rev_version() -> None:
    with pytest.raises(InvalidContactDataError, match="fn"):
        vc.build_vcard({"note": "x"}, "uid-1")
    card = vc.build_vcard({"fn": "Test Person", "emails": ["t@e.de"]}, "uid-1")
    out = card.serialize()
    assert out.startswith("BEGIN:VCARD\r\nVERSION:3.0\r\n")
    assert "UID:uid-1\r\n" in out
    assert "REV;VALUE=DATE-TIME:" in out
    assert "FN:Test Person\r\n" in out
    assert "EMAIL;TYPE=INTERNET:t@e.de\r\n" in out
    assert out.endswith("END:VCARD\r\n")


def test_folding_at_75_octets_utf8_safe() -> None:
    card = vc.build_vcard({"fn": "T", "note": "ä" * 100}, "u")
    out = card.serialize()
    lines = out.split("\r\n")
    assert all(len(line.encode("utf-8")) <= 75 for line in lines)
    assert vc.VCard.parse(out).unescaped_values("NOTE") == ["ä" * 100]


def test_to_fields_split_and_params() -> None:
    card = vc.VCard.parse(CARD)
    data = card.to_fields()
    assert data["fields"]["fn"] == ["Antje Krause"]
    assert data["fields"]["n"] == [["Krause", "Antje", "", "", ""]]
    assert data["fields"]["categories"] == [["myContacts", "Haus und Bau"]]
    assert data["property_params"]["email"] == [{"TYPE": ["INTERNET", "WORK"]}]


def test_split_unescaped_honours_escapes() -> None:
    assert vc.split_unescaped("a\\,b,c", ",") == ["a,b", "c"]
    assert vc.split_unescaped("a\\;b;c", ";") == ["a;b", "c"]
