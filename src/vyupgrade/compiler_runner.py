# This adapter runs inside provisioned compiler environments, which use Python 3.8
# for Vyper < 0.3.1. Keep it compatible with Python 3.8 syntax and standard library.
from __future__ import annotations

import contextlib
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
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from vyper import ast as vy_ast


_VERSION_PATTERN = re.compile(r"\b\d+\.\d+\.\d+(?:[A-Za-z0-9.+-]*)?\b")
_MANAGED_WORKER_ARGUMENT = "--managed-compiler-worker"
SOURCE_VALIDATION_ARGUMENT = "--source-validation"
INTERFACE_AST_FORMAT = "interface_ast_v1"
SOURCE_EVIDENCE_FORMATS = {
    "0.2.15": "external_calls_v1",
    "0.3.10": "external_calls_v1",
    "0.4.3": INTERFACE_AST_FORMAT,
    "0.5.0a3": "annotated_ast",
    "0.5.0b1": "annotated_ast",
}


def main() -> None:
    if sys.argv[1:2] == [_MANAGED_WORKER_ARGUMENT]:
        _managed_compiler_worker(sys.argv[3:], sys.argv[2] or None)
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
    capability = SOURCE_EVIDENCE_FORMATS.get(resolved_compiler)
    try:
        process = (
            _run_managed_compiler(
                command, float(timeout), capability if capability in requested else None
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


def _run_managed_compiler(
    command: list[str], timeout: float, evidence_format: str | None = None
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
                evidence_format or "",
                *command,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        if evidence_format:
            checkpoint = _completed_worker_result(_timeout_text(exc.stdout), evidence_format)
            if checkpoint is not None:
                return checkpoint
        raise
    if evidence_format:
        checkpoint = _completed_worker_result(process.stdout, evidence_format)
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


def _completed_worker_result(output: str, evidence_format: str) -> dict | None:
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
            result["rewrite_evidence"] = {evidence_format: evidence}
    return result


def _managed_compiler_worker(command: list[str], evidence_format: str | None) -> None:
    captured = [] if evidence_format else None
    required = _managed_compiler_result(command, captured)
    print(json.dumps(required), flush=True)
    if not captured or len(captured) != 1 or required["returncode"] != 0:
        return
    try:
        # Optional printers must never leak diagnostics into the required CLI
        # output or the worker's two JSON records.
        with contextlib.redirect_stdout(sys.stderr):
            evidence = _collect_source_evidence(captured[0], evidence_format)
        if evidence is not None:
            print(json.dumps(evidence), flush=True)
    except Exception:
        # Compiler internals vary. The first record is already complete.
        pass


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
    if evidence_format == "external_calls_v1":
        if importlib.metadata.version("vyper") == "0.2.15":
            return _bounded_shift_products_0215(data)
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


def _bounded_shift_products_0215(data) -> dict | None:
    from vyper import ast as vy_ast
    from vyper.builtin_functions.functions import Convert, Shift
    from vyper.semantics.types.value.numeric import Int128Definition, Uint256Definition

    def literal_product(call):
        amount = call.args[1]
        if not isinstance(amount, vy_ast.Call) or len(amount.args) != 2:
            return None
        product = amount.args[0]
        if (
            isinstance(product, vy_ast.BinOp)
            and isinstance(product.op, vy_ast.Mult)
            and isinstance(product.left, vy_ast.Name)
            and isinstance(product.right, vy_ast.Int)
        ):
            return product
        return None

    original = {
        (call.node_id, call.src): product
        for call in data.vyper_module.get_descendants(vy_ast.Call)
        if isinstance(call.func, vy_ast.Name)
        and call.func.id == "shift"
        and len(call.args) == 2
        and (product := literal_product(call)) is not None
    }
    if not original or not data.source_code.endswith("\n"):
        return None

    products = {}
    for call in data.vyper_module_folded.get_descendants(vy_ast.Call):
        raw = original.get((call.node_id, call.src))
        if raw is None or not isinstance(call.func._metadata.get("type"), Shift):
            continue
        amount = call.args[1]
        if (
            not isinstance(amount, vy_ast.Call)
            or not isinstance(amount.func._metadata.get("type"), Convert)
            or not isinstance(amount._metadata.get("type"), Int128Definition)
        ):
            continue
        product = literal_product(call)
        if (
            product is None
            or product.left.id != raw.left.id
            or product.right.value != raw.right.value
            or not all(
                isinstance(operand._metadata.get("type"), Uint256Definition)
                for operand in (product.left, product.right)
            )
        ):
            continue

        if _bounded_range_product_0215(call, product.left.id, product.right.value):
            products[call.src] = product.left.id

    if not products:
        return None
    return dict(
        source_sha256sum=hashlib.sha256(data.source_code[:-1].encode("utf-8")).hexdigest(),
        bounded_shift_products=products,
    )


def _bounded_range_product_0215(call, index: str, factor: int) -> bool:
    from vyper import ast as vy_ast
    from vyper.semantics.types.value.numeric import Uint256Definition

    loop = call.get_ancestor(vy_ast.For)
    while loop is not None and loop.target.id != index:
        loop = loop.get_ancestor(vy_ast.For)
    if loop is None or not isinstance(loop.target._metadata.get("type"), Uint256Definition):
        return False
    bounds = loop.iter
    if (
        not isinstance(bounds, vy_ast.Call)
        or not isinstance(bounds.func, vy_ast.Name)
        or bounds.func.id != "range"
        or len(bounds.args) != 1
        or not isinstance(bounds.args[0], vy_ast.Int)
    ):
        return False
    stop = bounds.args[0].value
    return stop > 0 and 0 <= factor < 2**256 and (stop - 1) * factor < 2**127


def _external_calls_0310(compiler_data):
    from vyper import ast as vy_ast
    from vyper.semantics.analysis.base import FunctionVisibility
    from vyper.semantics.types.function import ContractFunctionT, MemberFunctionT
    from vyper.semantics.types.subscriptable import DArrayT
    from vyper.semantics.types.user import InterfaceT

    # Vyper 0.3.10's compile_files reads with universal newlines and appends
    # exactly one newline. The caller verifies the resulting hash against the
    # normalized compiler view while retaining a separate raw-file identity.
    source = compiler_data.source_code
    if not source.endswith("\n"):
        return {}
    source_sha256sum = hashlib.sha256(source[:-1].encode("utf-8")).hexdigest()
    # The regular semantic phase folds constants, including array bounds.
    # Only export calls whose ID, full span and callee survive that transformation.
    original_calls = compiler_data.vyper_module.get_descendants(vy_ast.Call)
    original = {
        (node.node_id, node.src, node.func.attr)
        for node in original_calls
        if isinstance(node.func, vy_ast.Attribute)
        and not (isinstance(node.func.value, vy_ast.Name) and node.func.value.id == "self")
    }
    original_shifts = {
        (node.node_id, node.src)
        for node in original_calls
        if isinstance(node.func, vy_ast.Name)
        and node.func.id == "shift"
        and not isinstance(node.args[1], vy_ast.Int)
    }
    if not original and not original_shifts:
        return None
    calls = []
    member_calls = []
    typed_calls = compiler_data.vyper_module_folded.get_descendants(vy_ast.Call)
    for node in typed_calls:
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
    return {
        "source_sha256sum": source_sha256sum,
        "calls": calls,
        "member_calls": member_calls,
        "shift_amounts": _shift_amount_types_0310(original_shifts, typed_calls),
    }


@dataclass(frozen=True)
class _ShiftTypes:
    amount: str
    value: str


def _shift_amount_types_0310(
    original: set[tuple[int, str]], typed_calls: list[vy_ast.Call],
) -> dict[str, dict[str, str]]:
    from vyper import ast as vy_ast

    types = {}
    for node in typed_calls:
        if (
            (node.node_id, node.src) not in original
            or not isinstance(node.func, vy_ast.Name)
            or node.func.id != "shift"
        ):
            continue
        value_type = str(node.args[0]._metadata.get("type"))
        amount = node.args[1]
        if value_type in {"int256", "uint256"} and _fixed_integer_type_0310(amount):
            types[node.src] = asdict(_ShiftTypes(str(amount._metadata["type"]), value_type))
    return types


def _fixed_integer_type_0310(node: vy_ast.VyperNode) -> bool:
    from vyper import ast as vy_ast
    from vyper.builtins.functions import (
        Abs, Convert, Len, Max, Min, UnsafeAdd, UnsafeDiv, UnsafeMul, UnsafeSub,
    )
    from vyper.semantics.types.primitives import IntegerT

    integer_type = node._metadata.get("type")
    if not isinstance(integer_type, IntegerT):
        return False
    if isinstance(node, vy_ast.Call):
        callee_type = node.func._metadata.get("type")
        # These builtins select a common operand type even when all operands
        # are ambiguous. A cached singleton on the call alone proves too little.
        if isinstance(callee_type, (Max, Min, UnsafeAdd, UnsafeDiv, UnsafeMul, UnsafeSub)):
            return any(_fixed_integer_type_0310(arg) for arg in node.args)
        return isinstance(callee_type, (Abs, Convert, Len))
    if isinstance(node, vy_ast.IfExp):
        return _fixed_integer_type_0310(node.body) or _fixed_integer_type_0310(node.orelse)
    if isinstance(node, vy_ast.UnaryOp):
        return _fixed_integer_type_0310(node.operand)
    if isinstance(node, vy_ast.BinOp):
        return _fixed_integer_type_0310(node.left) or (
            not isinstance(node.op, (vy_ast.LShift, vy_ast.RShift))
            and _fixed_integer_type_0310(node.right)
        )
    return isinstance(node, (vy_ast.Name, vy_ast.Attribute, vy_ast.Subscript)) and (
        node._metadata.get("possible_types_from_node_False") == [integer_type]
    )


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
