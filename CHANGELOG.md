# Changelog

## Unreleased

- Cast a constant to the type of the variable beside it, never the variable
  (`VY052`). `1 <= (n * WIDE)` with a `uint8` `n` became
  `1 <= (convert(n, uint256) * WIDE)`, which dropped an overflow revert. It is now
  `1 <= (n * convert(WIDE, uint8))`.
- Keep the number that source compilers below `0.4.0` folded an operand of
  constants into (`VY052`). Casting each name in `x *= (A - B) + C` could revert
  where the folded number was valid. The operand is now cast as a whole, or
  replaced by its number when no cast keeps it.
- Leave an expression for the target compiler to refuse when the width of a folded
  call in it isn't known, as in `n + as_wei_value(7, "wei")` with a `uint8` `n`
  and a constant beside it (`VY052`). The variable was widened before.

## 0.11.0 - 2026-11-18

- JSON report schema `7` moves declared sources and resolved packages into
  top-level `source_sets` and `package_sets` tables keyed by digest. Consumers
  now resolve the inventory references in each attestation through those
  tables.
- Ignore comments, string literals, and docstrings when reporting decimal usage
  (`VYD001`) and `block.prevrandao` usage (`VYD010`).
- Preserve expression grouping and multiline comments when removing
  `as_unitless_number()` (`VY208`).
- Preserve blank lines inside strings when splitting interfaces into `.vyi` files.
- Compare struct member definitions inside storage mappings and arrays. Changed
  members or bounds now block writes unless `--allow-storage-layout-change` is
  supplied; unresolved container types require the same waiver.
- Compile each source and migration candidate against its own captured project
  and imports, preserving the meaning of same-named modules in independent
  projects. Reject shared closure exports whose layout would change how an entry
  compiles.
- Validate closure exports against files retained in an existing output directory
  and reject changes to those inputs during the write.
- Merging multiple distinct named reentrancy locks into the global lock
  (`VY090`) now requires `--aggressive`; by default `VYD002` reports them and
  the decorators are left unchanged. A single lock name is still rewritten.
- Stop reporting `VYD003` for the argument of an interface cast such as
  `ERC20(token).decimals()`, whose call mutability is already resolved.
- Preserve the legacy `create_from_blueprint` offset when comments, strings,
  or nested arguments mention `code_offset`.
- Preserve the original bytes of non-ASCII string literals in supported returns
  and revert reasons. Report `VYD024` when the source compiler and expression
  context do not establish a byte-preserving rewrite.
- Use annotated error declarations from Vyper `0.5.0a3` and `0.5.0b1` to name positional
  custom error arguments when migrating to `0.5.0b2` (`VY127`).
- Use the source compilation to resolve `0.3.10` external call modes and
  return types, including nested calls and branch-local interface receivers.
  Share block-scoped variable bindings across external call and numeric rules.
- Require `--aggressive` for interface changes that could alter outgoing call
  behavior or accept previously rejected ETH. `VYD025` explains the affected
  declaration.
- Preserve source and compiler positions across CRLF, lone CR and mixed line
  endings when rewriting version pragmas and compiler-confirmed literals.
- Report source and target compiler errors with the original contract and
  dependency paths when compilation uses a staged overlay.
- Resolve literal and named tuple indices before choosing external call syntax
  or changing numeric conversions. Preserve signed behavior when reading and
  assigning heterogeneous tuple members.
- Require `--report-json` to use a separate path from migration inputs and
  outputs. An existing destination must be a recognized vyupgrade report.
- Compile sources using Vyper before 0.2.16 without requesting the unsupported
  storage layout output, so available ABI and method identifiers can be compared.
  `--allow-storage-layout-change` can waive the unchecked layout when both
  other comparisons ran.
- Resolve same-file integer constants in interface return bounds and their
  implementations when comparing bounds for `VY124`.
- Use Vyper 0.4.3's annotated import closure to replace exceeded interface
  return bounds with `...` (`VY125`). Exact typed return and assignment contexts
  retain their old bounds. `VYD022` and `VYD023` report missing caller proof
  and unresolved declaration or implementation bounds.
- Keep `VY125` compiler evidence for modules imported along two paths and for
  builtin `ethereum.ercs` interfaces. A compilation with an unmapped module or an
  unresolved call now blocks only the interfaces it loaded, and a root that
  compiled on a Vyper release before 0.4 and imports only `vyper.interfaces`
  no longer blocks the wildcard if its migrated imports all use the reserved
  builtin namespace.

## 0.10.0 - 2026-11-07

- Add opt-in support for Vyper `0.5.0b1` and `0.5.0b2` as source and target
  compilers. Projects that pin either release no longer fail the source compile
  with a compiler coherence error when their pragma admits it.
- Add `VY126` to remove redundant `initializes:` declarations for concrete
  stateless imported modules when upgrading across Vyper `0.5.0b2`, including
  dotted initializers such as `initializes: lib.leaf`, the bundled `math`
  module, and modules with CR-only line endings.
- Validate a broad pragma's source on its floor compiler when the newest
  target-bounded release rejects it, so floor-only syntax repaired by a rule no
  longer blocks the write. Accept zero-bound `DynArray` storage layouts.
- Preserve internal reentrancy guards. Report incompatible storage layouts when
  a max-length fixed array becomes a mapping. Array conversion and switching a
  legacy factory to a different forwarder now require `--aggressive`.
- Fold signed boundary literals only where a return, annotation, or assignment
  types them, so call arguments keep their parameter type. Preserve selector
  padding, literal calldata, bitwise operand grouping, block-local and one-line
  `shift()` parameter types, and precedence when folding boundary constants.
  Expanded empty comparisons evaluate complex array indexes once.
- Attest the installed Vyper beta compiler and its distribution when compiling
  through the Python compatibility wrapper.

## 0.9.0 - 2026-10-30

- Provision compiler environments from the manifest when `uv.lock` is stale,
  without rewriting the project's lock. Reports identify the manifest as the
  compiler authority in this case.
- Install main project dependencies and only the extras or dependency groups
  that declare Vyper. Unrelated test and lint packages no longer block compiler
  provisioning when they cannot build on the current platform.
- Fix the Python 3.8 compiler adapter for Vyper before 0.3.1, including exception
  reporting and the `setuptools` dependency needed for `pkg_resources`.
- Rewrite runtime `shift()` amounts with the legacy signed-word direction,
  including extreme signed values and high-bit `uint256` amounts. Preserve
  checked conversions, arithmetic, legacy constant coercion, and conditional
  operand grouping. Unsafe or
  untyped operands retain `VYD012` for manual review, reported once per call.
- Add `VY124` to widen interface return bounds for Vyper 0.5.0a2 and later.
  Widening broadens the external return values callers accept, so default mode
  emits `VYD019` for review and `--aggressive` is required to apply the rewrite.

## 0.8.0 - 2026-09-15

- Share lexical scanning for code masking, argument splitting, and delimiter
  matching; handle escaped quotes, triple-quoted strings, and comments consistently.
- Parse project defaults into a typed configuration and reject malformed TOML,
  unknown options, and incorrect value types before migration. Quoted strings
  cannot enable safety-waiver booleans.

- Require deployment bytecode generation during source and target validation.
- Capture source closures once and reuse their exact bytes for compilation,
  validation, and export; recheck unchanged dependencies before in-place writes.
- Remove validation-only dependency repairs. Incompatible dependency pragmas and
  imports now block writes; use closure migration to upgrade dependencies.
- Correct signed constant folding, bound fallback evaluation, and prefer compiler
  constant evidence. Add differential EVM tests for returns, storage, and reverts.
- Preserve array dimensions and dynamic tuple wrappers in ABI comparison; share
  one typed comparison result between validation and reporting.
- Split compiler environment provisioning from compilation. Each uv-managed
  compiler environment is now provisioned once per process before its first
  compile, so interpreter selection, downloads, and installs are bounded by the
  new `--network-timeout` (default 300 seconds) instead of competing with the
  compile budget.
- Added `--compiler-timeout` (default 120 seconds, unchanged) so the compile
  budget itself is configurable. Both options mirror into `[tool.vyupgrade]` as
  `network-timeout` and `compiler-timeout`.

## 0.7.1 - 2026-07-27

- Added per-file Vyper exception class names to JSON compiler failure reports
  as schema v6. Compiler return codes remain available in each validation
  attestation's exit status.

## 0.7.0 - 2026-07-25

- Added opt-in `--strip-pragma` output that removes version pragmas from
  migrated source without changing target compiler selection or validation.
- Added compiler-annotated AST analysis for upgraded dependency modules,
  validating them through their consumer contracts instead of as standalone
  contracts and reporting that consumer-root evidence explicitly in JSON
  schema v5.

## 0.6.2 - 2026-07-25

- Fixed declared-project source validation for explicit Vyper executables that
  report commit build metadata and for sources without version pragmas.

## 0.6.1 - 2026-07-25

- Made source validation use the nearest declared project environment and
  removed source-validation import guessing and retry behavior.
- Replaced JSON report schema v3 with v4, which records producer identity and
  distinct source and target attestations: the declared snapshot and compiler
  declarations, compiler authority and executable/artifact identity, manifest,
  lock, resolved packages and sources, process completion and exit status,
  validated sources, exact compile attempt, typed failure origin, and compiler
  output on failure.
- Preserved explicit `--source-vyper` selection and compiler arguments inside
  declared project environments.

## 0.6.0 - 2026-07-16

- Reject source version specifications that match no compiler supported by the
  current release instead of attempting an unvalidated target migration.
- Made `sqrt`/`isqrt` math imports module-docstring-safe and collision-free by
  reusing existing builtin imports or choosing a deterministic fresh alias.
- Added a public import-closure primitive (resolve_import_closure) and a reusable overlay materializer, single-sourcing the validation dependency traversal.
- Added opt-in closure-mode overlay materialization: the full import closure (including external search-path dependencies) can be materialized import-root-relative for dependency-closure upgrades.
- Added opt-in `--include-dependencies` closure upgrading: the full import closure (including installed search-path dependencies) is rewritten and cross-validated in a closure-mode target overlay; JSON schema v2 adds file roles and a closure block; in-place dependency writes are structurally impossible.
- Added `--closure-output DIR`: materializes the validated closure — including installed search-path dependencies — as a standalone import-root-relative tree, gated on the validation decision, with a structural guarantee against in-place writes.
- Added `--closure-archive OUT.vyz`: compiles the validated closure — including upgraded search-path dependencies — to a self-contained Vyper archive with the real target compiler, gated on archive-capable targets (>= 0.4.0).

## 0.5.1 - 2026-07-10

- Extracted fail-closed storage-layout parsing, canonicalization, AST evidence,
  and comparison into a dedicated typed module without changing validation
  behavior or compiler-facing APIs.

## 0.5.0 - 2026-07-10

- Made compiler-backed validation fail closed with typed blockers for missing,
  malformed, or changed ABI, method identifier, and storage-layout artifacts.
- Made multi-file writes transactional, including destination-collision checks,
  generated-file validation, rollback on failure, and dry-run/report parity.
- Moved migration preparation, validation, reporting, and write planning into
  shared engines so CLI modes use one pipeline with per-file configuration.
- Hardened source rewrites against comments, strings, docstrings, overlapping
  edits, unsafe nonreentrant changes, and ambiguous numeric or interface cases.
- Hardened storage-layout comparison across legacy flat layouts, modern nested
  modules, transient and code layouts, path-qualified interface types, and
  compiler-reported slot spans while keeping unprovable widths fail closed.
- Added resumable, fingerprinted corpus runs with truthful source-compiler
  provenance, schema-versioned results, normalized status summaries, and
  compiler fallback ordering that respects historical manifest metadata.
- Added release preflight checks for tags, changelog notes, lock metadata, and
  built distributions, and expanded corpus-backed regression coverage for
  NatSpec cleanup, interface getters, numeric casts, and composed storage types.

## 0.4.3 - 2026-07-08

- Fixed source-version inference so version specs are matched with the
  compiler's own PEP 440 pragma semantics; prerelease targets such as
  `0.5.0a3` are no longer selected as the source validation compiler for
  stable pragmas like `^0.4.2`.

## 0.4.2 - 2026-07-07

- Added opt-in support for targeting Vyper `0.5.0a3`; custom error syntax is
  treated as newly accepted source and broad alpha pragmas compile with `a3`
  when needed.
- Added a range diagnostic for leading loop sentinel `if`/`break` blocks, with
  an aggressive-mode migration to collapse them into `range(..., bound=...)`
  when the bounded stop is inferable.

## 0.4.1 - 2026-06-06

- Fixed standard-json corpus imports so only declared compilation targets are
  smoked while helper package modules remain available for dependency
  resolution.
- Fixed target validation for multiline function NatSpec docstrings,
  package-local helper imports, and decimal-enabled math imports.
- Added a migration rewrite for non-ASCII string literal characters that modern
  target compilers reject.
- Kept confirmed decimal selector changes surfaced as method identifier diffs.

## 0.4.0 - 2026-06-02

- Added corpus import tooling and targeted corpus smoke selection for repeatable large-corpus regression checks.
- Fixed broad migration failures found in large-corpus validation, including overlapping bitwise rewrites, integer division detection, signedness casts, external-call inference, struct literal ordering, NatSpec validation cleanup, and dependency import resolution.
- Improved source and target compiler validation for standard-json packages, overlay import trees, broad version pragmas, old compiler span crashes, and common dependency hints.
- Normalized noisy ABI, method identifier, and storage layout metadata so corpus reports focus on meaningful behavior changes.
- Preserved legacy public fixed-array getter selectors and legacy storage/interface type surfaces when comparing upgraded artifacts.
- Kept storage layout movements surfaced by default, including nonreentrant transient-storage moves, instead of inserting compatibility gaps automatically.

## 0.3.1 - 2026-05-31

- Fixed `--format mamushi` write runs so missing, timed out, or failing formatter executions are captured in report output instead of crashing.

## 0.3.0 - 2026-05-30

- Added opt-in support for targeting Vyper `0.5.0a1` and `0.5.0a2`.
- Added rewrites for `isqrt`, duplicate or repeated `implements` declarations, concrete interface defaults, and docstring-only function bodies when migrating to the alpha targets.
- Added an error diagnostic when the inferred source version is newer than the requested target.
- Moved rule gating into descriptors and split rule implementations and tests by rule group for easier maintenance.
- Isolated compiler-backed CLI tests from fast CLI tests to keep the default suite quick while preserving real compiler coverage.

## 0.2.0 - 2026-05-29

- Added support for validating and migrating older Vyper beta-era contracts.
- Added optional interface splitting into generated `.vyi` files.
- Added colored CLI diffs and more detailed ABI, method identifier, storage layout, and EVM default diagnostics.
- Improved target validation coverage across Curve, Yearn, and Yield Basis corpora.
- Fixed additional rewrites for external calls, shifted `method_id()` values, signed hashmap keys, pure/view interactions, blueprint offsets, legacy ERC interface facts, and older syntax forms.
- Hardened reporting, compiler command preparation, corpus tooling, and rule-code coverage checks.

## 0.1.0 - 2026-05-29

- Initial public release of `vyupgrade`.
- Supports compiler-backed Vyper migrations from `0.2.1` through `0.4.3`.
- Validates rewritten contracts by compiling source and target outputs and comparing ABI, method identifiers, and storage layout.
- Includes focused rewrites for legacy syntax, external call keywords, integer division, typed loops, nonreentrant locks, built-in interface imports, and manual-review diagnostics.
