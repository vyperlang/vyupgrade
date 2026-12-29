from __future__ import annotations

import pytest

from vyupgrade.rules import apply_rules


@pytest.mark.parametrize("suite", ["", "if _pool_token != ZERO_ADDRESS: ", "for i in range(1): "])
def test_legacy_interface_storage_assignment_lowers_to_address(config, suite: str) -> None:
    source = f"""# @version 0.1.0b16
contract ERC20m:
    def transfer(_to: address, _value: uint256) -> bool: modifying

token: ERC20m

@public
def __init__(_pool_token: address):
    {suite}self.token = ERC20m(_pool_token)

@public
def transfer(_to: address, _value: uint256):
    self.token.transfer(_to, _value)
"""

    result = apply_rules(source, config(target_version="0.4.3"))

    assert "token: address" in result.source
    assert "self.token = _pool_token" in result.source
    assert "ERC20m(self.token).transfer(_to, _value)" in result.source


def test_legacy_map_rewrite_handles_nested_map_type(config) -> None:
    source = """allowances: map(address, map(address, uint256))
"""

    result = apply_rules(source, config(target_version="0.2.1"))

    assert "allowances: HashMap[address, HashMap[address, uint256]]" in result.source


def test_legacy_map_rewrite_handles_subscript_map_type(config) -> None:
    source = """balances: uint256[address]
allowances: (uint256[address])[address]
id_to_token: address[uint256]
fixed_coins: address[2]
"""

    result = apply_rules(source, config(target_version="0.2.1"))

    assert "balances: HashMap[address, uint256]" in result.source
    assert "allowances: HashMap[address, HashMap[address, uint256]]" in result.source
    assert "id_to_token: HashMap[uint256, address]" in result.source
    assert "fixed_coins: address[2]" in result.source


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_legacy_interface_signature_mutability_rewrites(config, newline: str) -> None:
    example = '''"""
contract Example:
    def read() -> address: constant
"""
'''
    source = example + """contract Registry():  # external registry
    def coins(j: int128) -> address: constant

owner: public(address)

contract Token:
    def mint(_to: address, _value: uint256): modifying  # legacy method
"""
    expected = example + """interface Registry:  # external registry
    def coins(j: int128) -> address: view

owner: public(address)

interface Token:
    def mint(_to: address, _value: uint256): nonpayable  # legacy method
"""
    settings = config(target_version="0.2.1", select=frozenset({"VY206"}))

    result = apply_rules(source.replace("\n", newline), settings)

    assert result.source == expected.replace("\n", newline)
    assert apply_rules(result.source, settings).source == result.source


def test_legacy_storage_with_grouped_cast_and_trailing_comma(config) -> None:
    source = """contract Vault:
    def amount() -> uint256: constant

vault: public(Vault,)

@public
def set_vault(addr: address):
    self.vault = (Vault)(addr)
"""
    settings = config(target_version="0.3.10", select=frozenset({"VY206"}))

    result = apply_rules(source, settings)

    expected = source.replace("contract Vault:", "interface Vault:").replace(": constant", ": view")
    assert result.source == expected


def test_legacy_address_interface_type_rewrites_to_imported_interface(config) -> None:
    source = """# @version 0.1.0b4
interface Factory:
    def getExchange(token: address) -> address: view

token: address(ERC20)

@public
@constant
def balance() -> uint256:
    return self.token.balanceOf(self)

@public
@constant
def factoryAddress() -> address(Factory):
    return empty(address)
"""

    result = apply_rules(source, config(target_version="0.4.3"))

    assert "from ethereum.ercs import IERC20" in result.source
    assert "token: address" in result.source
    assert "def factoryAddress() -> address:" in result.source
    assert "staticcall IERC20(self.token).balanceOf(self)" in result.source


def test_legacy_interface_import_follows_module_docstring(config) -> None:
    source = '''# @version 0.1.0b4
"""
@title Legacy token
"""

token: address(ERC20)
'''

    result = apply_rules(source, config(target_version="0.4.3"))

    assert (
        result.source
        == '''#pragma version 0.4.3
"""
@title Legacy token
"""

from ethereum.ercs import IERC20
token: address
'''
    )


def test_legacy_interface_value_calls_rewrite_interface_payable(config) -> None:
    source = """# @version 0.1.0b4
contract Exchange():
    def ethToTokenTransferInput(min_tokens: uint256, deadline: timestamp, recipient: address) -> uint256: modifying

@public
def f(exchange_addr: address, value: uint256):
    Exchange(exchange_addr).ethToTokenTransferInput(1, block.timestamp, msg.sender, value=value)
"""

    result = apply_rules(source, config(target_version="0.4.3"))

    assert (
        "def ethToTokenTransferInput(min_tokens: uint256, deadline: uint256, recipient: address) -> uint256: payable"
        in result.source
    )
    assert "extcall Exchange(exchange_addr).ethToTokenTransferInput" in result.source


def test_legacy_interface_storage_type_rewrites_to_address_with_casts(config) -> None:
    source = """# @version 0.1.0b4
contract Factory():
    def getExchange(token: address) -> address: constant

factory: Factory

@public
@constant
def f(token: address) -> address:
    assert self.factory != ZERO_ADDRESS
    return self.factory.getExchange(token)
"""

    result = apply_rules(source, config(target_version="0.4.3"))

    assert "factory: address" in result.source
    assert "assert self.factory != empty(address)" in result.source
    assert "staticcall Factory(self.factory).getExchange(token)" in result.source
