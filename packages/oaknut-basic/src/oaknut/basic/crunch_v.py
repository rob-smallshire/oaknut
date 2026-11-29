"""Crunching BBC BASIC V source, as the RISC OS BASIC module does.

BBC BASIC V tokenises with its own lexical analyser, not BASIC II's: the
``MATCH`` routine and keyword table in the RISC OS BASIC module's
``s/Lexical``, transcribed here from the RISC OS 3.60 import of that
source (RISC OS Open's ``RiscOS/Sources/Programmer/BASIC``, commit
``9a232a3``), which is the version nearest the Arthur and RISC OS 3
programs it must reproduce. Later releases changed a few rules (``QUIT``
became a statement that switches mode, ``TRACE`` stopped arming a line
number on the right of an expression, and ``VDU P.`` gained a special
case for a VFP opcode); those are not followed.

The keyword table lists each keyword, in matching order within its first
letter, with its token and its *job* byte. The job's bits drive the
crunch, as ``MATCH`` reads them:

- bit 0 — conditional: not a keyword if a name character follows;
- bit 1 — switch to *right* mode (within an expression);
- bit 2 — switch to *left* mode (start of a statement); with bit 3, the
  extended token is a function (``&C6``);
- bit 3 — a two-byte token: ``&C7`` (command), ``&C8`` with bit 6
  (statement) or ``&C6`` with bit 2 (function), then the listed byte;
- bit 4 — arm: the next number is a line-number reference;
- bit 5 — give up: copy the rest of the line literally (``REM``, ``DATA``);
- bit 6 — on a single-byte token, polymorphic: ``+&40`` in left mode
  (``TIME`` → ``TIME=``);
- bit 7 — the keyword carries its own bracket (``INSTR(``).

The table was generated from the source and checked against the
de-tokeniser's :data:`~oaknut.basic.BASIC_V` tables; ``COLOR`` is the
American spelling of ``COLOUR``'s token.
"""

from __future__ import annotations

from oaknut.basic.tokens import LINE_NUMBER_TOKEN

#: The highest line number BASIC V stores (``MATCH`` rejects a constant of
#: 65280 or more).
BASIC_V_MAX_LINE_NUMBER = 65279

#: ``ELSE`` (single-byte) and the multi-line ``ELSE`` that line entry
#: (``INSRT`` in ``s/Basic``) substitutes when it opens a line.
ELSE_TOKEN = 0x8B
LINE_ELSE_TOKEN = 0xCC

_FN_TOKEN = 0xA4
_PROC_TOKEN = 0xF2
_POLYMORPHIC_OFFSET = 0x40

_JOB_CONDITIONAL = 0x01
_JOB_RIGHT = 0x02
_JOB_LEFT = 0x04
_JOB_TWO_BYTE = 0x08
_JOB_ARM = 0x10
_JOB_GIVE_UP = 0x20
_JOB_POLYMORPHIC = 0x40

#: (keyword, token bytes, job), in ``s/Lexical`` order.
KEYWORDS_V: tuple[tuple[str, bytes, int], ...] = (
    ("AND", bytes.fromhex("80"), 2),
    ("ABS", bytes.fromhex("94"), 0),
    ("ACS", bytes.fromhex("95"), 0),
    ("ADVAL", bytes.fromhex("96"), 0),
    ("ASC", bytes.fromhex("97"), 0),
    ("ASN", bytes.fromhex("98"), 0),
    ("ATN", bytes.fromhex("99"), 0),
    ("AUTO", bytes.fromhex("c78f"), 24),
    ("APPEND", bytes.fromhex("c78e"), 10),
    ("BGET", bytes.fromhex("9a"), 1),
    ("BPUT", bytes.fromhex("d5"), 3),
    ("BEATS", bytes.fromhex("c89e"), 74),
    ("BEAT", bytes.fromhex("c68f"), 14),
    ("COLOUR", bytes.fromhex("fb"), 2),
    ("CALL", bytes.fromhex("d6"), 2),
    ("CASE", bytes.fromhex("c88e"), 74),
    ("CHAIN", bytes.fromhex("d7"), 2),
    ("CHR$", bytes.fromhex("bd"), 0),
    ("CLEAR", bytes.fromhex("d8"), 1),
    ("CLOSE", bytes.fromhex("d9"), 3),
    ("CLG", bytes.fromhex("da"), 1),
    ("CLS", bytes.fromhex("db"), 1),
    ("COS", bytes.fromhex("9b"), 0),
    ("COUNT", bytes.fromhex("9c"), 1),
    ("CIRCLE", bytes.fromhex("c88f"), 74),
    ("CRUNCH", bytes.fromhex("c790"), 10),
    ("COLOR", bytes.fromhex("fb"), 2),
    ("DATA", bytes.fromhex("dc"), 32),
    ("DEG", bytes.fromhex("9d"), 0),
    ("DEF", bytes.fromhex("dd"), 0),
    ("DELETE", bytes.fromhex("c791"), 24),
    ("DIV", bytes.fromhex("81"), 0),
    ("DIM", bytes.fromhex("de"), 2),
    ("DRAW", bytes.fromhex("df"), 2),
    ("ENDPROC", bytes.fromhex("e1"), 1),
    ("EDIT", bytes.fromhex("c792"), 40),
    ("ENDWHILE", bytes.fromhex("ce"), 1),
    ("ENDCASE", bytes.fromhex("cb"), 1),
    ("ENDIF", bytes.fromhex("cd"), 1),
    ("END", bytes.fromhex("e0"), 1),
    ("ENVELOPE", bytes.fromhex("e2"), 2),
    ("ELSE", bytes.fromhex("8b"), 20),
    ("EVAL", bytes.fromhex("a0"), 0),
    ("ERL", bytes.fromhex("9e"), 1),
    ("ERROR", bytes.fromhex("85"), 4),
    ("EOF", bytes.fromhex("c5"), 1),
    ("EOR", bytes.fromhex("82"), 2),
    ("ERR", bytes.fromhex("9f"), 1),
    ("EXP", bytes.fromhex("a1"), 0),
    ("EXT", bytes.fromhex("a2"), 1),
    ("ELLIPSE", bytes.fromhex("c89d"), 74),
    ("FOR", bytes.fromhex("e3"), 2),
    ("FALSE", bytes.fromhex("a3"), 1),
    ("FILL", bytes.fromhex("c890"), 74),
    ("FN", bytes.fromhex("a4"), 2),
    ("GOTO", bytes.fromhex("e5"), 18),
    ("GET$", bytes.fromhex("be"), 0),
    ("GET", bytes.fromhex("a5"), 0),
    ("GOSUB", bytes.fromhex("e4"), 18),
    ("GCOL", bytes.fromhex("e6"), 2),
    ("HIMEM", bytes.fromhex("93"), 67),
    ("HELP", bytes.fromhex("c793"), 9),
    ("INPUT", bytes.fromhex("e8"), 2),
    ("IF", bytes.fromhex("e7"), 2),
    ("INKEY$", bytes.fromhex("bf"), 0),
    ("INKEY", bytes.fromhex("a6"), 0),
    ("INT", bytes.fromhex("a8"), 0),
    ("INSTR(", bytes.fromhex("a7"), 128),
    ("INSTALL", bytes.fromhex("c79f"), 10),
    ("LIST", bytes.fromhex("c794"), 24),
    ("LINE", bytes.fromhex("86"), 2),
    ("LOAD", bytes.fromhex("c795"), 10),
    ("LOMEM", bytes.fromhex("92"), 67),
    ("LOCAL", bytes.fromhex("ea"), 2),
    ("LEFT$(", bytes.fromhex("c0"), 128),
    ("LEN", bytes.fromhex("a9"), 0),
    ("LET", bytes.fromhex("e9"), 4),
    ("LOG", bytes.fromhex("ab"), 0),
    ("LN", bytes.fromhex("aa"), 0),
    ("LIBRARY", bytes.fromhex("c89b"), 74),
    ("LVAR", bytes.fromhex("c796"), 9),
    ("MID$(", bytes.fromhex("c1"), 128),
    ("MODE", bytes.fromhex("eb"), 2),
    ("MOD", bytes.fromhex("83"), 0),
    ("MOVE", bytes.fromhex("ec"), 2),
    ("MOUSE", bytes.fromhex("c897"), 74),
    ("NEXT", bytes.fromhex("ed"), 2),
    ("NEW", bytes.fromhex("c797"), 9),
    ("NOT", bytes.fromhex("ac"), 0),
    ("OLD", bytes.fromhex("c798"), 9),
    ("ON", bytes.fromhex("ee"), 2),
    ("OFF", bytes.fromhex("87"), 0),
    ("OF", bytes.fromhex("ca"), 0),
    ("ORIGIN", bytes.fromhex("c891"), 74),
    ("OR", bytes.fromhex("84"), 2),
    ("OPENIN", bytes.fromhex("8e"), 0),
    ("OPENOUT", bytes.fromhex("ae"), 0),
    ("OPENUP", bytes.fromhex("ad"), 0),
    ("OSCLI", bytes.fromhex("ff"), 2),
    ("OTHERWISE", bytes.fromhex("7f"), 4),
    ("OVERLAY", bytes.fromhex("c8a3"), 74),
    ("PRINT", bytes.fromhex("f1"), 2),
    ("PAGE", bytes.fromhex("90"), 67),
    ("PTR", bytes.fromhex("8f"), 67),
    ("PI", bytes.fromhex("af"), 1),
    ("PLOT", bytes.fromhex("f0"), 2),
    ("POINT(", bytes.fromhex("b0"), 128),
    ("POINT", bytes.fromhex("c892"), 74),
    ("PROC", bytes.fromhex("f2"), 2),
    ("POS", bytes.fromhex("b1"), 1),
    ("QUIT", bytes.fromhex("c898"), 73),
    ("RETURN", bytes.fromhex("f8"), 1),
    ("REPEAT", bytes.fromhex("f5"), 0),
    ("REPORT", bytes.fromhex("f6"), 1),
    ("READ", bytes.fromhex("f3"), 2),
    ("REM", bytes.fromhex("f4"), 32),
    ("RUN", bytes.fromhex("f9"), 1),
    ("RAD", bytes.fromhex("b2"), 0),
    ("RESTORE", bytes.fromhex("f7"), 18),
    ("RIGHT$(", bytes.fromhex("c2"), 128),
    ("RND", bytes.fromhex("b3"), 1),
    ("RECTANGLE", bytes.fromhex("c893"), 74),
    ("RENUMBER", bytes.fromhex("c799"), 24),
    ("STEP", bytes.fromhex("88"), 0),
    ("SAVE", bytes.fromhex("c79a"), 10),
    ("SGN", bytes.fromhex("b4"), 0),
    ("SIN", bytes.fromhex("b5"), 0),
    ("SQR", bytes.fromhex("b6"), 0),
    ("SOUND", bytes.fromhex("d4"), 2),
    ("SPC", bytes.fromhex("89"), 0),
    ("STR$", bytes.fromhex("c3"), 0),
    ("STRING$(", bytes.fromhex("c4"), 128),
    ("STOP", bytes.fromhex("fa"), 1),
    ("STEREO", bytes.fromhex("c8a2"), 74),
    ("SUM", bytes.fromhex("c68e"), 14),
    ("SWAP", bytes.fromhex("c894"), 74),
    ("SYS", bytes.fromhex("c899"), 74),
    ("TAN", bytes.fromhex("b7"), 0),
    ("TAB(", bytes.fromhex("8a"), 128),
    ("TEMPO", bytes.fromhex("c89f"), 74),
    ("TEXTLOAD", bytes.fromhex("c79b"), 10),
    ("TEXTSAVE", bytes.fromhex("c79c"), 10),
    ("THEN", bytes.fromhex("8c"), 20),
    ("TIME", bytes.fromhex("91"), 67),
    ("TINT", bytes.fromhex("c89c"), 74),
    ("TO", bytes.fromhex("b8"), 0),
    ("TRACE", bytes.fromhex("fc"), 18),
    ("TRUE", bytes.fromhex("b9"), 1),
    ("TWINO", bytes.fromhex("c79e"), 10),
    ("TWIN", bytes.fromhex("c79d"), 9),
    ("UNTIL", bytes.fromhex("fd"), 2),
    ("USR", bytes.fromhex("ba"), 0),
    ("VDU", bytes.fromhex("ef"), 2),
    ("VAL", bytes.fromhex("bb"), 0),
    ("VPOS", bytes.fromhex("bc"), 1),
    ("VOICES", bytes.fromhex("c8a0"), 74),
    ("VOICE", bytes.fromhex("c8a1"), 74),
    ("WHILE", bytes.fromhex("c895"), 74),
    ("WHEN", bytes.fromhex("c9"), 2),
    ("WAIT", bytes.fromhex("c896"), 73),
    ("WIDTH", bytes.fromhex("fe"), 2),
)

_KEYWORDS_V_BY_FIRST: dict[str, list[tuple[str, bytes, int]]] = {}
for _keyword, _token, _job in KEYWORDS_V:
    _KEYWORDS_V_BY_FIRST.setdefault(_keyword[0], []).append((_keyword, _token, _job))


def _is_word_char(c: str) -> bool:
    """``WORDCQ``: digits, ``A``-``Z``, and everything from ``_`` to ``z``."""
    return ("0" <= c <= "9") or ("A" <= c <= "Z") or ("_" <= c <= "z")


def _is_hex_digit(c: str) -> bool:
    return ("0" <= c <= "9") or ("A" <= c <= "F") or ("a" <= c <= "f")


def _is_number_char(c: str) -> bool:
    """``NUMBCQ``: a digit or a decimal point."""
    return ("0" <= c <= "9") or c == "."


def encode_line_reference(line_number: int) -> bytes:
    """The three bytes after ``&8D`` for *line_number*, as ``CONSTI`` writes them.

    ``CONSTI`` keeps six bits of each byte and gathers the top two of both
    into the control byte, so every line number up to 65279 survives. For
    line numbers up to 32767 the bytes are those BASIC II writes.
    """
    lo = line_number & 0xFF
    hi = (line_number >> 8) & 0xFF
    control = (((hi >> 4) & 0x0C) | ((lo & 0xC0) >> 2)) ^ 0x54
    return bytes((control, (lo & 0x3F) | 0x40, (hi & 0x3F) | 0x40))


def _copy_while(text: str, i: int, out: bytearray, wanted) -> tuple[int, str | None]:
    """Copy characters from ``text[i]`` while *wanted*; then copy the next one too.

    Returns the index after it and that next character, which ``MATCH``
    has copied but not yet examined (``None`` at the end of the line).
    """
    n = len(text)
    while i < n and wanted(text[i]):
        out.append(ord(text[i]))
        i += 1
    if i >= n:
        return i, None
    out.append(ord(text[i]))
    return i + 1, text[i]


def _match_keyword(text: str, i: int) -> tuple[bytes, int, int] | None:
    """The keyword ``MATCH`` finds at ``text[i]``: ``(token, end, job)``, or ``None``.

    Entries for the first letter are tried in table order, and the first
    to match in full, or up to a ``.`` abbreviation, wins; *end* indexes
    the character after it (after the ``.``). A conditional keyword with a
    name character after it ends the search: the word is then a name.
    """
    n = len(text)
    for keyword, token, job in _KEYWORDS_V_BY_FIRST.get(text[i], ()):
        j = i + 1
        matched = True
        for keyword_char in keyword[1:]:
            source_char = text[j] if j < n else ""
            if source_char == keyword_char:
                j += 1
            elif source_char == ".":
                j += 1  # abbreviated
                break
            else:
                matched = False
                break
        if not matched:
            continue
        if job & _JOB_CONDITIONAL and j < n and _is_word_char(text[j]):
            return None
        return token, j, job
    return None


def tokenise_body_v(text: str) -> bytearray:
    """Crunch one line's statement text (after its line number) as ``MATCH`` does.

    The text starts in left mode with a line-number reference armed, as
    ``MATCH`` leaves them after reading the line number. A constant too
    large for a line number (65280 or more) is left as its digits.
    """
    out = bytearray()
    n = len(text)
    i = 0
    left = True  # MODE 0: at the start of a statement
    armed = True  # CONSTA: the next number is a line-number reference
    in_quotes = False
    give_up = False  # the rest of the line is copied literally
    pending: str | None = None  # a character already copied, still to examine

    while True:
        if pending is not None:
            c, pending = pending, None
        else:
            if i >= n:
                break
            c = text[i]
            i += 1
            out.append(ord(c))

        if c == " ":
            continue
        if c == '"':
            in_quotes = not in_quotes
        if in_quotes or give_up:
            continue

        if c == "&":  # a hex constant: copied, and leaves the mode alone
            while i < n and _is_hex_digit(text[i]):
                out.append(ord(text[i]))
                i += 1
            if i < n:
                pending = text[i]
                out.append(ord(pending))
                i += 1
            continue

        if c == ":":
            left, armed = True, False
            continue
        if c == ",":
            continue
        if c == "*":
            if left:
                give_up = True  # OSCLI: the rest of the line is the command
            else:
                left, armed = False, False
            continue

        if c == "." or ("0" <= c <= "9" and not armed):  # MATCHZ: a number
            i, pending = _copy_while(text, i, out, _is_number_char)
            left, armed = False, False
            continue

        if "0" <= c <= "9":  # armed: a line-number reference, if small enough
            j = i
            value = ord(c) - ord("0")
            while j < n and "0" <= text[j] <= "9":
                value = value * 10 + ord(text[j]) - ord("0")
                j += 1
                if value > BASIC_V_MAX_LINE_NUMBER:
                    break
            if value > BASIC_V_MAX_LINE_NUMBER:  # too large: an ordinary number
                i, pending = _copy_while(text, i, out, _is_number_char)
                left, armed = False, False
                continue
            del out[-1]
            out.append(LINE_NUMBER_TOKEN)
            out += encode_line_reference(value)
            i = j
            continue  # the mode and the arm are left as they were

        if c < "A":
            left, armed = False, False
            continue

        if c > "W":
            if _is_word_char(c):  # MATCHH: a name
                i, pending = _copy_while(text, i, out, _is_word_char)
            left, armed = False, False
            continue

        match = _match_keyword(text, i - 1)
        if match is None:  # not a keyword: a name
            i, pending = _copy_while(text, i, out, _is_word_char)
            left, armed = False, False
            continue
        token, i, job = match
        if not job & _JOB_TWO_BYTE and job & _JOB_POLYMORPHIC and left:
            token = bytes((token[0] + _POLYMORPHIC_OFFSET,))
        del out[-1]
        out += token
        if job & _JOB_RIGHT:
            left, armed = False, False
        # On a two-byte token bit 2 chose the &C6 prefix and is cleared.
        if job & _JOB_LEFT and not job & _JOB_TWO_BYTE:
            left, armed = True, False
        if len(token) == 1 and token[0] in (_FN_TOKEN, _PROC_TOKEN):
            while i < n and _is_word_char(text[i]):
                out.append(ord(text[i]))
                i += 1
        if job & _JOB_ARM:
            armed = True
        if job & _JOB_GIVE_UP:
            give_up = True

    return out
