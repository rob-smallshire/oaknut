# Deterministic mmap teardown with context managers

Status: **done** for DFS, ADFS and AFS
([issue #38](https://github.com/rob-smallshire/oaknut/issues/38)).

## Symptom

On Windows, after `disc create` or any writable open of an ADFS or AFS
image, the file stayed locked until the process exited: it could not be
overwritten, moved or deleted.

## Root cause

`mmap.close()` raises `BufferError: cannot close exported pointers exist`
while *any* `memoryview` derived from the mapping is alive. Two facts
about CPython's buffer protocol make "release the root view" insufficient:

- Releasing a `memoryview` succeeds even while slices of it are alive.
- The mapping stays exported until **every** slice — and every slice of
  a slice — is gone.

`SectorsView` used to hold slices of the image buffer for its whole life,
and ADFS and AFS keep sector views for a handle's whole life (the
free-space map, the New Map, directories, AFS bitmaps). So nothing a
`close()` did at the top could free the mapping. The `close()` methods
did not form a chain either, and `ImageReader.close()` swallowed the
resulting `BufferError` under `suppress(Exception)`, so the leak was
silent everywhere except Windows.

## Design

Ownership is expressed entirely with `with` blocks and `ExitStack`s; the
structure, not bookkeeping, guarantees release.

1. **Views pin nothing.** A `SectorsView` holds the buffer and the byte
   ranges it covers (`SectorsView.spanning`), and slices only for the
   duration of one access, inside `with buffer[a:b] as chunk`.
   `DiscImage.sector_ranges()` supplies the ranges. However many views
   are kept, the only long-lived export of a mapping is the one root view
   its disc holds.

2. **Whoever creates a resource closes it.** Each creation site is a
   stack of context managers, unwound last-in first-out:

   ```python
   with ExitStack() as stack:
       f = stack.enter_context(open(filepath, "r+b"))
       mm = stack.enter_context(mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_WRITE))
       stack.callback(mm.flush)
       disc = stack.enter_context(DiscImage(stack.enter_context(memoryview(mm)), specs))
       ...
       yield stack.enter_context(DFS(catalogued))
   ```

   The handle closes (releasing the root view) before the mapping is
   flushed and closed, and the file after that — on success, on an
   exception, or when the filesystem cannot even be read. `from_file`
   paths nest `open_image_mmap(...)`, `memoryview(mm) as buffer` and the
   handle in one `with`.

   - `DFS`, `ADFS`, `UnifiedDisc`, `DiscImage` and the `_ADFSMount` /
     `_AFSMount` mounts are context managers whose `close()` releases what
     they borrowed.
   - `ADFS` owns the disc it builds; an AFS partition reached through
     `ADFS.afs_partition` shares it, so `ADFS.close()` discards a
     still-open partition handle first. The AFS mount owns the window
     disc it builds over its reader.
   - `ADFS.probe` holds its borrowed buffer and throwaway handle in `with`
     blocks for exactly as long as identification takes.

3. **The owner revokes what it lent.** `ImageReader.buffer()` lends a live
   view on a writable reader and records a weak reference to it (shared
   with the reader's windows). `ImageReader.close()` releases every lent
   view still alive, then closes the mapping and the file. A borrower that
   closes properly has already released its view; one that does not is
   revoked, and using it afterwards raises `ValueError` — as with a closed
   file. A slice a borrower cut for itself cannot be revoked: that is a
   bug, and the `BufferError` now propagates instead of being hidden.

## Tests

`packages/oaknut-disc/tests/test_mmap_lifecycle.py` captures every mmap
created and asserts `mmap.closed` after the block — through
`resolve_mount` (DFS, ADFS L/E/F, ADFS and AFS partitions of a hard disc),
through every library `from_file` / `create_file`, with an exception
escaping the block, and with a mount left unclosed. It also replaces and
deletes the image afterwards, the Windows symptom itself, which CI's
Windows runner exercises. `packages/oaknut-discimage/tests/test_sectors_view_ownership.py`
checks that retained sector views no longer stop a mapping closing.
