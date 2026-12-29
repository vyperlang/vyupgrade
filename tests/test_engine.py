from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import pytest

from vyupgrade import compiler, engine
from vyupgrade.compiler import CompileResult
from vyupgrade.engine import MigrationRequest, SourceCompileAttempt
from vyupgrade.models import Config, Diagnostic, FileReport, Fix, GeneratedFile, RewriteResult
from vyupgrade.validation import decide_run_validation, validation_exit_code


VALIDATION_ARTIFACTS = {"abi": [], "method_identifiers": {}, "layout": {}}
SOURCE_ARTIFACTS = {**VALIDATION_ARTIFACTS, "ast": {}}


def _config(tmp_path: Path, **kwargs) -> Config:
    values = {"paths": (tmp_path,), "target_version": "0.4.3"}
    values.update(kwargs)
    return Config(**values)


def _request(
    path: Path,
    source_version: str = "0.3.10",
    attempts: tuple[SourceCompileAttempt, ...] | None = None,
) -> MigrationRequest:
    return MigrationRequest(
        path,
        "#pragma version 0.3.10\nx: uint256\n",
        source_version,
        attempts or (SourceCompileAttempt(source_version, source_version),),
    )


def _unchanged_rewrite(source, config, path, *, compiler_facts) -> RewriteResult:
    return RewriteResult(source, [], [])


def test_bounded_request_preserves_cli_compiler_selection(tmp_path: Path) -> None:
    path = tmp_path / "Contract.vy"
    source = "#pragma version >0.3.10\nx: uint256\n"

    inferred = engine.bounded_migration_request(path, source, _config(tmp_path))
    explicit = engine.bounded_migration_request(
        path, source, _config(tmp_path, source_vyper="/tmp/vyper")
    )

    # The newest target-bounded compiler first, then the floor the rules gate on.
    assert inferred.source_attempts == (
        SourceCompileAttempt("0.4.3", ">0.3.10", "0.4.3"),
        SourceCompileAttempt("0.4.0", ">0.3.10", "0.4.0"),
    )
    assert explicit.source_attempts == (SourceCompileAttempt(">0.3.10", ">0.3.10"),)


def test_prepare_uses_first_passing_retry_and_its_rule_version(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "Contract.vy"
    attempts = tuple(
        SourceCompileAttempt(version, version) for version in ("0.3.0", "0.3.1", "0.3.2")
    )
    seen: dict[str, object] = {"compile": []}

    def compile_source(path, config, source_version):
        seen["compile"].append(source_version)
        if source_version == "0.3.0":
            return CompileResult("failed", stderr="first failed")
        return CompileResult("passed", artifacts=SOURCE_ARTIFACTS)

    def apply(source, config, path, *, compiler_facts):
        seen["rule_version"] = config.source_version
        return RewriteResult(source, [], [])

    monkeypatch.setattr(engine, "compile_source_file", compile_source)
    monkeypatch.setattr(engine, "apply_rules", apply)

    batch = engine.prepare_migrations((_request(path, "0.3.0", attempts),), _config(tmp_path))

    assert seen == {"compile": ["0.3.0", "0.3.1"], "rule_version": "0.3.1"}
    assert batch.files[0].source_version == "0.3.1"
    assert batch.files[0].source_compile.status == "passed"


def test_prepare_retains_first_failure_when_all_retries_fail(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "Contract.vy"
    attempts = tuple(
        SourceCompileAttempt(version, version) for version in ("0.3.0", "0.3.1", "0.3.2")
    )
    seen: dict[str, object] = {"compile": []}

    def compile_source(path, config, source_version):
        seen["compile"].append(source_version)
        return CompileResult("failed", stderr=f"failed {source_version}")

    def apply(source, config, path, *, compiler_facts):
        seen["rule_version"] = config.source_version
        return RewriteResult(source, [], [])

    monkeypatch.setattr(engine, "compile_source_file", compile_source)
    monkeypatch.setattr(engine, "apply_rules", apply)

    batch = engine.prepare_migrations((_request(path, "0.3.0", attempts),), _config(tmp_path))

    assert seen == {
        "compile": ["0.3.0", "0.3.1", "0.3.2"],
        "rule_version": "0.3.0",
    }
    assert batch.files[0].source_compile.stderr == "failed 0.3.0"


def test_source_ast_and_semantic_evidence_are_owned_by_each_file(monkeypatch, tmp_path: Path) -> None:
    first = tmp_path / "First.vy"
    second = tmp_path / "Second.vy"
    asts: dict[str, object] = {}

    def compile_source(path, config, source_version):
        assert config.source_ast is None
        artifacts = dict(VALIDATION_ARTIFACTS)
        artifacts["ast"] = {"owner": path.name}
        artifacts["annotated_ast"] = {"annotated": path.name}
        artifacts["external_calls_v1"] = {"calls": []}
        return CompileResult("passed" if path == first else "failed", artifacts=artifacts)

    def apply(source, config, path, *, compiler_facts):
        asts[path.name] = compiler_facts.ast, compiler_facts.annotated_ast, compiler_facts.external_calls
        return RewriteResult(source, [], [])

    monkeypatch.setattr(engine, "compile_source_file", compile_source)
    monkeypatch.setattr(engine, "apply_rules", apply)
    config = _config(tmp_path, source_ast={"stale": True})

    engine.prepare_migrations((_request(first), _request(second)), config)

    assert asts == {
        "First.vy": ({"owner": "First.vy"}, {"annotated": "First.vy"}, {"calls": []}),
        "Second.vy": (None, None, None),
    }
    assert config.source_ast == {"stale": True}


@pytest.mark.parametrize(
    ("source_version", "target_version", "diagnostic_code"),
    [
        (">=0.5.0a1,<0.6.0", "0.4.3", "VYD016"),
        ("0.4.4", "0.5.0a3", "VYD018"),
    ],
)
def test_blocked_source_cannot_validate_or_split_when_diagnostic_is_ignored(
    source_version: str,
    target_version: str,
    diagnostic_code: str,
    monkeypatch,
    tmp_path: Path,
) -> None:
    path = tmp_path / "Main.vy"
    original = f"""#pragma version {source_version}

interface Token:
    def balanceOf(owner: address) -> uint256: view
"""
    request = MigrationRequest(path, original, source_version, ())
    config = _config(
        tmp_path,
        target_version=target_version,
        split_interfaces=True,
        ignore=frozenset({diagnostic_code}),
    )

    batch = engine.prepare_migrations((request,), config)
    monkeypatch.setattr(
        engine,
        "compile_target_source",
        lambda *_args, **_kwargs: pytest.fail("blocked source reached target compiler"),
    )
    decision = engine.validate_migrations(batch, config)

    assert batch.files[0].rewrite.source == original
    assert batch.files[0].report.diagnostics == []
    assert batch.files[0].report.changed is False
    assert batch.files[0].report.source_compile == "skipped"
    assert batch.files[0].report.target_compile == "skipped"
    assert decision.status == "not-required"
    assert batch.generated == []


def test_candidate_override_and_revalidation_reset_only_engine_diagnostics(
    monkeypatch, tmp_path: Path
) -> None:
    path = tmp_path / "Contract.vy"
    rule_diagnostic = Diagnostic("VYD007", 9, "rule-owned diagnostic")
    compiled: list[str] = []

    monkeypatch.setattr(
        engine,
        "compile_source_file",
        lambda *_args: CompileResult("passed", artifacts=SOURCE_ARTIFACTS),
    )
    monkeypatch.setattr(
        engine,
        "apply_rules",
        lambda source, config, path, *, compiler_facts: RewriteResult(source + "# rewritten\n", [], [rule_diagnostic]),
    )

    def compile_target(path, source, config, overlay):
        compiled.append(source)
        artifacts = (
            {
                **VALIDATION_ARTIFACTS,
                "abi": [{"type": "function", "name": "changed", "inputs": []}],
            }
            if len(compiled) == 1
            else VALIDATION_ARTIFACTS
        )
        return CompileResult("passed", artifacts=artifacts)

    monkeypatch.setattr(engine, "compile_target_source", compile_target)
    batch = engine.prepare_migrations((_request(path),), _config(tmp_path))

    first = engine.validate_migrations(
        batch, _config(tmp_path), lambda _path, _fallback: "# formatted one\n"
    )
    second = engine.validate_migrations(
        batch, _config(tmp_path), lambda _path, _fallback: "# formatted two\n"
    )

    assert compiled == ["# formatted one\n", "# formatted two\n"]
    assert first.status == "blocked"
    assert second.status == "passed"
    assert batch.files[0].report.abi_diff == []
    assert [
        diagnostic
        for diagnostic in batch.files[0].report.diagnostics
        if diagnostic.rule == "VYD007"
    ] == [rule_diagnostic]


def test_generated_interface_and_cross_file_sources_share_one_overlay(
    monkeypatch, tmp_path: Path
) -> None:
    first = tmp_path / "First.vy"
    second = tmp_path / "Second.vy"
    interface = tmp_path / "Shared.vyi"
    overlay_sources: dict[Path, str] = {}
    compiled: list[tuple[Path, object]] = []
    overlay_token = object()

    monkeypatch.setattr(
        engine,
        "compile_source_file",
        lambda *_args: CompileResult("passed", artifacts=SOURCE_ARTIFACTS),
    )

    def apply(source, config, path, *, compiler_facts):
        generated = []
        if path == first:
            generated.append(
                GeneratedFile(
                    interface,
                    "@external\ndef ping(): ...\n",
                    Fix("VY120", 1, "split interface", "", ""),
                )
            )
        return RewriteResult(source, [], [], generated)

    @contextmanager
    def overlay(sources, target_version, search_paths, *, include_dependencies=False, snapshot=None):
        assert include_dependencies is False
        overlay_sources.update(sources)
        yield overlay_token

    def compile_target(path, source, config, overlay):
        compiled.append((path, overlay))
        return CompileResult("passed", artifacts=VALIDATION_ARTIFACTS)

    monkeypatch.setattr(engine, "apply_rules", apply)
    monkeypatch.setattr(engine, "target_overlay", overlay)
    monkeypatch.setattr(engine, "compile_target_source", compile_target)
    batch = engine.prepare_migrations((_request(first), _request(second)), _config(tmp_path))

    decision = engine.validate_migrations(batch, _config(tmp_path))

    assert set(overlay_sources) == {first, second, interface}
    assert {path for path, _overlay in compiled} == {first, second, interface}
    assert all(used_overlay is overlay_token for _path, used_overlay in compiled)
    assert batch.generated[0].report.target_compile == "passed"
    assert decision.status == "passed"


def test_dependency_validation_uses_consumer_root_artifacts(
    monkeypatch, tmp_path: Path
) -> None:
    root = tmp_path / "Main.vy"
    dependency = tmp_path / "Stateful.vy"
    compiled: list[Path] = []

    def compile_source(path, config, source_version):
        if path == dependency:
            return CompileResult("failed", stderr="module requires consumer initialization")
        return CompileResult("passed", artifacts=SOURCE_ARTIFACTS)

    @contextmanager
    def overlay(_sources, _target_version, _search_paths, *, include_dependencies=False, snapshot=None):
        assert include_dependencies is True
        yield object()

    def compile_target(path, source, config, overlay):
        compiled.append(path)
        return CompileResult("passed", artifacts=VALIDATION_ARTIFACTS)

    dependency_request = MigrationRequest(
        dependency,
        "#pragma version 0.3.10\n",
        "0.3.10",
        (SourceCompileAttempt("0.3.10", "0.3.10"),),
        role="dependency",
        consumer_roots=(root,),
    )
    monkeypatch.setattr(engine, "compile_source_file", compile_source)
    monkeypatch.setattr(engine, "compile_source_ast", compile_source)
    monkeypatch.setattr(engine, "apply_rules", _unchanged_rewrite)
    monkeypatch.setattr(engine, "target_overlay", overlay)
    monkeypatch.setattr(engine, "compile_target_source", compile_target)
    config = _config(tmp_path, include_dependencies=True)

    batch = engine.prepare_migrations((_request(root), dependency_request), config)
    decision = engine.validate_migrations(batch, config)
    dependency_report = batch.files[1].report

    assert compiled == [root]
    assert decision.status == "passed"
    assert dependency_report.validation_mode == "consumer-roots"
    assert dependency_report.consumer_roots == (root.resolve(),)
    assert dependency_report.source_compile == "passed"
    assert dependency_report.target_compile == "passed"
    assert dependency_report.source_attestation is None
    assert dependency_report.target_attestation is None
    assert dependency_report.validation_decision.status == "passed"


def test_dependency_validation_aggregates_multiple_consumer_roots(
    monkeypatch, tmp_path: Path
) -> None:
    first = tmp_path / "First.vy"
    second = tmp_path / "Second.vy"
    dependency = tmp_path / "Shared.vy"
    compiled: list[Path] = []

    def compile_source(path, config, source_version):
        if path == dependency:
            return CompileResult("failed", stderr="module requires a consumer")
        return CompileResult("passed", artifacts=SOURCE_ARTIFACTS)

    @contextmanager
    def overlay(_sources, _target_version, _search_paths, *, include_dependencies=False, snapshot=None):
        assert include_dependencies is True
        yield object()

    def compile_target(path, source, config, overlay):
        compiled.append(path)
        if path == second:
            return CompileResult("failed", stderr="second consumer failed")
        return CompileResult("passed", artifacts=VALIDATION_ARTIFACTS)

    dependency_request = MigrationRequest(
        dependency,
        "#pragma version 0.3.10\n",
        "0.3.10",
        (SourceCompileAttempt("0.3.10", "0.3.10"),),
        role="dependency",
        consumer_roots=(first, second),
    )
    monkeypatch.setattr(engine, "compile_source_file", compile_source)
    monkeypatch.setattr(engine, "compile_source_ast", compile_source)
    monkeypatch.setattr(engine, "apply_rules", _unchanged_rewrite)
    monkeypatch.setattr(engine, "target_overlay", overlay)
    monkeypatch.setattr(engine, "compile_target_source", compile_target)
    config = _config(tmp_path, include_dependencies=True)

    batch = engine.prepare_migrations(
        (_request(first), _request(second), dependency_request),
        config,
    )
    decision = engine.validate_migrations(batch, config)
    dependency_report = batch.files[2].report

    assert compiled == [first, second]
    assert decision.status == "blocked"
    assert [(issue.code, issue.path) for issue in decision.blockers] == [
        ("target_compile_failed", second)
    ]
    assert dependency_report.source_compile == "passed"
    assert dependency_report.target_compile == "failed"
    assert dependency_report.validation_decision.status == "blocked"
    assert dependency_report.validation_decision.blockers == ()


def test_dependency_validation_fails_closed_without_consumer_roots(
    monkeypatch, tmp_path: Path
) -> None:
    dependency = tmp_path / "Orphan.vy"
    request = MigrationRequest(
        dependency,
        "#pragma version 0.3.10\n",
        "0.3.10",
        (SourceCompileAttempt("0.3.10", "0.3.10"),),
        role="dependency",
    )
    monkeypatch.setattr(
        engine,
        "compile_source_ast",
        lambda *_args: CompileResult("passed", artifacts=SOURCE_ARTIFACTS),
    )
    monkeypatch.setattr(engine, "apply_rules", _unchanged_rewrite)
    config = _config(tmp_path, include_dependencies=True)

    batch = engine.prepare_migrations((request,), config)
    decision = engine.validate_migrations(batch, config)

    assert decision.status == "blocked"
    assert [issue.code for issue in decision.blockers] == ["consumer_roots_unavailable"]
    assert validation_exit_code(decision) == 3


_LIBRARY_ROOT = "# pragma version 0.4.3\nfrom . import token\ninitializes: token\n"
_LIBRARY_MODULE = "# pragma version 0.4.3\nfrom . import ownable\nuses: ownable\n"


def _library_module_batch(
    monkeypatch,
    tmp_path: Path,
    root_compile: CompileResult,
    root_target: CompileResult,
    *,
    module_compile: CompileResult | None = None,
    target_vyper: str | None = None,
):
    root = tmp_path / "main.vy"
    module = tmp_path / "token.vy"
    root.write_text(_LIBRARY_ROOT)
    module.write_text(_LIBRARY_MODULE)

    def compile_source(path, config, source_version):
        if path == module:
            return module_compile or CompileResult(
                "failed",
                stderr="vyper.exceptions.InitializerException: module `ownable.vy` is used but never initialized!",
                error_type="InitializerException",
            )
        return root_compile

    @contextmanager
    def overlay(_sources, _target_version, _search_paths, *, include_dependencies=False, snapshot=None):
        yield object()

    monkeypatch.setattr(engine, "compile_source_file", compile_source)
    monkeypatch.setattr(
        engine, "compile_source_ast", lambda *_args: CompileResult("passed", artifacts=SOURCE_ARTIFACTS)
    )
    monkeypatch.setattr(engine, "apply_rules", _unchanged_rewrite)
    monkeypatch.setattr(engine, "target_overlay", overlay)
    monkeypatch.setattr(engine, "compile_target_source", lambda *_args: root_target)
    config = _config(tmp_path, target_vyper=target_vyper)
    requests = tuple(
        MigrationRequest(path, path.read_text(), "0.4.3", (SourceCompileAttempt("0.4.3", "0.4.3"),))
        for path in (root, module)
    )
    batch = engine.prepare_migrations(requests, config)
    return batch, engine.validate_migrations(batch, config), root.resolve(), module.resolve()


@pytest.mark.parametrize("case", ["root_failed", "root_initialized_nothing", "root_did_not_report"])
def test_library_module_counts_only_a_passed_root_compile_that_initialized_it(
    monkeypatch, tmp_path: Path, case: str
) -> None:
    module = (tmp_path / "token.vy").resolve()
    root_compile = {
        "root_failed": CompileResult(
            "failed", stderr="later stage", error_type="CodegenPanic", initialized_sources=frozenset({module})
        ),
        "root_initialized_nothing": CompileResult(
            "passed", artifacts=SOURCE_ARTIFACTS, initialized_sources=frozenset()
        ),
        "root_did_not_report": CompileResult("passed", artifacts=SOURCE_ARTIFACTS),
    }[case]
    target = CompileResult("passed", artifacts=VALIDATION_ARTIFACTS)

    batch, _decision, _root, module = _library_module_batch(monkeypatch, tmp_path, root_compile, target)
    report = batch.files[1].report

    assert report.validation_mode == "direct"
    assert report.consumer_roots == ()
    assert report.source_compile == "failed"
    assert report.source_error_type == "InitializerException"


@pytest.mark.parametrize(
    ("error_type", "stderr"),
    [
        ("InitializerException", "vyper.exceptions.InitializerException: `shared` initialized twice!"),
        (
            "VyperException",
            "vyper.exceptions.VyperException: Compilation failed with the following errors:\n\n"
            "InitializerException: module `ownable.vy` is used but never initialized!\n\n"
            "  contract \"token.vy:3\", line 3:0\n\n"
            "TypeMismatch: Given reference has type address, expected uint256\n\n"
            "InitializerException: module `supply.vy` is used but never initialized!\n",
        ),
    ],
)
def test_library_module_with_other_compile_errors_keeps_standalone_failure(
    monkeypatch, tmp_path: Path, error_type: str, stderr: str,
) -> None:
    module = (tmp_path / "token.vy").resolve()
    root_compile = CompileResult("passed", artifacts=SOURCE_ARTIFACTS, initialized_sources=frozenset({module}))
    target = CompileResult("passed", artifacts=VALIDATION_ARTIFACTS, initialized_sources=frozenset({module}))
    module_compile = CompileResult("failed", stderr=stderr, error_type=error_type)

    batch, decision, _root, _module = _library_module_batch(
        monkeypatch, tmp_path, root_compile, target, module_compile=module_compile
    )

    report = batch.files[1].report
    assert report.validation_mode == "direct"
    assert report.source_compile == "failed"
    assert report.source_error_type == error_type
    assert decision.status == "blocked"


@pytest.mark.parametrize(
    ("target_evidence", "target_vyper", "module_passes"),
    [
        ("initializes", None, True),
        ("imports_only", None, False),
        ("unavailable", None, False),
        ("unavailable", "/bin/vyper", True),
    ],
)
def test_library_module_checks_initialization_on_its_managed_target(
    monkeypatch, tmp_path: Path, target_evidence: str, target_vyper: str | None, module_passes: bool,
) -> None:
    module = (tmp_path / "token.vy").resolve()
    root_compile = CompileResult("passed", artifacts=SOURCE_ARTIFACTS, initialized_sources=frozenset({module}))
    initialized_sources = {
        "initializes": frozenset({module}),
        "imports_only": frozenset(),
        "unavailable": None,
    }[target_evidence]
    target = CompileResult(
        "passed",
        artifacts=VALIDATION_ARTIFACTS,
        initialized_sources=initialized_sources,
    )

    batch, decision, root, _module = _library_module_batch(
        monkeypatch, tmp_path, root_compile, target, target_vyper=target_vyper,
    )
    report = batch.files[1].report

    assert report.validation_mode == "consumer-roots"
    if module_passes:
        assert report.consumer_roots == (root,)
        assert decision.status == "passed"
    else:
        assert report.consumer_roots == ()
        assert decision.status == "blocked"
        assert [issue.code for issue in decision.blockers] == ["consumer_roots_unavailable"]


def test_project_file_ignores_consumer_roots_its_caller_supplied(tmp_path: Path) -> None:
    helper, root = tmp_path / "helper.vy", tmp_path / "main.vy"
    helper.write_text("#pragma version 0.4.1\n\n@internal\ndef one() -> uint256:\n    return 1\n")
    root.write_text(
        "#pragma version 0.4.1\nfrom . import helper\n\n"
        "@external\ndef one() -> uint256:\n    return helper.one()\n"
    )
    config = _config(tmp_path)
    snapshot = compiler.resolve_import_closure({path: path.read_text() for path in (root, helper)}, ())
    requests = [
        engine.bounded_migration_request(
            path, path.read_text(), config, consumer_roots=snapshot.consumers.get(path, ())
        )
        for path in (root, helper)
    ]
    assert requests[1].consumer_roots == (root,)

    batch = engine.prepare_migrations(requests, config, snapshot=snapshot)
    decision = engine.validate_migrations(batch, config)

    assert [migration.report.validation_mode for migration in batch.files] == ["direct", "direct"]
    assert batch.files[1].report.target_compile == "passed"
    assert decision.status == "passed"


def test_dependency_validation_reads_its_library_consumer_in_any_order(tmp_path: Path) -> None:
    root = FileReport(
        path=tmp_path / "main.vy", source_compile="passed", target_compile="passed", source_compiler="0.4.1"
    )
    library = FileReport(
        path=tmp_path / "token.vy", validation_mode="consumer-roots", consumer_roots=(root.path,)
    )
    dependency = FileReport(
        path=tmp_path / "ownable.vy",
        role="dependency",
        validation_mode="consumer-roots",
        consumer_roots=(library.path,),
    )

    decide_run_validation((dependency, library, root), _config(tmp_path))

    assert dependency.source_compile == dependency.target_compile == "passed"
    assert dependency.source_compiler == "0.4.1"
    assert dependency.validation_decision == library.validation_decision


def test_validation_rejects_duplicate_resolved_destinations(monkeypatch, tmp_path: Path) -> None:
    first = tmp_path / "First.vy"
    second = tmp_path / "Second.vy"
    interface = tmp_path / "Shared.vyi"

    monkeypatch.setattr(
        engine,
        "compile_source_file",
        lambda *_args: CompileResult("passed", artifacts=SOURCE_ARTIFACTS),
    )

    def apply(source, config, path, *, compiler_facts):
        declaration = "one" if path == first else "two"
        generated = GeneratedFile(
            interface,
            f"@external\ndef {declaration}(): ...\n",
            Fix("VY120", 1, "split interface", "", ""),
        )
        return RewriteResult(source, [], [], [generated])

    monkeypatch.setattr(engine, "apply_rules", apply)
    batch = engine.prepare_migrations((_request(first), _request(second)), _config(tmp_path))

    with pytest.raises(engine.CandidatePathConflictError, match=r"Shared\.vyi"):
        engine.validate_migrations(batch, _config(tmp_path))


def test_malformed_target_artifacts_remain_unwaivable(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "Contract.vy"
    monkeypatch.setattr(
        engine,
        "compile_source_file",
        lambda *_args: CompileResult("passed", artifacts=SOURCE_ARTIFACTS),
    )
    monkeypatch.setattr(engine, "apply_rules", _unchanged_rewrite)
    monkeypatch.setattr(
        engine,
        "compile_target_source",
        lambda *_args: CompileResult(
            "passed",
            artifacts={
                "abi": [None],
                "method_identifiers": {},
                "layout": {"storage_layout": []},
            },
        ),
    )
    config = _config(
        tmp_path,
        allow_unvalidated_source=True,
        allow_abi_change=True,
        allow_method_id_change=True,
        allow_storage_layout_change=True,
    )
    batch = engine.prepare_migrations((_request(path),), config)

    decision = engine.validate_migrations(batch, config)

    assert decision.status == "blocked"
    assert decision.blockers[0].code == "target_artifacts_unavailable"


def test_source_failure_uses_typed_waiver(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "Contract.vy"
    monkeypatch.setattr(
        engine,
        "compile_source_file",
        lambda *_args: CompileResult(
            "failed", stderr="source failed", error_type="UnknownAttribute"
        ),
    )
    monkeypatch.setattr(engine, "apply_rules", _unchanged_rewrite)
    monkeypatch.setattr(
        engine,
        "compile_target_source",
        lambda *_args: CompileResult("passed", artifacts=VALIDATION_ARTIFACTS),
    )
    config = _config(tmp_path, allow_unvalidated_source=True)
    batch = engine.prepare_migrations((_request(path),), config)

    decision = engine.validate_migrations(batch, config)

    assert decision.status == "waived"
    assert [issue.code for issue in decision.waivers] == ["source_compile_failed"]
    assert batch.files[0].report.source_error_type == "UnknownAttribute"


def test_target_failure_preserves_vyper_exception_type(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "Contract.vy"
    monkeypatch.setattr(
        engine,
        "compile_source_file",
        lambda *_args: CompileResult("passed", artifacts=SOURCE_ARTIFACTS),
    )
    monkeypatch.setattr(engine, "apply_rules", _unchanged_rewrite)
    monkeypatch.setattr(
        engine,
        "compile_target_source",
        lambda *_args: CompileResult(
            "failed", stderr="target failed", error_type="TypeMismatch"
        ),
    )
    config = _config(tmp_path)
    batch = engine.prepare_migrations((_request(path),), config)

    decision = engine.validate_migrations(batch, config)

    assert decision.status == "blocked"
    assert batch.files[0].report.target_error_type == "TypeMismatch"


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        (CompileResult("passed", artifacts=VALIDATION_ARTIFACTS), "passed"),
        (CompileResult("failed", stderr="interface failed"), "blocked"),
    ],
)
def test_interface_validation_is_target_only(
    target: CompileResult, expected: str, monkeypatch, tmp_path: Path
) -> None:
    path = tmp_path / "Interface.vyi"
    request = MigrationRequest(
        path,
        "@external\ndef ping(): ...\n",
        "0.3.10",
        (SourceCompileAttempt("0.3.10", "0.3.10"),),
    )
    monkeypatch.setattr(engine, "compile_source_file", lambda *_args: CompileResult("skipped"))
    monkeypatch.setattr(engine, "apply_rules", _unchanged_rewrite)
    monkeypatch.setattr(engine, "compile_target_source", lambda *_args: target)
    config = _config(tmp_path)
    batch = engine.prepare_migrations((request,), config)

    decision = engine.validate_migrations(batch, config)

    assert batch.files[0].report.source_compile == "skipped"
    assert decision.status == expected


def test_prepare_migrations_skips_interface_split_for_dependencies(
    monkeypatch, tmp_path: Path
) -> None:
    path = tmp_path / "dependency.vy"
    source = (
        "#pragma version 0.3.10\n"
        "interface Token:\n"
        "    def balanceOf(owner: address) -> uint256: view\n"
    )
    request = MigrationRequest(
        path,
        source,
        "0.3.10",
        (SourceCompileAttempt("0.3.10", "0.3.10"),),
        role="dependency",
    )
    monkeypatch.setattr(
        engine,
        "compile_source_ast",
        lambda *_args: CompileResult("passed", artifacts=SOURCE_ARTIFACTS),
    )

    def unexpected_full_compile(*_args):
        raise AssertionError("dependency analysis must not request deployable artifacts")

    monkeypatch.setattr(engine, "compile_source_file", unexpected_full_compile)
    monkeypatch.setattr(engine, "apply_rules", _unchanged_rewrite)

    def unexpected_split(*_args):
        raise AssertionError("dependency interface splitting must not run")

    monkeypatch.setattr(engine, "split_interfaces_to_vyi", unexpected_split)

    batch = engine.prepare_migrations((request,), _config(tmp_path, split_interfaces=True))

    assert batch.files[0].report.role == "dependency"
    assert batch.generated == []


def test_validate_migrations_threads_closure_mode(monkeypatch, tmp_path: Path) -> None:
    project_root = tmp_path / "project"
    project = project_root / "main.vy"
    search_path = tmp_path / "site-packages"
    dependency = search_path / "depkg" / "mod.vy"
    dependency.parent.mkdir(parents=True)
    project_root.mkdir()
    (project_root / "pyproject.toml").write_text("[project]\nname='project'\n")
    project_source = "#pragma version 0.4.3\nfrom depkg import mod\n"
    dependency_source = "#pragma version 0.3.10\nVALUE: constant(uint256) = 1\n"
    project.write_text(project_source)
    dependency.write_text(dependency_source)
    rewritten_dependency = dependency_source.replace("0.3.10", "0.4.3")
    real_target_overlay = engine.target_overlay
    observed_flags: list[bool] = []
    observed_search_paths: dict[bool, tuple[Path, ...]] = {}

    monkeypatch.setattr(
        engine,
        "compile_source_file",
        lambda *_args: CompileResult("passed", artifacts=SOURCE_ARTIFACTS),
    )
    monkeypatch.setattr(
        engine,
        "compile_source_ast",
        lambda *_args: CompileResult("passed", artifacts={"ast": {}}),
    )

    def apply(source, config, path, *, compiler_facts):
        rewritten = rewritten_dependency if path == dependency else source
        return RewriteResult(rewritten, [], [])

    @contextmanager
    def target_overlay(
        sources,
        target_version,
        search_paths,
        *,
        include_dependencies=False,
        snapshot=None,
    ):
        observed_flags.append(include_dependencies)
        with real_target_overlay(
            sources,
            target_version,
            search_paths,
            include_dependencies=include_dependencies,
            snapshot=snapshot,
        ) as overlay:
            yield overlay

    def compile_target(path, source, config, overlay):
        assert overlay is not None
        observed_search_paths[config.include_dependencies] = compiler._overlay_search_paths(
            overlay, config.compiler_search_paths
        )
        if config.include_dependencies:
            target = overlay.paths[dependency.resolve()]
            assert target == overlay.root / "depkg" / "mod.vy"
            assert target.read_text() == rewritten_dependency
        return CompileResult("passed", artifacts=VALIDATION_ARTIFACTS)

    monkeypatch.setattr(engine, "apply_rules", apply)
    monkeypatch.setattr(engine, "target_overlay", target_overlay)
    monkeypatch.setattr(engine, "compile_target_source", compile_target)
    project_request = MigrationRequest(
        project,
        project_source,
        "0.4.3",
        (SourceCompileAttempt("0.4.3", "0.4.3"),),
    )
    dependency_request = MigrationRequest(
        dependency,
        dependency_source,
        "0.3.10",
        (SourceCompileAttempt("0.3.10", "0.3.10"),),
        role="dependency",
    )
    closure_config = _config(
        tmp_path,
        compiler_search_paths=(search_path,),
        include_dependencies=True,
    )
    default_config = _config(
        tmp_path,
        compiler_search_paths=(search_path,),
    )

    closure_batch = engine.prepare_migrations((project_request, dependency_request), closure_config)
    default_batch = engine.prepare_migrations((project_request,), default_config)
    engine.validate_migrations(closure_batch, closure_config)
    engine.validate_migrations(default_batch, default_config)

    assert observed_flags == [True, False]
    assert search_path.resolve() not in observed_search_paths[True]
    assert search_path.resolve() not in observed_search_paths[False]


def test_dependency_source_final_newline_retry_handles_read_only_directory(
    monkeypatch, tmp_path: Path
) -> None:
    dependency_directory = tmp_path / "site-packages" / "depkg"
    dependency_directory.mkdir(parents=True)
    dependency = dependency_directory / "mod.vy"
    source = "#pragma version 0.3.10\nVALUE: constant(uint256) = 1"
    dependency.write_text(source)
    original_failure = CompileResult(
        "failed",
        stderr="ValueError: start (2, 0) precedes previous end",
    )
    request = MigrationRequest(
        dependency,
        source,
        "0.3.10",
        (SourceCompileAttempt("0.3.10", "0.3.10"),),
        role="dependency",
    )
    original_entries = set(dependency_directory.iterdir())

    monkeypatch.setattr(
        compiler,
        "_run_compile_with_formats",
        lambda *_args, **_kwargs: original_failure,
    )
    monkeypatch.setattr(engine, "apply_rules", _unchanged_rewrite)

    def deny_temporary_file(*_args, **_kwargs):
        raise OSError("read-only dependency directory")

    monkeypatch.setattr(compiler.tempfile, "NamedTemporaryFile", deny_temporary_file)

    batch = engine.prepare_migrations((request,), _config(tmp_path))

    assert batch.files[0].source_compile is original_failure
    assert batch.files[0].report.validation_mode == "consumer-roots"
    assert batch.files[0].report.source_compile == "skipped"
    assert batch.files[0].report.source_attestation is None
    assert set(dependency_directory.iterdir()) == original_entries
