# This adapter runs inside provisioned compiler environments, which use Python 3.8
# for Vyper < 0.3.1. Keep it compatible with Python 3.8 syntax and standard library.
from __future__ import annotations

import contextlib
import copy
import hashlib
import importlib
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path


_VERSION_PATTERN = re.compile(r"\b\d+\.\d+\.\d+(?:[A-Za-z0-9.+-]*)?\b")
_MANAGED_WORKER_ARGUMENT = "--managed-compiler-worker"
SOURCE_VALIDATION_ARGUMENT = "--source-validation"
INTERFACE_AST_FORMAT = "interface_ast_v1"
LOOP_TYPES_FORMAT = "loop_types_v1"
SOURCE_EVIDENCE_FORMATS = {
    "0.3.10": "external_calls_v1",
    "0.4.3": INTERFACE_AST_FORMAT,
    "0.5.0a3": "annotated_ast",
    "0.5.0b1": "annotated_ast",
}


def main() -> None:
    if sys.argv[1:2] == [_MANAGED_WORKER_ARGUMENT]:
        _managed_compiler_worker(sys.argv[3:], tuple(filter(None, sys.argv[2].split(","))))
        return
    result_path, timeout, managed_value, coherence, *command = sys.argv[1:]
    source_validation = command[:1] == [SOURCE_VALIDATION_ARGUMENT]
    if source_validation:
        command = command[1:]
    requested = ()
    if managed_value == "managed" and command[:1] == ["--source-evidence"]:
        requested = command[1].split(",")
        command = command[2:]
    destination = Path(result_path)
    managed = managed_value == "managed"
    _write_result(destination, {"state": "started"})
    try:
        resolved_compiler, compiler_identity = _resolved_compiler(command, managed)
        packages = _resolved_packages()
    except OSError as exc:
        _write_result(
            destination,
            _failure_payload(
                origin="environment" if managed else "launch",
                completion_status="not-started",
                error=f"could not identify compiler: {exc}",
            ),
        )
        return
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        _write_result(
            destination,
            _failure_payload(
                origin="environment" if managed else "adapter",
                completion_status="not-started",
                error=f"could not identify compiler: {exc}",
            ),
        )
        return

    evidence = {
        "resolved_compiler": resolved_compiler,
        "compiler_identity": compiler_identity,
        "resolved_packages": packages,
    }
    coherence_error = _compiler_coherence_error(resolved_compiler, coherence)
    if coherence_error is not None:
        _write_result(
            destination,
            _failure_payload(
                origin="environment",
                completion_status="not-started",
                error=coherence_error,
                **evidence,
            ),
        )
        return

    if source_validation:
        command = source_validation_command(command, resolved_compiler)
    try:
        process = (
            _run_managed_compiler(
                command,
                float(timeout),
                _requested_evidence_formats(resolved_compiler, requested),
            )
            if managed and command and command[0] == "vyper"
            else _run_explicit_compiler(command, float(timeout))
        )
    except subprocess.TimeoutExpired as exc:
        _write_result(
            destination,
            _failure_payload(
                origin="timeout",
                completion_status="timed-out",
                compiler_started=True,
                stdout=_timeout_text(exc.stdout),
                stderr=_timeout_text(exc.stderr),
                error=f"compiler timed out after {timeout} seconds",
                **evidence,
            ),
        )
        return
    except OSError as exc:
        _write_result(
            destination,
            _failure_payload(
                origin="launch",
                completion_status="not-started",
                error=f"compiler failed to start: {exc}",
                **evidence,
            ),
        )
        return

    _write_result(
        destination,
        {
            "state": "complete",
            "compiler_started": True,
            "failure_origin": process["failure_origin"],
            "error_type": process.get("error_type"),
            "completion_status": process["completion_status"],
            "returncode": process["returncode"],
            "stdout": process["stdout"],
            "stderr": process["stderr"],
            "rewrite_evidence": process.get("rewrite_evidence"),
            **evidence,
        },
    )


def source_validation_command(command: list[str], resolved_compiler: str | None) -> list[str]:
    """Select source outputs after identifying the compiler that will run."""
    release = re.match(r"^(\d+)\.(\d+)\.(\d+)", resolved_compiler or "")
    if release is None or tuple(map(int, release.groups())) >= (0, 2, 16):
        return command
    index = command.index("-f", 1) + 1
    formats = command[index].split(",")
    if "layout" not in formats:
        return command
    # Vyper 0.2.16 added layout output. Keep the other source formats required.
    formats.remove("layout")
    return [*command[:index], ",".join(formats), *command[index + 1 :]]


def _requested_evidence_formats(version: str, requested: list[str]) -> tuple[str, ...]:
    release = re.match(r"^(\d+)\.(\d+)\.(\d+)", version)
    typed_loops = release is None or tuple(map(int, release.groups())) >= (0, 4, 0)
    available = (SOURCE_EVIDENCE_FORMATS.get(version), None if typed_loops else LOOP_TYPES_FORMAT)
    return tuple(name for name in available if name in requested)


def _run_managed_compiler(
    command: list[str], timeout: float, evidence_formats: tuple[str, ...] = ()
) -> dict[str, object]:
    # The worker flushes the completed CLI result before querying optional
    # metadata. A timeout or crash after that boundary cannot erase validation.
    try:
        process = subprocess.run(
            [
                sys.executable,
                *(("-S",) if sys.flags.no_site else ()),
                str(Path(__file__).resolve()),
                _MANAGED_WORKER_ARGUMENT,
                ",".join(evidence_formats),
                *command,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        if evidence_formats:
            checkpoint = _completed_worker_result(_timeout_text(exc.stdout))
            if checkpoint is not None:
                return checkpoint
        raise
    if evidence_formats:
        checkpoint = _completed_worker_result(process.stdout)
        if checkpoint is not None:
            return checkpoint
    if process.returncode != 0:
        signaled = process.returncode < 0
        return {
            "returncode": process.returncode,
            "failure_origin": "compiler-internal",
            "completion_status": "signaled" if signaled else "adapter-failed",
            "stdout": process.stdout,
            "stderr": process.stderr,
        }
    try:
        result = json.loads(process.stdout)
    except json.JSONDecodeError:
        return {
            "returncode": 1,
            "failure_origin": "adapter",
            "completion_status": "adapter-failed",
            "stdout": process.stdout,
            "stderr": process.stderr or "managed compiler worker returned invalid output",
        }
    if not isinstance(result, dict):
        return {
            "returncode": 1,
            "failure_origin": "adapter",
            "completion_status": "adapter-failed",
            "stdout": process.stdout,
            "stderr": process.stderr or "managed compiler worker returned invalid output",
        }
    return result


def _completed_worker_result(output: str) -> dict | None:
    required_line, newline, optional_line = output.partition("\n")
    if not newline:
        return None
    try:
        result = json.loads(required_line)
    except ValueError:
        return None
    if (
        not isinstance(result, dict)
        or result.get("completion_status") != "completed"
        or type(result.get("returncode")) is not int
        or not isinstance(result.get("stdout"), str)
        or not isinstance(result.get("stderr"), str)
        or "failure_origin" not in result
    ):
        return None
    if result.get("returncode") == 0 and optional_line.endswith("\n"):
        try:
            evidence = json.loads(optional_line)
        except ValueError:
            return result
        if isinstance(evidence, dict):
            result["rewrite_evidence"] = evidence
    return result


def _managed_compiler_worker(command: list[str], evidence_formats: tuple[str, ...]) -> None:
    captured = [] if evidence_formats else None
    required = _managed_compiler_result(command, captured)
    print(json.dumps(required), flush=True)
    if not captured or len(captured) != 1 or required["returncode"] != 0:
        return
    evidence = {}
    for name in evidence_formats:
        # Compiler internals vary. The first record is already complete.
        with contextlib.suppress(Exception):
            # Optional printers must never leak diagnostics into the required CLI
            # output or the worker's two JSON records.
            with contextlib.redirect_stdout(sys.stderr):
                collected = _collect_source_evidence(captured[0], name)
            if collected is not None:
                json.dumps(collected)
                evidence[name] = collected
    if evidence:
        print(json.dumps(evidence), flush=True)


@contextlib.contextmanager
def _capture_compiler_data(captured):
    if captured is None:
        yield
        return
    try:
        formats = importlib.import_module("vyper.compiler").OUTPUT_FORMATS
        original = formats["ast_dict"]
    except (ImportError, AttributeError, KeyError):
        yield
        return

    def remember(data):
        raw_ast = original(data)
        captured.append(data)
        return raw_ast

    formats["ast_dict"] = remember
    try:
        yield
    finally:
        formats["ast_dict"] = original


def _managed_compiler_result(command: list[str], captured=None) -> dict[str, object]:
    with tempfile.TemporaryFile("w+", encoding="utf-8") as stdout, tempfile.TemporaryFile(
        "w+", encoding="utf-8"
    ) as stderr:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            error_type = None
            try:
                vyper_compile = importlib.import_module("vyper.cli.vyper_compile")
                vyper_exception_type = importlib.import_module("vyper.exceptions").VyperException
                with _capture_compiler_data(captured):
                    vyper_compile._parse_args(command[1:])
                returncode = 0
                origin = None
            except SystemExit as exc:
                returncode = exc.code if type(exc.code) is int else 1
                origin = None if returncode == 0 else "adapter"
            except BaseException as exc:
                if "vyper_exception_type" in locals() and isinstance(exc, vyper_exception_type):
                    origin = "compiler"
                    error_type = type(exc).__name__
                else:
                    origin = "compiler-internal"
                traceback.print_exception(type(exc), exc, exc.__traceback__, file=stderr)
                returncode = 1
        stdout.seek(0)
        stderr.seek(0)
        return {
            "returncode": returncode,
            "failure_origin": origin,
            "error_type": error_type,
            "completion_status": "completed",
            "stdout": stdout.read(),
            "stderr": stderr.read(),
        }


def _collect_source_evidence(data, evidence_format):
    if evidence_format == LOOP_TYPES_FORMAT:
        return _loop_types(data)
    if evidence_format == "external_calls_v1":
        from vyper.evm.opcodes import anchor_evm_version

        with anchor_evm_version(data.settings.evm_version):
            return _external_calls_0310(data)
    if evidence_format in {"annotated_ast", INTERFACE_AST_FORMAT}:
        from vyper.compiler.output import build_annotated_ast_dict
        from vyper.compiler.settings import anchor_settings

        if evidence_format == INTERFACE_AST_FORMAT:
            with anchor_settings(data.settings):
                return build_annotated_ast_dict(data)

        from vyper import ast as vy_ast

        for node in data.vyper_module.get_descendants((vy_ast.Raise, vy_ast.Assert)):
            reason = node.exc if isinstance(node, vy_ast.Raise) else node.msg
            if isinstance(reason, vy_ast.Call) and reason.args:
                with anchor_settings(data.settings):
                    return build_annotated_ast_dict(data)
    return None


def _legacy_source_sha256(compiler_data):
    # Vyper before 0.4.0 reads with universal newlines and appends exactly one
    # newline. The caller verifies the resulting hash against the normalized
    # compiler view while retaining a separate raw-file identity.
    source = compiler_data.source_code
    if not source.endswith("\n"):
        return None
    return hashlib.sha256(source[:-1].encode("utf-8")).hexdigest()


def _integer_constants(compiler_data):
    from vyper import ast as vy_ast
    from vyper.ast import folding

    # The compiler drops constant declarations from its own folded module.
    module = copy.deepcopy(compiler_data.vyper_module)
    folding.fold(module)
    constants = {}
    for node in module.get_children():
        if hasattr(node, "annotation") and isinstance(node.value, vy_ast.Int):
            # Vyper up to 0.3.1 keeps the constant(...) wrapper in the annotation.
            declared = node.annotation.get("args") or [node.annotation]
            constants[node.target.id] = {"type": declared[0].id, "value": node.value.value}
    return constants


def _loop_types(compiler_data):
    from vyper import ast as vy_ast

    loops = []
    for node in sorted(
        compiler_data.vyper_module_folded.get_descendants(vy_ast.For),
        key=lambda node: (node.lineno, node.col_offset),
    ):
        # Vyper up to 0.2.8 keeps analysis results outside _metadata.
        metadata = getattr(node.target, "_metadata", {})
        counter_type = str(metadata.get("type") or getattr(node.target, "_type", None))
        is_range = isinstance(node.iter, vy_ast.Call) and node.iter.get("func.id") == "range"
        loops.append(
            {
                "function": node.get_ancestor(vy_ast.FunctionDef).name,
                "counter": node.target.id,
                "type": counter_type if re.match(r"^u?int\d+$", counter_type) else None,
                "bounds": [
                    argument.value if isinstance(argument, vy_ast.Int) else None
                    for argument in (node.iter.args if is_range else ())
                ],
            }
        )
    return {
        "source_sha256sum": _legacy_source_sha256(compiler_data),
        "loops": loops,
        "integer_constants": _integer_constants(compiler_data),
    }


def _external_calls_0310(compiler_data):
    from vyper import ast as vy_ast
    from vyper.semantics.analysis.base import FunctionVisibility
    from vyper.semantics.types.function import ContractFunctionT, MemberFunctionT
    from vyper.semantics.types.subscriptable import DArrayT
    from vyper.semantics.types.user import InterfaceT

    source_sha256sum = _legacy_source_sha256(compiler_data)
    if source_sha256sum is None:
        return {}
    # The regular semantic phase folds constants, including array bounds.
    # Only export calls whose ID, full span and method survive that transformation.
    original = {
        (node.node_id, node.src, node.func.attr)
        for node in compiler_data.vyper_module.get_descendants(vy_ast.Call)
        if isinstance(node.func, vy_ast.Attribute)
        and not (isinstance(node.func.value, vy_ast.Name) and node.func.value.id == "self")
    }
    if not original:
        return None
    calls = []
    member_calls = []
    for node in compiler_data.vyper_module_folded.get_descendants(vy_ast.Call):
        callee = node.func
        if (
            not isinstance(callee, vy_ast.Attribute)
            or (node.node_id, node.src, callee.attr) not in original
        ):
            continue
        function = callee._metadata.get("type")
        receiver = callee.value._metadata.get("type")
        if receiver is None and isinstance(callee.value, vy_ast.Subscript):
            # 0.3.10 can clear a subscript's final type after caching its
            # analysis. Bind a sole receiver only if it owns this exact function.
            candidates = callee.value._metadata.get("possible_types_from_node_True")
            if isinstance(candidates, list) and len(candidates) == 1:
                candidate = candidates[0]
                if (
                    isinstance(candidate, (InterfaceT, DArrayT))
                    and candidate.members.get(callee.attr) is function
                ):
                    receiver = candidate
        if (
            isinstance(receiver, DArrayT)
            and isinstance(function, MemberFunctionT)
            and function.name == callee.attr
            and callee.attr in {"append", "pop"}
        ):
            member_calls.append({"node_id": node.node_id, "src": node.src, "method": callee.attr})
        elif (
            isinstance(function, ContractFunctionT)
            and function.visibility is FunctionVisibility.EXTERNAL
            and isinstance(receiver, InterfaceT)
            and function.name == callee.attr
        ):
            calls.append(
                {
                    "node_id": node.node_id,
                    "src": node.src,
                    "method": callee.attr,
                    "interface": str(receiver),
                    "mutability": function.mutability.value,
                    "return_type": str(function.return_type)
                    if function.return_type is not None
                    else None,
                }
            )
    return {"source_sha256sum": source_sha256sum, "calls": calls, "member_calls": member_calls}


def _run_explicit_compiler(command: list[str], timeout: float) -> dict[str, object]:
    process = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    signaled = process.returncode < 0
    return {
        "returncode": process.returncode,
        "failure_origin": (
            "compiler-internal" if signaled else "adapter" if process.returncode != 0 else None
        ),
        "completion_status": "signaled" if signaled else "completed",
        "stdout": process.stdout,
        "stderr": process.stderr,
    }


def _resolved_compiler(command: list[str], managed: bool) -> tuple[str, dict[str, object]]:
    if managed:
        version = importlib.metadata.version("vyper")
    else:
        process = subprocess.run(
            [command[0], "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if process.returncode != 0:
            raise RuntimeError(
                process.stderr.strip() or process.stdout.strip() or "version query failed"
            )
        match = _VERSION_PATTERN.search(process.stdout)
        if match is None:
            raise RuntimeError("version query returned no version")
        version = match.group(0)
    executable = (
        _managed_executable_identity("vyper")
        if managed
        else _file_identity(_resolved_executable(command[0]))
    )
    artifact = _compiler_artifact_identity() if managed else executable
    return version, {
        "version": version,
        "executable": executable,
        "artifact": artifact,
    }


def _resolved_executable(command: str) -> Path:
    resolved = shutil.which(command)
    if resolved is None:
        return Path(command).resolve(strict=True)
    return Path(resolved).resolve(strict=True)


def _managed_executable_identity(command: str) -> dict[str, str]:
    path = _resolved_executable(command)
    lines = path.read_bytes().splitlines(keepends=True)
    if lines and lines[0].startswith(b"#!"):
        lines[0] = b"#!python\n"
    return {
        "path": command,
        "sha256": hashlib.sha256(b"".join(lines)).hexdigest(),
    }


def _compiler_artifact_identity() -> dict[str, str]:
    distribution = importlib.metadata.distribution("vyper")
    artifact = _distribution_artifact(distribution)
    if artifact is None:
        raise RuntimeError("vyper distribution has no RECORD or METADATA artifact")
    return artifact


def _resolved_packages() -> list[dict[str, str | None]]:
    packages: dict[tuple[str, str, str | None, str], dict[str, str | None]] = {}
    for distribution in importlib.metadata.distributions():
        name = distribution.metadata.get("Name")
        if not name:
            continue
        artifact = _distribution_artifact(distribution)
        if artifact is None:
            continue
        source = _canonical_json(distribution.read_text("direct_url.json"))
        identity = (name.lower(), distribution.version, source, artifact["sha256"])
        packages[identity] = {
            "name": name,
            "version": distribution.version,
            "source": source,
            "artifact_sha256": artifact["sha256"],
        }
    return [packages[identity] for identity in sorted(packages, key=repr)]


def _distribution_artifact(
    distribution: importlib.metadata.Distribution,
) -> dict[str, str] | None:
    files = distribution.files or ()
    for suffix in (".dist-info/RECORD", ".dist-info/METADATA"):
        entry = next((file for file in files if str(file).endswith(suffix)), None)
        if entry is None:
            continue
        path = Path(distribution.locate_file(entry)).resolve()
        if path.is_file():
            return _file_identity(path)
    return None


def _canonical_json(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return json.dumps(json.loads(value), sort_keys=True, separators=(",", ":"))
    except json.JSONDecodeError:
        return value


def _file_identity(path: Path) -> dict[str, str]:
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _compiler_coherence_error(version: str, raw_evidence: str) -> str | None:
    if not raw_evidence:
        return None
    try:
        evidence = json.loads(raw_evidence)
    except json.JSONDecodeError:
        return "compiler coherence evidence is malformed"
    if not isinstance(evidence, dict):
        return "compiler coherence evidence is malformed"
    declaration = evidence.get("declaration")
    versions = evidence.get("versions")
    if (
        not isinstance(declaration, str)
        or not isinstance(versions, list)
        or not all(isinstance(candidate, str) for candidate in versions)
    ):
        return "compiler coherence evidence is malformed"
    # Vyper release executables report versions such as
    # ``0.4.1+commit.8a93dd27`` while pragmas name the public ``0.4.1`` release.
    public_version = version.partition("+")[0]
    if public_version in {candidate.partition("+")[0] for candidate in versions}:
        return None
    return f"resolved project compiler {version} conflicts with source declaration {declaration}"


def _failure_payload(
    *,
    origin: str,
    completion_status: str,
    compiler_started: bool = False,
    error: str,
    **evidence: object,
) -> dict[str, object]:
    return {
        "state": "complete",
        "compiler_started": compiler_started,
        "failure_origin": origin,
        "completion_status": completion_status,
        "returncode": None,
        "error": error,
        **evidence,
    }


def _timeout_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    return value.decode(errors="replace") if isinstance(value, bytes) else value


def _write_result(path: Path, result: dict[str, object]) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(result), encoding="utf-8")
    os.replace(temporary, path)


if __name__ == "__main__":
    main()
