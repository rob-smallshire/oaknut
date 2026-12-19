# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project overview

`oaknut` is a family of Python packages for working with Acorn computer filesystems, files, and formats (BBC Micro, Electron, Archimedes, RISC OS). The repository is a `uv` workspace under `packages/oaknut-*`, each independently publishable to PyPI. All packages contribute to a shared **PEP 420 implicit namespace package** named `oaknut`, so imports read as `from oaknut.dfs import DFS`, `from oaknut.file import AcornMeta`, `from oaknut.adfs import ADFS`, and so on.

See `docs/dev/monorepo.md` for the architectural doc and `docs/dev/cli-design.md` for the forthcoming `disc` CLI design.

## Package layering

Layered strictly bottom-up:

| PyPI distribution | Import path | Depends on | Scope |
|---|---|---|---|
| `oaknut-exception` | `oaknut.exception` | — | Categorised exception hierarchy (`OaknutException`, `DataError`, `ConfigurationError`, `InternalError`) with class-attached `ExitCode` values, plus the `handled_errors` CLI boundary helper |
| `oaknut-codecs` | `oaknut.codecs` | — | Dependency-free Acorn character-set codecs. Registers the `acorn` text codec on import; the shared bottom layer so language and file packages can use the encoding without depending on each other |
| `oaknut-file` | `oaknut.file` | `exception`, `codecs` | INF sidecars, xattr namespaces, filename encoding, `Access`, `AcornMeta`, `MetaFormat`, `BootOption`, `FSError` base (a `DataError`), `host_bridge` |
| `oaknut-discimage` | `oaknut.discimage` | `file` | `Surface`, `SectorsView`, `UnifiedDisc`, generic `DiskFormat` + surface-spec helpers |
| `oaknut-basic` | `oaknut.basic` | `exception`, `codecs` | BBC BASIC tokeniser (BASIC II) and detokeniser (BASIC II + BASIC V dialect via the `Dialect`/`BASIC_II`/`BASIC_V` de-tokenising path), line numbering, structural program detection (`detect`/`Detection`/`Verdict` — dialect-independent, total, never raises), language constants, `data files` (PRINT#/INPUT#/BPUT#/BGET#) with the 5-byte REAL codec |
| `oaknut-dfs` | `oaknut.dfs` | `file`, `discimage`, `basic` | Acorn DFS / Watford DFS / Opus DDOS — flat-catalogue BBC floppies |
| `oaknut-adfs` | `oaknut.adfs` | `file`, `discimage`, `basic` | ADFS hierarchical directories, free space maps, hard-disc images |
| `oaknut-afs` | `oaknut.afs` | `file`, `discimage`, `adfs` | Acorn Level 3 File Server private on-disc format (`AFS0` magic). Read/write, `wfsinit` partitioning + initialisation, merge, host-tree import, shipped library images |
| `oaknut-hfe` | `oaknut.hfe` | `exception`, `extension`, `filesystem` | HFE (HxC Floppy Emulator) flux-level images, read-only: v1/v3 container, FM/MFM track decoding to sectors, flattening to a logical sector image, sector-level report for copy-protected discs. Registers an `oaknut.decoder` plug-in, so `reader_for` (and every `disc` command) opens `.hfe` as its flattened sectors |
| `oaknut-zip` | `oaknut.zip` | `file` | ZIP archives containing Acorn files (SparkFS extras, INF resolution, RISC OS filetypes) |

`oaknut-dfs` and `oaknut-adfs` are independent siblings — `from oaknut.dfs import ADFS` is **intentionally broken**. ADFS lives in `oaknut.adfs`; do not restore the compatibility re-export.

## Critical rule: PEP 420 namespace packages

**No package may ship `src/oaknut/__init__.py`.** Each package's code lives at `src/oaknut/<name>/__init__.py` instead. The `src/oaknut/` directory is the namespace root and must stay empty except for its sub-package directories. If you ever see `packages/<pkg>/src/oaknut/__init__.py`, delete it immediately — it shadows the namespace and breaks every sibling package's imports at install time. The `scripts/check_no_namespace_init.sh` pre-commit hook and CI step guard against this.

## Development

```sh
uv sync                                      # Install all workspace members editable
uv run pytest                                 # Full suite across every package (~1440 tests)
uv run pytest packages/oaknut-dfs/tests       # One package's suite
uv run pytest packages/oaknut-dfs/tests/test_dfs.py::TestDFSFromFile::test_from_file_read_only
                                              # A single test
uv run pytest -k "write_bytes"                # By name substring
uv run ruff check                             # Lint
uv run ruff check --fix                       # Lint + autofix
pre-commit run --all-files                    # Run all hooks (ruff + namespace guard)
```

The workspace uses `[tool.uv.sources]` at the root so sibling deps like `oaknut-file` resolve to local paths during development, and to PyPI for end-user installs — no source changes needed to switch between modes.

## Documentation

```sh
scripts/build_docs.sh            # html + coverage + doctests (the default)
scripts/build_docs.sh html       # build each docs/<body>/ into _site/<body>, copy the portal page
scripts/build_docs.sh coverage   # CLI command/example coverage + public-API __all__ coverage
scripts/build_docs.sh doctest    # run every .. doctest:: block against the real library
```

Each `docs/<body>/` with a `conf.py` (`disc`, `zip`) is an independent Sphinx project built into the top-level, git-ignored **`_site/<body>/`**; the `docs/portal/` landing page sits at `_site/index.html`. `scripts/build_docs.sh` is the single source of truth for the pipeline — `.github/workflows/{ci,release}.yml` call the same script (`bash scripts/build_docs.sh html|coverage|doctest`), so local and CI cannot drift. The `html` phase uses `-W` (warnings are errors) and, via the `cli-example` directive, runs every `scripts/cli-examples/*.py` recipe, so a broken example fails the build.

Both documentation-coverage gates live in **`scripts/check_doc_coverage.py`** (subcommands `commands` and `api`), run by the `coverage` phase: `commands` checks every `disc` subcommand has an `.. oaknut-command::` entry plus a `cli-example` whose recipe exists; `api` checks each package's public `__all__` against the built `objects.inv`. Add a CLI command or a public symbol without documenting it and the build fails.

## Test infrastructure (non-obvious)

**Pytest runs in `--import-mode=importlib`** (workspace `pyproject.toml`). This is mandatory for PEP 420 namespace packages — the default `prepend` mode collides with sibling packages contributing to the same namespace. Consequence: pytest does not auto-inject test directories into `sys.path`.

Every package's `tests/conftest.py` therefore starts with a `sys.path` injection for **both** the package's own `tests/` directory **and** the workspace root:

```python
_TESTS_DIRPATH = Path(__file__).parent
_WORKSPACE_ROOT = _TESTS_DIRPATH.parent.parent.parent
for _path in (_TESTS_DIRPATH, _WORKSPACE_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
```

This restores two import patterns:

1. `from helpers.adfs_image import ...` — each package can have its own `tests/helpers/` module (oaknut-adfs does, oaknut-dfs used to).
2. `from tests.fixtures import REFERENCE_IMAGES_DIRPATH, BEEBEM_IMAGES_DIRPATH` — shared test data lives under `tests/` at the workspace root, not inside any one package. The two path constants point at `tests/data/images/` (DFS/ADFS reference images) and `tests/beebem/` (cross-cutting BeebEm corpus). `tests/fixtures.py` only exposes path constants; each package builds its own format-specific loader fixtures on top.

When adding tests that use reference data, import the constant and resolve the filename against it — never hard-code a `Path(__file__).parent / "data" / ...` reference.

## Variable naming conventions

All packages follow these suffix conventions:

- `_filename` — just the name part (e.g. "HELLO")
- `_filepath` — full path to a file (e.g. `Path("/path/to/disc.ssd")`)
- `_dirpath` — a directory path
- `_dirname` — a directory name

Avoid ambiguous `_file` or `_dir` suffixes.

## Prose conventions

Use British "disc" rather than "disk" for Acorn-era subject matter. The project is about physical discs and the filing systems designed for them.

## Commit messages

- Don't mention "Claude", Anthropic, or the underlying model.
- No emojis.
- Focus on the *why* of a change, not the *what*; the diff shows the what.
- Prefer many small, semantically-meaningful commits over one large batch during multi-step refactors.

## Tooling

- Always use `uv` (not `pip` directly, not `poetry`).
- Do **not** commit any `uv.lock` file at any level — these are libraries, not applications, and committed lockfiles over-constrain end-user dependency resolvers.
- Dev dependencies live in `[dependency-groups]` at the workspace root (test, lint, dev, workspace, docs). The `workspace` group lists every `oaknut-*` sibling so `uv sync` installs them all editable in dev — the bare `oaknut` distribution itself is a namespace placeholder with no runtime deps. Per-package `pyproject.toml` files declare only their own runtime dependencies.
- Versioning is currently unified across the workspace. A single `[tool.bumpversion]` block in the root `pyproject.toml` rewrites every sub-package's `src/oaknut/<name>/__init__.py` in lockstep, with a single tag of the form `v{version}`. Each package requires its `oaknut-*` siblings at exactly that version (`==`), because the lockstep set is the only combination tested; the bump rewrites those too, and `scripts/check_sibling_requirements.py` guards them. Per-package `[tool.bumpversion]` configs do not exist today; if independent versioning is needed in future, add them per package and drop the per-sub-package `[[tool.bumpversion.files]]` entries from the root config.

## Test-first preference

When implementing a non-trivial change, write a failing test first, then make it pass. This applies equally to bug fixes and new features.

## Git safety

- Never `git push` without being asked. Leave pushes to the user.
- Never skip hooks (`--no-verify`).
- Don't run destructive operations (`git reset --hard`, `git clean -f`, `rm -rf` on version-controlled directories) without being asked.

## Per-package guidance

Package-specific CLAUDE.md files that inherit from this one:

- `packages/oaknut-dfs/CLAUDE.md` — DFS module layout, layer flow, testing entry points.

- `packages/oaknut-afs/CLAUDE.md` — AFS module architecture, primary sources, testing.

- `packages/oaknut-hfe/CLAUDE.md` — HFE decode pipeline, sampling and opcode facts, Beebium provenance, fixtures.

The other packages (`oaknut-file`, `oaknut-discimage`, `oaknut-adfs`, `oaknut-basic`, `oaknut-zip`) don't currently ship a per-package CLAUDE.md; their scope is described in the layering table above.
