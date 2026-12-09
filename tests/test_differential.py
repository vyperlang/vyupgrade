"""Execute the actual source and migrated bytecode in independent local EVMs."""
import itertools
from pathlib import Path

import pytest
from eth_tester import EthereumTester
from eth_tester.exceptions import TransactionFailed
from eth_utils import keccak

from vyupgrade import compiler, engine
from vyupgrade.models import Config
from vyupgrade.rules import apply_rules


def _deploy(path: Path, source: str, version: str) -> tuple[EthereumTester, str, str]:
    path.write_text(source, encoding="utf-8")
    command, _ = compiler._prepare_command(None, version, None)
    result = compiler._run_compiler_process(
        [*command, "-f", "bytecode", str(path)],
        path,
        project_compiler=version == "0.3.10",
        compiler_timeout=120,
        network_timeout=300,
    )
    assert result.returncode == 0, result.stderr
    vm = EthereumTester()
    sender = vm.get_accounts()[0]
    transaction = vm.send_transaction({"from": sender, "gas": 3_000_000, "data": result.stdout.strip()})
    receipt = vm.get_transaction_receipt(transaction)
    assert receipt["status"] == 1
    return vm, sender, receipt["contract_address"]


def _validated_migration(
    tmp_path: Path, source: str, target_version: str = "0.4.3",
) -> engine.MigrationFile:
    path = tmp_path / "entry.vy"
    path.write_text(source, encoding="utf-8")
    config = Config(paths=(path,), target_version=target_version)
    batch = engine.prepare_migrations([engine.bounded_migration_request(path, source, config)], config)
    decision = engine.validate_migrations(batch, config)
    assert decision.status == "passed", batch.reports
    return batch.files[0]


def _migration_pair(tmp_path: Path, source: str):
    entry = _validated_migration(tmp_path, source)
    return _deploy(entry.path, source, entry.source_compiler), _deploy(
        entry.path, entry.rewrite.source, "0.4.3"
    )


def _call(deployment, signature: str, *args: int) -> int:
    vm, sender, address = deployment
    result = vm.call({"from": sender, "to": address, "data": _calldata(signature, args)})
    return int.from_bytes(bytes.fromhex(result[2:]), "big", signed=True)


def _calldata(signature: str, args: tuple[int, ...]) -> str:
    return "0x" + keccak(text=signature)[:4].hex() + "".join(
        (value % 2**256).to_bytes(32, "big").hex() for value in args
    )


def test_unitless_number_preserves_grouping_and_multiline_comments(tmp_path):
    source = """# @version 0.1.0b17
@public
def f(x: uint256, y: uint256) -> uint256:
    return as_unitless_number(
        x + y,  # Keep this comment with the sum.
    ) * 2
"""
    path = tmp_path / "entry.vy"
    rewritten = apply_rules(source, Config(paths=(path,), target_version="0.4.3")).source
    original = _deploy(path, source, "0.1.0b17")
    migrated = _deploy(path, rewritten, "0.4.3")

    assert _call(original, "f(uint256,uint256)", 2, 3) == _call(migrated, "f(uint256,uint256)", 2, 3) == 10


@pytest.mark.parametrize(("expression", "expected"), [
    ("max_value(int128) % 7", 1),
    ("(-5) % 3", -2),
    ("5 % (-3)", 2),
    ("(-5) / 3", -1),
    ("5 / (-3)", -1),
])
def test_constant_rewrites_preserve_executed_results(tmp_path, expression, expected):
    source = f"""# @version 0.3.10
X: constant(int128) = {expression}
@external
@pure
def f() -> int128:
    return X
"""
    original, migrated = _migration_pair(tmp_path, source)
    assert _call(original, "f()") == _call(migrated, "f()") == expected


def test_rewrites_preserve_storage_transitions_and_reverts(tmp_path):
    original, migrated = _migration_pair(tmp_path, """# @version 0.3.10
counter: public(uint256)
@external
def step(x: int128) -> int128:
    self.counter += 1
    assert x != 0
    return x / 3
""")
    for value in (-5, 5, 0, -1):
        if value:
            assert _call(original, "step(int128)", value) == _call(migrated, "step(int128)", value)
        states = []
        for deployment in (original, migrated):
            vm, sender, address = deployment
            tx = vm.send_transaction({
                "from": sender, "to": address, "gas": 300_000,
                "data": _calldata("step(int128)", (value,)),
            })
            states.append((vm.get_transaction_receipt(tx)["status"], _call(deployment, "counter()")))
        assert states[0] == states[1]
        assert states[0][0] == int(value != 0)
    assert _call(original, "counter()") == 3


def _legacy_shift(x: int, n: int) -> int:
    """Reference model of legacy shift(): ``if slt(n, 0) then gshr(0 - n, x) else shl(n, x)``."""
    word = n % 2**256
    if word >= 2**255:
        return (x >> (2**256 - word)) % 2**256
    return 0 if word >= 256 else (x << word) % 2**256


def _outcome(deployment, signature: str, *args: int) -> int | str:
    try:
        return _call(deployment, signature, *args) % 2**256
    except TransactionFailed:
        return "revert"


def test_named_tuple_index_preserves_checked_unsigned_conversion(tmp_path):
    deployments = _migration_pair(tmp_path, """# @version 0.3.10
SIGNED_MEMBER: constant(uint256) = 1

@external
@pure
def is_zero(pair: (uint256, int256)) -> bool:
    return convert(pair[SIGNED_MEMBER], uint256) == 0
""")
    for member, expected in ((-1, "revert"), (0, 1), (1, 0)):
        for deployment in deployments:
            assert _outcome(deployment, "is_zero((uint256,int256))", 4, member) == expected


@pytest.mark.parametrize("index", ["1", "BOOL_MEMBER"])
def test_tuple_assignment_preserves_signed_membership(tmp_path, index):
    deployments = _migration_pair(tmp_path, f"""# @version 0.3.10
BOOL_MEMBER: constant(uint256) = 1

@external
@pure
def selected(first: uint256) -> bool:
    pair: (uint256, bool) = (first, False)
    for k in range(-2, 2):
        pair[{index}] = k in [0, 1, 2]
    return pair[{index}]
""")
    for deployment in deployments:
        assert _outcome(deployment, "selected(uint256)", 4) == 1


def test_runtime_shift_amounts_preserve_executed_results(tmp_path):
    deployments = _migration_pair(tmp_path, """# @version 0.3.10
@external
@pure
def signed_amount(x: uint256, n: int256) -> uint256:
    return shift(x, n)

@external
@pure
def signed_value(x: int256, n: int128) -> int256:
    return shift(x, n)

@external
@pure
def uint256_amount(x: int256, n: uint256) -> int256:
    return shift(x, n)

@external
@pure
def narrow_amount(x: uint256, n: uint8) -> uint256:
    return shift(x, n)

@external
@pure
def negated_amount(x: uint256, n: int128) -> uint256:
    return shift(x, -n)
""")
    edge_amounts = (0, 1, 7, 255, 256, 257, -1, -7, -255, -256, -257)
    int128_amounts = (*edge_amounts, -(2**127), 2**127 - 1)
    cases = (
        ("signed_amount(uint256,int256)", (2**256 - 1, 0xF0 << 128), (*edge_amounts, -(2**255))),
        ("signed_value(int256,int128)", (-(2**255), -8, 8), int128_amounts),
        (
            "uint256_amount(int256,uint256)",
            (-8, 2**255 - 1),
            (0, 1, 255, 256, 2**255 - 1, 2**255, 2**256 - 256, 2**256 - 1),
        ),
        ("narrow_amount(uint256,uint8)", (2**256 - 1,), (0, 1, 255)),
    )
    for signature, values, amounts in cases:
        for x, n in itertools.product(values, amounts):
            expected = _legacy_shift(x, n)
            actual = [_outcome(deployment, signature, x, n) for deployment in deployments]
            assert actual == [expected, expected], (signature, x, n)
    for n in int128_amounts:
        # `-n` overflows int128 only at its minimum, before either version shifts.
        expected = "revert" if n == -(2**127) else _legacy_shift(2**256 - 1, -n)
        actual = [_outcome(d, "negated_amount(uint256,int128)", 2**256 - 1, n) for d in deployments]
        assert actual == [expected, expected], n


@pytest.mark.parametrize("version", ["0.3.7", "0.3.8", "0.3.9", "0.3.10"])
def test_shift_rewrites_a_compiler_typed_expression_amount(tmp_path: Path, version: str) -> None:
    source = f"""# @version {version}

@external
@pure
def f(x: uint256, k: int256) -> uint256:
    return shift(x, unsafe_sub(k, 195))

@external
@pure
def zero_distance() -> bool:
    return shift(1, empty(int256)) > 0
"""
    entry = _validated_migration(tmp_path, source, "0.5.0b1")
    assert "shift(" not in entry.rewrite.source
    assert not any(diag.rule == "VYD012" for diag in entry.rewrite.diagnostics)
    original = _deploy(entry.path, source, version)
    migrated = _deploy(entry.path, entry.rewrite.source, "0.5.0b1")
    for amount in (-(2**255), -7, 0, 7, 256):
        x, k = 0xF0, amount + 195
        signature = "f(uint256,int256)"
        assert _call(original, signature, x, k) == _call(migrated, signature, x, k)
    assert _call(original, "zero_distance()") == _call(migrated, "zero_distance()") == 1


@pytest.mark.parametrize(("pragma", "version"), [
    ("0.3.7", "0.3.7"),
    ("0.3.8", "0.3.8"),
    ("0.3.9", "0.3.9"),
    ("0.3.10", "0.3.10"),
    (">=0.3.7", "0.3.7"),
])
def test_shift_projects_compiler_types_after_integer_division(
    tmp_path: Path, pragma: str, version: str,
) -> None:
    source = f"""# @version {pragma}

@external
@pure
def f(x: uint256, k: int256) -> uint256:
    return shift(x / 2 / 3, unsafe_sub(k / 2, 195))
"""
    entry = _validated_migration(tmp_path, source, "0.5.0b1")
    assert entry.source_compiler == version
    assert "shift(" not in entry.rewrite.source
    original = _deploy(entry.path, source, version)
    migrated = _deploy(entry.path, entry.rewrite.source, "0.5.0b1")
    for k in (-8, 382, 390, 402):
        signature = "f(uint256,int256)"
        x = 2**256 - 1
        assert _call(original, signature, x, k) == _call(migrated, signature, x, k)


@pytest.mark.parametrize("version", ["0.3.7", "0.3.8", "0.3.9", "0.3.10"])
def test_shift_uses_a_declared_subscript_type(tmp_path: Path, version: str) -> None:
    source = f"""# @version {version}

@external
@pure
def f(x: uint256, amounts: int256[2], i: uint256) -> uint256:
    return shift(x, unsafe_sub(amounts[i], 1))
"""
    entry = _validated_migration(tmp_path, source, "0.5.0b1")
    assert "shift(" not in entry.rewrite.source
    original = _deploy(entry.path, source, version)
    migrated = _deploy(entry.path, entry.rewrite.source, "0.5.0b1")
    for i, expected in enumerate((60, 960)):
        signature = "f(uint256,int256[2],uint256)"
        assert _call(original, signature, 240, -1, 3, i) == _call(
            migrated, signature, 240, -1, 3, i
        ) == expected


def test_shift_drops_compiler_type_after_other_amount_edits(tmp_path: Path) -> None:
    entry = _validated_migration(tmp_path, """# @version 0.3.7

@external
@pure
def f(x: uint256, k: int256) -> uint256:
    return shift(x, unsafe_sub(k, 1 ** 2))
""", "0.5.0b1")
    assert "return shift(x, unsafe_sub(k, 1))" in entry.rewrite.source
    assert any(diag.rule == "VYD012" for diag in entry.rewrite.diagnostics)


def test_shift_preserves_non_integer_constants_in_typed_amount(tmp_path: Path) -> None:
    source = """# @version 0.3.10

B: constant(bytes1) = 0x01

@external
@pure
def f(x: uint256, k: int256, b: bytes1) -> uint256:
    return shift(x, k if b == B else 0)
"""
    entry = _validated_migration(tmp_path, source, "0.5.0b1")
    assert "shift(" not in entry.rewrite.source
    original = _deploy(entry.path, source, "0.3.10")
    migrated = _deploy(entry.path, entry.rewrite.source, "0.5.0b1")
    for b in (1, 2):
        calldata = 0xF0, -4, b << 248
        signature = "f(uint256,int256,bytes1)"
        assert _call(original, signature, *calldata) == _call(migrated, signature, *calldata)


@pytest.mark.parametrize("declaration", ["(C): constant(uint256) = 2", "C: constant (uint256) = 2"])
def test_shift_inlines_integer_constant_declarations(tmp_path: Path, declaration: str) -> None:
    entry = _validated_migration(tmp_path, f"""# @version 0.3.10

{declaration}

@external
@pure
def f(x: uint256) -> uint256:
    return shift(x, C)
""", "0.5.0b1")
    assert "return (x << 2)" in entry.rewrite.source


def test_shift_inlines_normalized_identifier_using_its_source_span(tmp_path: Path) -> None:
    source = """# @version 0.3.10

ff: constant(int256) = 2

@external
@pure
def f(x: uint256, k: int256) -> uint256:
    return shift(x, unsafe_sub(k, ﬀ))
"""
    entry = _validated_migration(tmp_path, source, "0.5.0b1")
    assert "shift(" not in entry.rewrite.source
    original = _deploy(entry.path, source, "0.3.10")
    migrated = _deploy(entry.path, entry.rewrite.source, "0.5.0b1")
    for k in (0, 2, 4):
        assert _call(original, "f(uint256,int256)", 240, k) == _call(
            migrated, "f(uint256,int256)", 240, k
        )


def test_shift_preserves_form_feed_in_compiler_typed_amount(tmp_path: Path) -> None:
    source = """# @version 0.3.10

C: constant(int256) = -2

@external
@pure
def f(x: uint256, k: int256) -> uint256:
    return shift(x, unsafe_add(k, 0 if len("a\fb") == 3 else C))
"""
    entry = _validated_migration(tmp_path, source, "0.5.0b1")
    assert "shift(" not in entry.rewrite.source
    original = _deploy(entry.path, source, "0.3.10")
    migrated = _deploy(entry.path, entry.rewrite.source, "0.5.0b1")
    signature = "f(uint256,int256)"
    assert _call(original, signature, 0xF0, 0) == _call(migrated, signature, 0xF0, 0) == 0xF0


def test_shift_preserves_compiler_typed_value_signedness(tmp_path: Path) -> None:
    source = """# @version 0.3.10

@external
@pure
def unsigned_value(n: uint256) -> bool:
    return shift(1, unsafe_sub(n, 1)) > 0

@external
@pure
def unsigned_value_by_name(n: uint256) -> bool:
    return shift(1, n) > 0

@external
@pure
def signed_value(x: int256, k: int256) -> int256:
    return shift(x, unsafe_sub(k, 1))
"""
    entry = _validated_migration(tmp_path, source, "0.5.0b1")
    assert "shift(" not in entry.rewrite.source
    original = _deploy(entry.path, source, "0.3.10")
    migrated = _deploy(entry.path, entry.rewrite.source, "0.5.0b1")
    for deployment in (original, migrated):
        assert _call(deployment, "unsigned_value(uint256)", 256) == 1
        assert _call(deployment, "unsigned_value_by_name(uint256)", 255) == 1
        assert _call(deployment, "signed_value(int256,int256)", -8, 0) == -4


@pytest.mark.parametrize("value", ["1", "max(1, 2)"])
def test_shift_requires_a_known_runtime_value_type(tmp_path: Path, value: str) -> None:
    source = f"""# @version 0.3.10

@external
@pure
def f(n: uint256) -> bool:
    return shift({value}, n) > 0
"""
    config = Config(paths=(tmp_path,), target_version="0.5.0b1")
    rewritten = apply_rules(source, config)
    assert f"shift({value}, n)" in rewritten.source
    assert any(diag.rule == "VYD012" for diag in rewritten.diagnostics)


@pytest.mark.parametrize("compiler_only", [False, True])
def test_shift_types_the_whole_amount(tmp_path: Path, compiler_only: bool) -> None:
    expression = "convert(k, int256) << convert(n, uint256)"
    if compiler_only:
        expression = f"unsafe_sub({expression}, 0)"
    source = f"""# @version 0.3.10

@external
@pure
def f(x: uint256, k: int128, n: uint8) -> uint256:
    return shift(x, min({expression}, 1))
"""
    config = Config(paths=(tmp_path,), target_version="0.5.0b1")
    rewritten = apply_rules(source, config)
    assert "shift(" in rewritten.source
    assert any(diag.rule == "VYD012" for diag in rewritten.diagnostics)
    entry = _validated_migration(tmp_path, source, "0.5.0b1")
    assert "shift(" not in entry.rewrite.source
    original = _deploy(entry.path, source, "0.3.10")
    migrated = _deploy(entry.path, entry.rewrite.source, "0.5.0b1")
    for k in (-1, 0, 1):
        assert _call(original, "f(uint256,int128,uint8)", 240, k, 1) == _call(
            migrated, "f(uint256,int128,uint8)", 240, k, 1
        )


def test_shift_keeps_a_side_effecting_compiler_typed_amount(tmp_path: Path) -> None:
    entry = _validated_migration(tmp_path, """# @version 0.3.10
count: int256

@internal
def _amount() -> int256:
    self.count += 1
    return self.count

@external
def f(x: uint256, k: int256) -> uint256:
    return shift(x, unsafe_sub(self._amount(), k))
""", "0.5.0b1")
    assert "return shift(x, unsafe_sub(self._amount(), k))" in entry.rewrite.source
    assert any(diag.rule == "VYD012" for diag in entry.rewrite.diagnostics)


@pytest.mark.parametrize(
    ("version", "amount"),
    [
        ("0.3.7", "[1, 2][i]"),
        ("0.3.10", "1 if flag else 2"),
        ("0.3.10", "unsafe_sub(1 if k > 0 else 2, 195)"),
    ],
)
def test_shift_keeps_amounts_with_contextually_inferred_integer_width(
    tmp_path: Path, version: str, amount: str,
) -> None:
    entry = _validated_migration(tmp_path, f"""# @version {version}

@external
@pure
def f(x: uint256, flag: bool, k: int256, i: uint256) -> uint256:
    return shift(x, {amount})
""", "0.5.0b1")
    assert f"return shift(x, {amount})" in entry.rewrite.source
    assert any(diag.rule == "VYD012" for diag in entry.rewrite.diagnostics)


def test_shift_uses_compiler_types_after_other_rewrites(tmp_path: Path) -> None:
    source = """# @version 0.3.10
from vyper.interfaces import ERC20

@external
@pure
def f(x: uint256, k: int256, token: ERC20) -> uint256:
    y: uint256 = x / 2
    return shift(y * 2, unsafe_sub(k / 2, 195))

@external
@pure
def g(x: uint256, data: Bytes[32]) -> uint256:
    return shift(x, unsafe_sub(len(data), 1))
"""
    entry = _validated_migration(tmp_path, source, "0.5.0b1")
    assert "from ethereum.ercs import IERC20" in entry.rewrite.source
    assert "token: IERC20" in entry.rewrite.source
    assert "x // 2" in entry.rewrite.source
    assert "unsafe_sub(k // 2, 195)" in entry.rewrite.source
    assert "shift(" not in entry.rewrite.source
    original = _deploy(entry.path, source, "0.3.10")
    migrated = _deploy(entry.path, entry.rewrite.source, "0.5.0b1")
    for k, half in ((-5, -2), (1, 0), (388, 194), (392, 196)):
        expected = _legacy_shift(2**255, half - 195)
        assert [
            _outcome(d, "f(uint256,int256,address)", 2**255, k, 0)
            for d in (original, migrated)
        ] == [expected, expected]


def test_shift_rewrites_before_isqrt_adds_a_math_import(tmp_path: Path) -> None:
    source = """# @version 0.3.10

@external
@pure
def f(x: uint256, k: int256) -> uint256:
    return shift(x, unsafe_sub(k, 195))

@external
@pure
def g(x: uint256) -> uint256:
    return isqrt(x)

@external
@pure
def h(x: uint256, k: int256) -> uint256:
    y: uint256 = isqrt(x)
    return shift(y / 2, unsafe_sub(k / 2, 195))

@external
@pure
def j(x: uint256) -> uint256:
    return shift(x, 1) / isqrt(x)
"""
    entry = _validated_migration(tmp_path, source, "0.5.0b1")
    assert "import math" in entry.rewrite.source
    assert "shift(" not in entry.rewrite.source
    original = _deploy(entry.path, source, "0.3.10")
    migrated = _deploy(entry.path, entry.rewrite.source, "0.5.0b1")
    for deployment in (original, migrated):
        assert _call(deployment, "f(uint256,int256)", 144, 194) == 72
        assert _call(deployment, "g(uint256)", 144) == 12
        assert _call(deployment, "h(uint256,int256)", 144, 388) == 3
        assert _call(deployment, "h(uint256,int256)", 144, 392) == 12
        assert _call(deployment, "j(uint256)", 144) == 24


def test_shift_rewrites_before_sqrt_adds_a_math_import(tmp_path: Path) -> None:
    entry = _validated_migration(tmp_path, """# @version 0.3.10

@external
@pure
def f(x: uint256, k: int256) -> uint256:
    return shift(x, unsafe_sub(k, 195))

@internal
@pure
def g(x: decimal) -> decimal:
    return sqrt(x)
""")
    assert "import math" in entry.rewrite.source
    assert "math.sqrt(x)" in entry.rewrite.source
    assert "shift(" not in entry.rewrite.source


@pytest.mark.parametrize(("operands", "edited_operands"), [
    ("shift(y, 1), unsafe_sub(n, 195)", "(y << 1), unsafe_sub(n, 195)"),
    ("1, unsafe_sub(n, shift(y, 1))", "1, unsafe_sub(n, (y << 1))"),
])
def test_shift_drops_compiler_types_after_a_nested_operand_rewrite(
    tmp_path: Path, operands: str, edited_operands: str,
) -> None:
    entry = _validated_migration(tmp_path, f"""# @version 0.3.10
@external
@pure
def f(y: uint256, n: uint256) -> uint256:
    return shift({operands})
""", "0.5.0b1")
    evidence = entry.source_compile.artifacts["external_calls_v1"]["shift_amounts"]
    assert len(evidence) == 1
    assert f"return shift({edited_operands})" in entry.rewrite.source
    assert any(diag.rule == "VYD012" for diag in entry.rewrite.diagnostics)


def test_shift_rewrites_a_bitwise_value_proven_by_its_operands(tmp_path: Path) -> None:
    source = """# @version 0.3.10
@external
@pure
def f(x: uint256, k: int256) -> uint256:
    return shift(bitwise_and(x, x), k)
"""
    entry = _validated_migration(tmp_path, source, "0.5.0b1")
    assert "shift(" not in entry.rewrite.source
    original = _deploy(entry.path, source, "0.3.10")
    migrated = _deploy(entry.path, entry.rewrite.source, "0.5.0b1")
    for k in (-1, 1):
        assert _call(original, "f(uint256,int256)", 240, k) == _call(
            migrated, "f(uint256,int256)", 240, k
        )


def test_shift_carries_compiler_types_only_through_unrelated_bitwise_edits(tmp_path: Path) -> None:
    source = """# @version 0.3.10

@external
@pure
def f(x: uint256, n: uint256, use_bitwise: bool) -> bool:
    y: uint256 = bitwise_and(x, x)
    if use_bitwise:
        return shift(bitwise_and(y, y), unsafe_sub(n, 1)) > 0
    return shift(1, unsafe_sub(n, 1)) > 0

@external
@pure
def folded() -> uint256:
    return shift(bitwise_and(3, 1), 2)
"""
    entry = _validated_migration(tmp_path, source, "0.5.0b1")
    retained = "shift((y & y), unsafe_sub(n, 1))"
    assert entry.rewrite.source.count("shift(") == 1
    assert retained in entry.rewrite.source
    assert sum(diag.rule == "VYD012" for diag in entry.rewrite.diagnostics) == 1
    original = _deploy(entry.path, source, "0.3.10")
    migrated = _deploy(entry.path, entry.rewrite.source, "0.5.0b1")
    for deployment in (original, migrated):
        assert _call(deployment, "f(uint256,uint256,bool)", 1, 256, 0) == 1
        assert _call(deployment, "f(uint256,uint256,bool)", 1, 256, 1) == 1
        assert _call(deployment, "folded()") == 4

    entry.path.write_text(source)
    for select, ignore in (
        (frozenset({"VYD012"}), frozenset()),
        (frozenset(), frozenset({"VY110"})),
    ):
        config = Config(paths=(entry.path,), target_version="0.5.0b1", select=select, ignore=ignore)
        request = engine.bounded_migration_request(entry.path, source, config)
        rewrite = engine.prepare_migrations([request], config).files[0].rewrite
        assert sum(diag.rule == "VYD012" for diag in rewrite.diagnostics) == 1
        assert "shift(bitwise_and(y, y), unsafe_sub(n, 1))" in rewrite.source
        assert not any(fix.rule == "VY110" for fix in rewrite.fixes)
        if select:
            assert rewrite.source == source
        else:
            assert "shift(1, unsafe_sub(n, 1))" not in rewrite.source


@pytest.mark.parametrize(
    ("value", "folded"),
    [("C", 1), ("C + 1", 2), ("1 - 2 + 3", 2), ("uint256_addmod(1, 2, 5)", 3)],
)
def test_shift_preserves_compiler_coercion_of_folded_value(
    tmp_path: Path, value: str, folded: int,
) -> None:
    source = f"""# @version 0.3.10
C: constant(int256) = min(1, 2)

@external
@pure
def f(n: uint256) -> uint256:
    return shift({value}, unsafe_sub(n, 1))
"""
    entry = _validated_migration(tmp_path, source, "0.5.0b1")
    assert "shift(" not in entry.rewrite.source
    original = _deploy(entry.path, source, "0.3.10")
    migrated = _deploy(entry.path, entry.rewrite.source, "0.5.0b1")
    for n in (0, 1, 2, 255, 256):
        expected = _legacy_shift(folded, n - 1)
        assert [_outcome(d, "f(uint256)", n) for d in (original, migrated)] == [expected, expected]


def test_shift_diagnoses_a_folded_subexpression_it_cannot_carry(tmp_path: Path) -> None:
    source = """# @version 0.3.10
@external
@pure
def f(x: uint256, n: uint256) -> uint256:
    return shift(x, unsafe_sub(n, abs(-2)))
"""
    path = tmp_path / "entry.vy"
    path.write_text(source)
    config = Config(paths=(path,), target_version="0.5.0b1")
    request = engine.bounded_migration_request(path, source, config)
    entry = engine.prepare_migrations([request], config).files[0]
    assert entry.source_compile.status == "passed"
    assert "shift(x, unsafe_sub(n, abs(-2)))" in entry.rewrite.source
    assert any(diag.rule == "VYD012" for diag in entry.rewrite.diagnostics)


@pytest.mark.parametrize("separator", ["", "\\\n        "])
def test_shift_preserves_an_interface_method_named_shift(tmp_path: Path, separator: str) -> None:
    entry = _validated_migration(tmp_path, f"""# @version 0.3.10
interface Remote:
    def shift(a: uint256, b: int256) -> uint256: view

@external
@view
def f(r: address, x: uint256, k: int256, flag: bool) -> uint256:
    return Remote(r).{separator}shift(x, (k if flag else 1))
""", "0.5.0b1")
    assert f"staticcall Remote(r).{separator}shift(x, (k if flag else 1))" in entry.rewrite.source
    assert not any(diag.rule == "VYD012" for diag in entry.rewrite.diagnostics)


def test_shift_diagnoses_a_folded_operand_without_matching_evidence(tmp_path: Path) -> None:
    source = """# @version 0.3.10
@external
@pure
def f(x: uint256, k: uint256, flag: bool) -> uint256:
    return shift(bitwise_and(x, x), (k if flag else abs(-2)))
"""
    path = tmp_path / "entry.vy"
    path.write_text(source)
    config = Config(paths=(path,), target_version="0.5.0b1")
    request = engine.bounded_migration_request(path, source, config)
    entry = engine.prepare_migrations([request], config).files[0]
    assert entry.source_compile.status == "passed"
    assert "shift((x & x), (k if flag else abs(-2)))" in entry.rewrite.source
    assert any(diag.rule == "VYD012" for diag in entry.rewrite.diagnostics)


def test_shift_diagnoses_folded_bounds_when_the_amount_is_edited(tmp_path: Path) -> None:
    source = """# @version 0.3.10
@external
@pure
def f(n: uint256, m: uint256) -> bool:
    return shift(min_value(int256) + max_value(int256) + 2, n if bitwise_and(m, m) != 0 else 0) > 0
"""
    entry = _validated_migration(tmp_path, source, "0.5.0b1")
    assert "shift(min_value(int256) + max_value(int256) + 2," in entry.rewrite.source
    assert any(diag.rule == "VYD012" for diag in entry.rewrite.diagnostics)
    original = _deploy(entry.path, source, "0.3.10")
    assert _call(original, "f(uint256,uint256)", 255, 1) == 1


@pytest.mark.parametrize(("operands", "expected"), [
    ("(x if unsafe_add(C, 1 if flag else 0) == 0 else y), k", 10),
    ("x, (k if unsafe_add(C, 1 if flag else 0) == 0 else 0)", 3),
])
def test_shift_keeps_constant_width_without_compiler_evidence(
    tmp_path: Path, operands: str, expected: int,
) -> None:
    source = f"""# @version 0.4.1
C: constant(uint256) = 255

@external
@pure
def f(x: uint256, y: uint256, k: uint8, flag: bool) -> uint256:
    return shift({operands})
"""
    entry = _validated_migration(tmp_path, source, "0.4.3")
    assert f"shift({operands})" in entry.rewrite.source
    assert any(diag.rule == "VYD012" for diag in entry.rewrite.diagnostics)
    original = _deploy(entry.path, source, "0.4.1")
    migrated = _deploy(entry.path, entry.rewrite.source, "0.4.3")
    for deployment in (original, migrated):
        assert _call(deployment, "f(uint256,uint256,uint8,bool)", 3, 5, 1, 1) == expected



def test_shift_diagnoses_unevaluated_constant_after_amount_edit(tmp_path: Path) -> None:
    source = """# @version 0.3.10
C: constant(int256) = min(1, 2)

@external
@pure
def f(k: uint8, m: uint256) -> bool:
    return shift(C, k if bitwise_and(m, m) != 0 else 0) > 0
"""
    entry = _validated_migration(tmp_path, source, "0.5.0b1")
    assert "shift(C, k if (m & m) != 0 else 0)" in entry.rewrite.source
    assert any(diag.rule == "VYD012" for diag in entry.rewrite.diagnostics)
    original = _deploy(entry.path, source, "0.3.10")
    assert _call(original, "f(uint8,uint256)", 255, 1) == 1



def test_shift_diagnoses_inverted_constant_without_compiler_evidence(tmp_path: Path) -> None:
    source = """# @version 0.4.1
C: constant(uint256) = 0

@external
@pure
def f(x: uint256, k: uint256) -> uint256:
    return shift(x, k >> (~C))
"""
    entry = _validated_migration(tmp_path, source, "0.4.3")
    assert "shift(x, k >> (~C))" in entry.rewrite.source
    assert any(diag.rule == "VYD012" for diag in entry.rewrite.diagnostics)
    original = _deploy(entry.path, source, "0.4.1")
    migrated = _deploy(entry.path, entry.rewrite.source, "0.4.3")
    for deployment in (original, migrated):
        assert _call(deployment, "f(uint256,uint256)", 3, 5) == 3



def test_shift_diagnoses_constant_in_nested_shift_distance(tmp_path: Path) -> None:
    source = """# @version 0.4.1
C: constant(uint256) = 255

@external
@pure
def f(x: uint256, k: uint256, flag: bool) -> uint256:
    return shift(x, k << (C + (1 if flag else 0)))
"""
    entry = _validated_migration(tmp_path, source, "0.4.3")
    assert "shift(x, k << (C + (1 if flag else 0)))" in entry.rewrite.source
    assert any(diag.rule == "VYD012" for diag in entry.rewrite.diagnostics)
    original = _deploy(entry.path, source, "0.4.1")
    migrated = _deploy(entry.path, entry.rewrite.source, "0.4.3")
    for deployment in (original, migrated):
        assert _call(deployment, "f(uint256,uint256,bool)", 3, 5, 1) == 3


@pytest.mark.parametrize("declaration", [
    "C: constant(uint256) = min(255, 256)",
    "(C): constant(uint256) = min(255, 256)",
    "C: constant (uint256) = min(255, 256)",
])
@pytest.mark.parametrize(("amount", "edited_amount", "expected"), [
    (
        "k if unsafe_add(C, 1 if flag and bitwise_and(x, x) > 0 else 0) == 0 else 0",
        "k if unsafe_add(C, 1 if flag and (x & x) > 0 else 0) == 0 else 0",
        6,
    ),
    (
        "k << unsafe_add(C, bitwise_and(x, x) % 2)",
        "k << unsafe_add(C, (x & x) % 2)",
        3,
    ),
])
def test_shift_diagnoses_unevaluated_constant_in_complex_amount(
    tmp_path: Path, declaration: str, amount: str, edited_amount: str, expected: int,
) -> None:
    source = f"""# @version 0.3.10
{declaration}

@external
@pure
def f(x: uint256, k: uint256, flag: bool) -> uint256:
    return shift(x, {amount})
"""
    entry = _validated_migration(tmp_path, source, "0.4.3")
    assert f"shift(x, {edited_amount})" in entry.rewrite.source
    assert any(diag.rule == "VYD012" for diag in entry.rewrite.diagnostics)
    original = _deploy(entry.path, source, "0.3.10")
    assert _call(original, "f(uint256,uint256,bool)", 3, 1, 1) == expected


def test_shift_does_not_infer_a_bare_name_from_storage(tmp_path: Path) -> None:
    source = """# @version 0.4.1
k: uint8

@external
@pure
def f(x: uint256, n: uint256) -> uint256:
    (k): uint256 = n
    return shift(x, k)
"""
    entry = _validated_migration(tmp_path, source, "0.4.3")
    assert "shift(x, k)" in entry.rewrite.source
    assert any(diag.rule == "VYD012" for diag in entry.rewrite.diagnostics)
    original = _deploy(entry.path, source, "0.4.1")
    migrated = _deploy(entry.path, entry.rewrite.source, "0.4.3")
    for deployment in (original, migrated):
        assert _call(deployment, "f(uint256,uint256)", 4, 2**256 - 1) == 2


def test_shift_amount_conversions_and_signs_preserve_executed_results(tmp_path):
    deployments = _migration_pair(tmp_path, """# @version 0.3.10
@external
@pure
def signed_cast(x: uint256, n: int256) -> uint256:
    return shift(x, convert(n, int128))

@external
@pure
def unsigned_cast(x: uint256, n: uint256) -> uint256:
    return shift(x, convert(n, int128))

@external
@pure
def negated_cast(x: uint256, n: uint256) -> uint256:
    return shift(x, -convert(n, int128))

@external
@pure
def local_offset(x: uint256, n: int128) -> uint256:
    offset: int128 = -8 * n
    return shift(x, offset)

@external
@pure
def negated_offset(x: uint256, n: int128) -> uint256:
    offset: int128 = -8 * n
    return shift(x, -offset)

@external
@pure
def signed_loop(x: uint256) -> uint256:
    total: uint256 = 0
    for i in range(-1, 3):
        total += shift(x, -8 * i)
    return total

@external
@pure
def high_constant(x: uint256) -> uint256:
    return shift(x, 115792089237316195423570985008687907853269984665640564039457584007913129639935)

@external
@pure
def conditional_value(x: uint256, n: uint256) -> uint256:
    return shift(x if n == 0 else n, 1)
""")
    cases = (
        ("signed_cast(uint256,int256)", (-2**127 - 1, -2**127, -7, 0, 7, 2**127 - 1, 2**127)),
        ("unsigned_cast(uint256,uint256)", (0, 7, 2**127 - 1, 2**127, 2**256 - 1)),
        ("negated_cast(uint256,uint256)", (0, 7, 2**127 - 1, 2**127, 2**256 - 1)),
        ("local_offset(uint256,int128)", (-2**127, -7, 0, 7, 2**127 - 1)),
        ("negated_offset(uint256,int128)", (-2**127, -7, 0, 7, 2**127 - 1)),
    )
    for signature, amounts in cases:
        for n in amounts:
            actual = [_outcome(d, signature, 2**256 - 1, n) for d in deployments]
            assert actual[0] == actual[1], (signature, n, actual)
    for x in (0, 1, 255):
        expected = (x << 8) + x + (x >> 8) + (x >> 16)
        assert [_call(d, "signed_loop(uint256)", x) for d in deployments] == [expected, expected]
        assert [_call(d, "high_constant(uint256)", x) for d in deployments] == [x >> 1, x >> 1]
        assert [_call(d, "conditional_value(uint256,uint256)", x, 0) for d in deployments] == [
            x << 1, x << 1
        ]


def test_interface_widening_changes_accepted_returns_and_requires_aggressive(tmp_path):
    source = """#pragma version 0.4.3
interface IFoo:
    def data() -> Bytes[1]: view

implements: IFoo

@external
@view
def data() -> Bytes[5]:
    return b"abcde"

@external
@view
def read(other: address) -> uint256:
    return len(staticcall IFoo(other).data())
"""
    default = apply_rules(source, Config(paths=(tmp_path,), target_version="0.5.0a3"))
    assert "def data() -> Bytes[1]: view" in default.source
    assert any(diag.rule == "VYD019" for diag in default.diagnostics)
    aggressive = apply_rules(
        source, Config(paths=(tmp_path,), target_version="0.5.0a3", aggressive=True)
    )
    path = tmp_path / "entry.vy"
    original = _deploy(path, source, "0.4.3")
    migrated = _deploy(path, aggressive.source, "0.5.0a3")
    with pytest.raises(TransactionFailed):
        _call(original, "read(address)", int(original[2], 16))
    assert _call(migrated, "read(address)", int(migrated[2], 16)) == 5


def test_shift_preserves_legacy_constant_coercion(tmp_path):
    source = """# @version 0.2.12
WIDTH: constant(int128) = 8

@external
@pure
def f(x: uint256, n: uint256) -> uint256:
    return shift(x, -WIDTH * convert(n, int256))
"""
    rewritten = apply_rules(source, Config(paths=(tmp_path,), target_version="0.4.3"))
    path = tmp_path / "entry.vy"
    original = _deploy(path, source, "0.2.12")
    migrated = _deploy(path, rewritten.source, "0.4.3")
    for n in (0, 1, 7, 31, 32, 2**255 - 1, 2**255):
        actual = [_outcome(d, "f(uint256,uint256)", 2**256 - 1, n) for d in (original, migrated)]
        assert actual[0] == actual[1], (n, actual)


def test_internal_guard_rejects_reentrant_callback(tmp_path):
    deployments = _migration_pair(tmp_path, """# @version 0.3.10
@external
def f(n: uint256) -> bool:
    return self._guard(n)

@internal
@nonreentrant("lock")
def _guard(n: uint256) -> bool:
    if n == 0:
        return True
    return raw_call(self, concat(method_id("f(uint256)"), empty(bytes32)), revert_on_failure=False)
""")
    assert [_call(d, "f(uint256)", 1) for d in deployments] == [0] * 2


def test_raw_call_preserves_literal_payload(tmp_path):
    deployments = _migration_pair(tmp_path, """# @version 0.3.10
@external
def f() -> uint256:
    return convert(raw_call(self, b"outsize=", max_outsize=32), uint256)

@external
def __default__() -> uint256:
    return len(msg.data)
""")
    assert [_call(d, "f()") for d in deployments] == [8] * 2


def test_blueprint_factory_preserves_headerless_child_creation(tmp_path):
    deployments = _migration_pair(tmp_path, """# @version 0.3.10
#pragma evm-version shanghai
@external
def make(blueprint: address) -> address:
    return create_from_blueprint(
        blueprint  # This legacy blueprint uses code_offset zero.
    )
""")
    # Deploy a blueprint whose runtime is itself initcode for a one-byte STOP contract.
    # Its byte at offset 3 is an invalid opcode, so starting there reverts.
    blueprint_initcode = "0x600d600c600039600d6000f3" + "6001600c60003960016000f300"
    for vm, sender, factory in deployments:
        deploy = vm.send_transaction({"from": sender, "gas": 300_000, "data": blueprint_initcode})
        receipt = vm.get_transaction_receipt(deploy)
        assert receipt["status"] == 1
        blueprint = int(receipt["contract_address"], 16)
        call = {
            "from": sender, "to": factory, "gas": 300_000,
            "data": _calldata("make(address)", (blueprint,)),
        }
        child = "0x" + vm.call(call)[-40:]
        assert vm.get_transaction_receipt(vm.send_transaction(call))["status"] == 1
        assert vm.get_code(child) == "0x00"


def test_bitwise_operators_preserve_operand_grouping(tmp_path):
    deployments = _migration_pair(tmp_path, """# @version 0.3.10
@external
@pure
def f(x: uint256, y: uint256) -> uint256:
    return bitwise_not(x + y)

@external
@pure
def both(x: uint256, y: uint256) -> uint256:
    return bitwise_and(x | y, x | 4)
""")
    assert [_call(d, "f(uint256,uint256)", 1, 2) for d in deployments] == [-4] * 2
    assert [_call(d, "both(uint256,uint256)", 1, 2) for d in deployments] == [1] * 2


def test_boundary_folding_respects_modulo_precedence(tmp_path):
    deployments = _migration_pair(tmp_path, """# @version 0.3.10
@external
@pure
def f() -> int128:
    return 2**127 - 1 % 2
""")
    assert [_call(d, "f()") for d in deployments] == [2**127 - 1] * 2


def test_array_comparison_evaluates_index_once(tmp_path):
    deployments = _migration_pair(tmp_path, """# @version 0.3.1
items: uint256[2][2]
num: uint256
@internal
def idx() -> uint256:
    self.num += 1
    return 0
@external
def f(skip: bool) -> uint256:
    assert skip or self.items[self.idx()] == empty(uint256[2])
    return self.num
""")
    for skip, calls in ((True, 0), (False, 1)):
        assert [_call(d, "f(bool)", skip) for d in deployments] == [calls] * 2


def test_shift_amount_uses_current_branch_type(tmp_path):
    deployments = _migration_pair(tmp_path, """# @version 0.3.10
@external
@pure
def f(x: uint256, n: uint256, wide: bool) -> uint256:
    if wide:
        amount: uint256 = n
        return shift(x, amount + 0)
    else:
        amount: uint8 = 1
        return shift(x, amount)
""")
    for wide, expected in ((True, 8), (False, 32)):
        assert [
            _call(d, "f(uint256,uint256,bool)", 16, 2**256 - 1, wide) for d in deployments
        ] == [expected] * 2


def test_method_id_preserves_all_32_bytes(tmp_path):
    deployments = _migration_pair(tmp_path, """# @version 0.3.1
@external
@pure
def f(data: bytes32) -> bool:
    return data == method_id("transfer(address,uint256)", output_type=bytes32)
""")
    selector = int.from_bytes(keccak(text="transfer(address,uint256)")[:4], "big")
    for word in (selector, selector << 224, selector << 224 | 1, 0):
        assert [_call(d, "f(bytes32)", word) for d in deployments] == [int(word == selector)] * 2


def test_max_length_array_to_mapping_blocks_write(tmp_path):
    path = tmp_path / "entry.vy"
    source = """# @version 0.3.7
slots: public(uint256[max_value(uint256)])
@external
def write(i: uint256, x: uint256):
    self.slots[i] = x
"""
    path.write_text(source)
    config = Config(paths=(path,), target_version="0.4.3", aggressive=True)
    batch = engine.prepare_migrations([engine.bounded_migration_request(path, source, config)], config)
    decision = engine.validate_migrations(batch, config)
    report = batch.files[0].report
    assert report.source_compile == report.target_compile == "passed"
    assert report.abi_equal and report.method_ids_equal
    assert report.storage_layout_equal is False
    assert [blocker.code for blocker in decision.blockers] == ["storage_layout_changed"]


def test_positional_imported_custom_error_preserves_revert_payload(tmp_path):
    (tmp_path / "errors.vy").write_text(
        "#pragma version >=0.5.0b1\nerror InsufficientBalance:\n"
        "    available: uint256\n    required: uint256\n"
    )
    source = """#pragma version 0.5.0b1
import errors

@external
def withdraw(amount: uint256):
    # The fullwidth "a" binds to the same name and occupies three UTF-8 bytes.
    assert \uff41mount == 0, errors.InsufficientBalance(
        (self.balance),  # observed balance
        amount,
    )

@external
def observe(amount: uint256) -> Bytes[68]:
    ok: bool = False
    data: Bytes[68] = b""
    ok, data = raw_call(
        self, concat(method_id("withdraw(uint256)"), convert(amount, bytes32)),
        max_outsize=68, revert_on_failure=False,
    )
    assert not ok
    return data
"""
    path = tmp_path / "entry.vy"
    path.write_text(source)
    config = Config(paths=(path,), target_version="0.5.0b2")
    batch = engine.prepare_migrations([engine.bounded_migration_request(path, source, config)], config)
    assert engine.validate_migrations(batch, config).status == "passed", batch.reports
    migration = batch.files[0]
    assert "available=(self.balance),  # observed balance" in migration.rewrite.source
    assert "required=amount," in migration.rewrite.source

    selector = keccak(text="InsufficientBalance(uint256,uint256)")[:4]
    for code, version in ((source, "0.5.0b1"), (migration.rewrite.source, "0.5.0b2")):
        vm, sender, address = _deploy(path, code, version)
        result = vm.call({"from": sender, "to": address, "data": _calldata("observe(uint256)", (37,))})
        expected = selector + bytes(32) + (37).to_bytes(32, "big")
        header = (32).to_bytes(32, "big") + len(expected).to_bytes(32, "big")
        assert bytes.fromhex(result[2:]) == header + expected.ljust(96, b"\0")


def test_beta_factory_deploys_forwarder_after_explicit_opt_in(tmp_path):
    path = tmp_path / "factory.vy"
    source = """# @version 0.1.0b8
@public
def child(target: address) -> address:
    return create_with_code_of(target)
"""
    migrated = apply_rules(source, Config(paths=(path,), aggressive=True))
    for code, version in ((source, "0.1.0b8"), (migrated.source, "0.4.3")):
        vm, sender, address = _deploy(path, code, version)
        message = {
            "from": sender, "to": address, "gas": 1_000_000,
            "data": _calldata("child(address)", (int(address, 16),)),
        }
        child = "0x" + vm.call(message)[-40:]
        assert vm.get_transaction_receipt(vm.send_transaction(message))["status"] == 1
        child_code = vm.get_code(child)
        assert address[2:].lower() in child_code.lower()
        assert child_code != vm.get_code(address)


def test_stateless_initializer_removal_preserves_embedded_nonreentrancy_pragma(
    tmp_path: Path,
) -> None:
    path = tmp_path / "main.vy"
    (tmp_path / "lib.vy").write_text("#pragma version >=0.5.0b1\nX: constant(uint256) = 1\n")
    source = """#pragma version 0.5.0b1
import lib
initializes: (
    #pragma nonreentrancy on
    lib
)

@internal
@nonreentrant
def keep_lock_slot():
    pass

@external
def probe() -> bool:
    return raw_call(self, method_id("ping()"), revert_on_failure=False)

@external
def ping():
    pass
"""
    path.write_text(source)
    config = Config(
        paths=(path,),
        target_version="0.5.0b2",
        source_snapshot=compiler.resolve_import_closure({path: source}),
    )
    result = apply_rules(source, config, path)
    assert any(fix.rule == "VY126" for fix in result.fixes)
    original_compile = compiler.compile_source_file(path, config, "0.5.0b1")
    migrated_compile = compiler.compile_target_source(path, result.source, config)
    assert original_compile.status == migrated_compile.status == "passed"
    assert compiler.compare_artifacts(original_compile, migrated_compile) == (True, True, True)

    original = _deploy(path, source, "0.5.0b1")
    migrated = _deploy(path, result.source, "0.5.0b2")
    assert _call(original, "probe()") == 0
    assert _call(migrated, "probe()") == 0
