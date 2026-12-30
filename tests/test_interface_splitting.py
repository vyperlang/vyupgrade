from __future__ import annotations

from pathlib import Path

import pytest

from vyupgrade.interfaces import split_interfaces_to_vyi


@pytest.mark.parametrize("bom", ["", "\ufeff"])
def test_split_interface_import_follows_module_docstring(tmp_path: Path, bom: str) -> None:
    source = bom + '''#pragma version 0.4.3
"""
@title Example
"""

interface Token:
    def balanceOf(owner: address) -> uint256: view

@external
def f(token: Token, owner: address) -> uint256:
    return staticcall token.balanceOf(owner)
'''

    result = split_interfaces_to_vyi(source, tmp_path / "Main.vy")

    assert result.source.startswith(
        bom + '''#pragma version 0.4.3
"""
@title Example
"""

import Token
'''
    )
    assert result.generated[0].path == tmp_path / "Token.vyi"


def test_split_interface_keeps_blank_lines_inside_strings(tmp_path: Path) -> None:
    source = '''#pragma version 0.4.3

interface Foo:
    def bar() -> uint256: view

@external
@view
def f() -> uint256:
    return len("""a


""")
'''

    result = split_interfaces_to_vyi(source, tmp_path / "Main.vy")

    assert '"""a\n\n\n"""' in result.source
