// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.30;

interface IBalance {
    function balanceOf(address) external view returns (uint256);
}

/// Never deployed. Injected through an eth_simulateV1 state override to measure the gas of buying on one
/// constant-product pair and selling on another in a single transaction, at amounts computed beforehand.
contract RouteGasProbe {
    // stage: 1 paying the first pair failed, 2 first swap failed, 3 second swap failed, 4 completed
    function run(address quote, address buy, address sell, uint256 amountIn, uint256 baseOut, uint256 quoteOut, bool baseIsToken0)
        external
        returns (uint256 stage, uint256 received)
    {
        (bool ok,) = quote.call(abi.encodeWithSignature("transfer(address,uint256)", buy, amountIn));
        if (!ok) return (1, 0);
        // The first pair pays the second directly. A token that delivers less than baseOut fails the second swap,
        // unless that pair already holds a surplus covering the difference, so success does not prove an untaxed token.
        if (!swap(buy, baseOut, baseIsToken0, sell)) return (2, 0);
        uint256 start = IBalance(quote).balanceOf(address(this));
        if (!swap(sell, quoteOut, !baseIsToken0, address(this))) return (3, 0);
        return (4, IBalance(quote).balanceOf(address(this)) - start);
    }

    function swap(address pair, uint256 amount, bool outIsToken0, address to) private returns (bool ok) {
        (ok,) = pair.call(
            abi.encodeWithSignature(
                "swap(uint256,uint256,address,bytes)", outIsToken0 ? amount : 0, outIsToken0 ? 0 : amount, to, ""
            )
        );
    }
}
