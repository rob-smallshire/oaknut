``oaknut.basic``
================

.. module:: oaknut.basic

The BBC BASIC tokeniser, de-tokeniser, and line-numbering facade, for
BBC BASIC II and BBC BASIC V.


Conversion functions
---------------------

.. autofunction:: oaknut.basic.tokenise

.. py:data:: Crunch

   The type of :func:`tokenise`'s ``crunch`` argument:
   ``Literal["rom", "greedy"]``. ``"rom"`` is byte-exact to the BBC BASIC
   ROM (the default); ``"greedy"`` reproduces a greedier third-party
   tokeniser used by some early-1980s commercial programs. Exported so a
   caller can annotate its own code that forwards the argument.

.. autofunction:: oaknut.basic.detokenise

.. autofunction:: oaknut.basic.detokenise_body

.. autofunction:: oaknut.basic.number_lines


Token stream
------------

De-tokenising to text loses keyword *adjacency* — the body ``?Q <PLOT>
?Q`` renders as ``?QPLOT?Q``, which the ROM tokeniser re-reads as the
variable ``QPLOT``. A consumer that must recover the program (a faithful
front end, a re-tokeniser) needs the bytes as a token stream, not text.
:func:`~oaknut.basic.scan` provides it for an unframed line body, and
:func:`~oaknut.basic.scan_program` walks the ``&0D``-framed stored form.
The text de-tokenisers above are the join of these streams' values.

.. autofunction:: oaknut.basic.scan

.. autofunction:: oaknut.basic.scan_program

.. autoclass:: oaknut.basic.Token
   :members:

.. autoclass:: oaknut.basic.TokenKind
   :members:

.. autoclass:: oaknut.basic.LineRecord
   :members:


Detection
---------

Files harvested from Acorn disc images carry no filetype or extension,
so whether a blob is a tokenised BBC BASIC program has to be inferred
from its bytes. :func:`~oaknut.basic.detect` walks the ``&0D``-framed
line structure the ROM's ``LIST`` walks — a length-driven scan that
needs no de-tokenise — and, unlike :func:`~oaknut.basic.scan_program`,
never raises: any blob is classified into a :class:`~oaknut.basic.Verdict`
with the evidence behind the decision. The framing is identical across
BASIC I/II/IV/V, so detection is purely structural and takes no dialect.

.. autofunction:: oaknut.basic.detect

.. autoclass:: oaknut.basic.Detection
   :members:

.. autoclass:: oaknut.basic.Verdict
   :members:


Dialects
--------

BBC BASIC II is the BBC Micro's 8-bit language ROM. BBC BASIC V — the
Archimedes / RISC OS ARM BASIC — keeps that token table but re-uses the
``&C6``/``&C7``/``&C8`` command bytes as two-byte *escape prefixes* (the
following byte selects an extended keyword such as ``SUM``, ``RENUMBER``,
``CASE``, ``SYS`` or ``ORIGIN``) and re-purposes several single-byte
slots (``&7F`` becomes ``OTHERWISE``; ``&C9``-``&CE`` become the block
keywords ``WHEN``/``OF``/``ENDCASE``/``ELSE``/``ENDIF``/``ENDWHILE``).
BASIC V also stores line numbers up to 65279, where BASIC II stops at
32767, so a BASIC V program ends only at ``&0D &FF``.

De-tokenising a BASIC V program with the BASIC II tables corrupts every
extended keyword, so :func:`~oaknut.basic.detokenise`,
:func:`~oaknut.basic.detokenise_body`, :func:`~oaknut.basic.scan` and
:func:`~oaknut.basic.scan_program` take a ``dialect`` argument, as does
:func:`~oaknut.basic.tokenise`, which crunches BASIC V as the RISC OS
BASIC module does, so a listing made with ``dialect=BASIC_V``
re-tokenises to the program's own bytes. :data:`BASIC_II` is the default
everywhere.

.. autoclass:: oaknut.basic.Dialect
   :members:

.. py:data:: BASIC_II

   The default :class:`Dialect`: BBC BASIC II, the BBC Micro's 8-bit
   language ROM. No escape tokens.

.. py:data:: BASIC_V

   The :class:`Dialect` for BBC BASIC V — the Archimedes / RISC OS ARM
   BASIC — with the ``&C6``/``&C7``/``&C8`` escape tables, the
   re-purposed single-byte tokens and line numbers up to 65279.


Token table
-----------

The BBC BASIC II keyword/token table and flag definitions, for a
byte-level consumer that resolves tokens itself. The mapping is exposed
read-only; mutating it would corrupt the tokeniser and de-tokeniser.

.. autodata:: oaknut.basic.TOKEN_TO_KEYWORD
   :no-value:

.. autodata:: oaknut.basic.KEYWORDS
   :no-value:

.. autodata:: oaknut.basic.LINE_NUMBER_TOKEN

.. autofunction:: oaknut.basic.decode_line_number

The crunch flag bits, as read from the disassembly's bit-by-bit
dispatch:

.. autodata:: oaknut.basic.FLAG_CONDITIONAL
.. autodata:: oaknut.basic.FLAG_MIDDLE
.. autodata:: oaknut.basic.FLAG_START
.. autodata:: oaknut.basic.FLAG_FN_PROC
.. autodata:: oaknut.basic.FLAG_LINE_NUMBER
.. autodata:: oaknut.basic.FLAG_STOP_LINE
.. autodata:: oaknut.basic.FLAG_PSEUDO_VAR


Data files
----------

The channel-based files BBC BASIC creates with ``OPENOUT`` and writes
with ``PRINT#`` / ``BPUT#``. The module-level :func:`~oaknut.basic.datafile.open`
mirrors the built-in ``open``: a ``mode`` string selects a reader, a
writer, or a combined read/write object, and accepts a path or an
already-open binary stream.

.. autofunction:: oaknut.basic.datafile.open

The three classes form a diamond: a shared base carries positioning and
lifecycle, the reader and writer add their record vocabularies, and the
combined class inherits both for the update modes.

.. autoclass:: oaknut.basic.BbcBasicDataReader
   :members:

.. autoclass:: oaknut.basic.BbcBasicDataWriter
   :members:

.. autoclass:: oaknut.basic.BbcBasicDataFile
   :members:

.. autoclass:: oaknut.basic.BbcBasicDataFileBase
   :members:

A real number is stored in the BBC's packed 5-byte format. These two
functions convert between that format and a Python ``float`` in the
natural exponent-first byte order, for reuse beyond data files:

.. autofunction:: oaknut.basic.pack_float5

.. autofunction:: oaknut.basic.unpack_float5


Constants
---------

Canonical load addresses for a tokenised program on each host machine —
the addresses ``*SAVE`` uses by default:

.. autodata:: oaknut.basic.BBC_BASIC_LOAD_ADDRESS
.. autodata:: oaknut.basic.ELECTRON_BASIC_LOAD_ADDRESS

The default :term:`AUTO` numbering parameters, shared by
:func:`number_lines` and :func:`tokenise`:

.. autodata:: oaknut.basic.DEFAULT_LINE_NUMBER
.. autodata:: oaknut.basic.DEFAULT_LINE_STEP


Exceptions
----------

Every error derives from :class:`~oaknut.basic.BASICError`, itself a
:class:`oaknut.exception.DataError`. The two families mirror the two
directions; see :doc:`/api/patterns/errors` for the hierarchy and how to
catch them.

.. autoexception:: oaknut.basic.BASICError

Tokenising — source text in:

.. autoexception:: oaknut.basic.TokeniseError
.. autoexception:: oaknut.basic.UnnumberedLineError
.. autoexception:: oaknut.basic.AlreadyNumberedError
.. autoexception:: oaknut.basic.LineNumberRangeError
.. autoexception:: oaknut.basic.LineNumberOrderError
.. autoexception:: oaknut.basic.LineTooLongError

De-tokenising — token stream in:

.. autoexception:: oaknut.basic.DetokeniseError
.. autoexception:: oaknut.basic.MissingLineMarkerError
.. autoexception:: oaknut.basic.TruncatedProgramError
.. autoexception:: oaknut.basic.InvalidLineLengthError

Data files — reading and writing records:

.. autoexception:: oaknut.basic.DataFileError
.. autoexception:: oaknut.basic.UnknownTagError
.. autoexception:: oaknut.basic.DataFileTypeMismatchError
.. autoexception:: oaknut.basic.TruncatedRecordError
.. autoexception:: oaknut.basic.IntegerRangeError
.. autoexception:: oaknut.basic.StringTooLongError
.. autoexception:: oaknut.basic.Float5RangeError
