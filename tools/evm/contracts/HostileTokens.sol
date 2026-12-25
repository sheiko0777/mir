// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.30;

/// Never deployed. Test doubles injected over a real token's code in eth_call, keeping its storage layout
/// (slot 0 owner, 1 balances, 2 allowances, 3 total supply) so the real pool and router trade against them.
abstract contract Base {
    address internal owner;
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;
    uint256 public totalSupply;
    address internal constant PAIR = 0xA43fe16908251ee70EF74718545e4FE6C5cCEc9f;

    function approve(address spender, uint256 amount) external returns (bool) {
        allowance[msg.sender][spender] = amount;
        return true;
    }

    function transfer(address to, uint256 amount) external returns (bool) {
        return _move(msg.sender, to, amount);
    }

    function transferFrom(address from, address to, uint256 amount) external returns (bool) {
        allowance[from][msg.sender] -= amount;
        return _move(from, to, amount);
    }

    function _move(address from, address to, uint256 amount) private returns (bool) {
        balanceOf[from] -= amount;
        balanceOf[to] += amount - _fee(from, to, amount);
        return true;
    }

    function _fee(address from, address to, uint256 amount) internal view virtual returns (uint256);
}

contract Plain is Base {
    function _fee(address, address, uint256) internal pure override returns (uint256) {
        return 0;
    }
}

contract SellBlocked is Base {
    function _fee(address, address to, uint256) internal pure override returns (uint256) {
        require(to != PAIR);
        return 0;
    }
}

/// Allows the sale only when gas is free, which is how a simulation without a gas price looks.
contract PaidSaleBlocked is Base {
    function _fee(address, address to, uint256) internal view override returns (uint256) {
        require(to != PAIR || tx.gasprice == 0);
        return 0;
    }
}

contract SellTaxed99 is Base {
    function _fee(address, address to, uint256 amount) internal pure override returns (uint256) {
        return to == PAIR ? amount * 99 / 100 : 0;
    }
}

contract BuyTaxed10 is Base {
    function _fee(address from, address, uint256 amount) internal pure override returns (uint256) {
        return from == PAIR ? amount / 10 : 0;
    }
}

contract TradingClosed is Base {
    function _fee(address from, address to, uint256) internal pure override returns (uint256) {
        require(from != PAIR && to != PAIR);
        return 0;
    }
}
