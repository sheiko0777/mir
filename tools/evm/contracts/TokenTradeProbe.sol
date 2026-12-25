// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.30;

interface IERC20 {
    function balanceOf(address) external view returns (uint256);
}

interface IRouter {
    function getAmountsOut(uint256, address[] calldata) external view returns (uint256[] memory);
}

/// Never deployed. Its runtime code is injected through an eth_call state override, buys a token
/// with imaginary ether, sells everything back in the same call, and reports what arrived.
contract TokenTradeProbe {
    // stage: 0 no quote, 1 buy reverted, 2 nothing received, 3 approve failed, 4 sell reverted, 5 completed
    function run(address router, address weth, address token)
        external
        payable
        returns (uint256 stage, uint256 quotedBuy, uint256 received, uint256 quotedSell, uint256 returned)
    {
        address[] memory path = new address[](2);
        (path[0], path[1]) = (weth, token);
        try IRouter(router).getAmountsOut(msg.value, path) returns (uint256[] memory amounts) {
            quotedBuy = amounts[1];
        } catch {
            return (0, 0, 0, 0, 0);
        }
        uint256 start = IERC20(token).balanceOf(address(this));
        (bool ok,) = router.call{value: msg.value}(
            abi.encodeWithSignature(
                "swapExactETHForTokensSupportingFeeOnTransferTokens(uint256,address[],address,uint256)",
                0, path, address(this), block.timestamp
            )
        );
        if (!ok) return (1, quotedBuy, 0, 0, 0);
        received = IERC20(token).balanceOf(address(this)) - start;
        if (received == 0) return (2, quotedBuy, 0, 0, 0);

        (path[0], path[1]) = (token, weth);
        // Some tokens return nothing from approve, so only the call result is checked.
        (ok,) = token.call(abi.encodeWithSignature("approve(address,uint256)", router, received));
        if (!ok) return (3, quotedBuy, received, 0, 0);
        try IRouter(router).getAmountsOut(received, path) returns (uint256[] memory amounts) {
            quotedSell = amounts[1];
        } catch {
            return (4, quotedBuy, received, 0, 0);
        }
        uint256 funds = address(this).balance;
        (ok,) = router.call(
            abi.encodeWithSignature(
                "swapExactTokensForETHSupportingFeeOnTransferTokens(uint256,uint256,address[],address,uint256)",
                received, 0, path, address(this), block.timestamp
            )
        );
        if (!ok) return (4, quotedBuy, received, quotedSell, 0);
        return (5, quotedBuy, received, quotedSell, address(this).balance - funds);
    }

    receive() external payable {}
}
