# AMX Pagemaker Plus

Two discs from Advanced Memory Systems' AMX Pagemaker Plus (1986), as
40-track single-sided Acorn DFS images. Copyright Advanced Memory Systems.

| File | Title field | SHA-1 |
|---|---|---|
| `amx-pagemaker-plus.ssd` | `&84 "PAGEMAKER+" &87` | `242610929854c37bb01b5adf3162170bede2b6ba` |
| `amx-pagemaker-plus-fonts.ssd` | `&81 "PAGEMAKER+" &87` | `0cd4c9870eb8a7091090c7e5f81dd0a505f799bc` |

They are here for two uses of the top bit in the catalogue, both of which
Acorn DFS accepts:

- **Colour codes in the title.** `&81` and `&84` are the teletext codes for
  red and blue text, and `&87` the one for white, so `*CAT` in MODE 7 shows
  the title in colour. DFS prints the title's bytes unaltered.
- **Filenames whose first character has its top bit set**: `$.!BOOT` and
  `O.MODEC` on the program disc, `$.DEMPAGE` on the fonts disc. `*CAT`
  passes over such a file, so it is hidden, but `*INFO`, `*TYPE` and
  `*EXEC` find it by its plain name. The bit survives the catalogue being
  rewritten when another file is deleted; renaming the file clears it.

Both were confirmed by running the discs under DFS 0.90 and 2.26 in the
Beebium emulator.

The images are not damaged. Every file lies within the disc, none overlap,
and the files fill it without a gap. An image of an earlier release of the
program disc has the same title codes and the same two marked names.
