"""Tokenising BBC BASIC V, the Archimedes / RISC OS dialect (#45).

The crunch follows the RISC OS BASIC module's ``MATCH`` routine and its
keyword table (``s/Lexical``, as imported from RISC OS 3.60), and its line
entry (``INSRT`` in ``s/Basic``), which turns an ``ELSE`` opening a line
into the multi-line ``ELSE`` token &CC.
"""

from __future__ import annotations

import pytest
from oaknut.basic import (
    BASIC_II,
    BASIC_V,
    LineNumberRangeError,
    decode_line_number,
    detokenise,
    tokenise,
)


def _body(source_line: str) -> bytes:
    """The tokenised body of a single numbered line under BASIC V."""
    program = tokenise(source_line, dialect=BASIC_V)
    length = program[3]
    return program[4:length]


class TestEscapeTokens:
    def test_sys_is_the_statement_escape(self):
        prog = bytes([0x0D, 0x00, 0x0A, 0x09, 0xC8, 0x99, 0x20, 0x58, 0x25, 0x0D, 0xFF])
        assert tokenise("10SYS X%", dialect=BASIC_V) == prog

    @pytest.mark.parametrize(
        ("source", "token"),
        [
            ("CASE", b"\xc8\x8e"),
            ("WHILE", b"\xc8\x95"),
            ("SUM", b"\xc6\x8e"),
            ("BEAT", b"\xc6\x8f"),
            ("APPEND", b"\xc7\x8e"),
            ("INSTALL", b"\xc7\x9f"),
            ("LIBRARY", b"\xc8\x9b"),
        ],
    )
    def test_extended_keywords(self, source, token):
        assert _body(f"10{source}").startswith(token)

    def test_round_trips_the_listing(self):
        prog = bytes([0x0D, 0x00, 0x0A, 0x09, 0xC8, 0x99, 0x20, 0x58, 0x25, 0x0D, 0xFF])
        listing = detokenise(prog, dialect=BASIC_V)
        assert listing == "10SYS X%\n"
        assert tokenise(listing, dialect=BASIC_V) == prog


class TestSingleByteTokens:
    def test_else_opening_a_line_is_the_multi_line_else(self):
        assert _body("10 ELSE") == b"\x20\xcc"

    def test_else_within_a_line_is_the_ordinary_else(self):
        assert _body("10IF X THEN Y=1 ELSE Y=2").endswith(b" \x8b Y=2")

    @pytest.mark.parametrize(
        ("source", "token"),
        [("OTHERWISE", 0x7F), ("WHEN", 0xC9), ("ENDCASE", 0xCB), ("ENDIF", 0xCD)],
    )
    def test_block_keywords(self, source, token):
        assert _body(f"10{source}")[0] == token

    def test_colour_has_an_american_spelling(self):
        assert _body("10COLOR 1") == _body("10COLOUR 1")

    def test_pseudo_variable_takes_its_assignment_form_at_statement_start(self):
        assert _body("10TIME=0")[0] == 0xD1
        assert _body("10PRINT TIME")[-1] == 0x91

    def test_a_conditional_keyword_followed_by_a_name_character_is_a_name(self):
        assert _body("10TRUEX=1") == b"TRUEX=1"

    def test_lower_case_is_never_a_keyword(self):
        assert _body("10print") == b"print"

    def test_lower_case_hex_digits_belong_to_the_constant(self):
        # BASIC V reads a-f as hex digits, so "&e" is a constant and the OR
        # after it a keyword; BASIC II reads "eOR1" as a name.
        assert _body("10X=&eOR1") == b"X=&e\x841"
        assert tokenise("10X=&eOR1")[4:-2] == b"X=&eOR1"


class TestLineNumbers:
    def test_stored_line_numbers_reach_65279(self):
        program = tokenise("65279PRINT\n", dialect=BASIC_V)
        assert program[1:3] == b"\xfe\xff"
        assert detokenise(program, dialect=BASIC_V) == "65279PRINT\n"

    def test_65280_is_out_of_range(self):
        with pytest.raises(LineNumberRangeError, match="0-65279"):
            tokenise("65280PRINT\n", dialect=BASIC_V)

    def test_basic_ii_still_stops_at_32767(self):
        with pytest.raises(LineNumberRangeError, match="0-32767"):
            tokenise("32768PRINT\n")

    def test_a_reference_above_32767_round_trips(self):
        body = _body("10GOTO 40000")
        assert body[:2] == b"\xe5\x20"
        assert body[2] == 0x8D
        assert decode_line_number(body[3:6]) == 40000

    def test_detokenising_runs_past_line_32767(self):
        source = "10PRINT 1\n32770PRINT 2\n40130END\n"
        program = tokenise(source, dialect=BASIC_V)
        assert detokenise(program, dialect=BASIC_V) == source

    def test_basic_ii_still_ends_at_any_top_bit_marker(self):
        program = b"\x0d\x00\x0a\x07\xf4\x20\x41\x0d\xf2"
        assert detokenise(program, dialect=BASIC_II) == "10REM A\n"


class TestDialectChoice:
    def test_the_greedy_crunch_is_basic_ii_only(self):
        with pytest.raises(ValueError, match="greedy"):
            tokenise("10PRINT\n", dialect=BASIC_V, crunch="greedy")

    def test_basic_ii_output_is_unchanged(self):
        assert tokenise("10PRINT TIME\n") == tokenise("10PRINT TIME\n", dialect=BASIC_II)
