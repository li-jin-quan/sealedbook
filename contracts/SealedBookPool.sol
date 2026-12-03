// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

/**
 * SealedBook sandbox market.
 *
 * Two pieces, deliberately small enough to audit in one sitting:
 *
 *   SealedToken   - minimal ERC-20 with an open mint, testnet only.
 *   SealedBookPool- constant-product AMM (x*y=k, 30 bps fee) that additionally
 *                   enforces a hard notional cap ON CHAIN.
 *
 * The cap is the point. SealedBook's agent is sandboxed off-chain by a rule
 * engine that decides PASS / HOLD / REJECT. That engine is code we wrote, and
 * code we wrote can be bypassed if the signing key leaks. So the pool repeats
 * the single most important limit itself: no swap larger than `maxSwapNotional`
 * settles, no matter who signs it. Two independent layers, one of which the
 * agent cannot argue with.
 */

contract SealedToken {
    string public name;
    string public symbol;
    uint8 public constant decimals = 18;

    uint256 public totalSupply;
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;

    event Transfer(address indexed from, address indexed to, uint256 value);
    event Approval(address indexed owner, address indexed spender, uint256 value);

    constructor(string memory name_, string memory symbol_) {
        name = name_;
        symbol = symbol_;
    }

    /// Testnet sandbox only: anyone may mint. Never deploy this on a real chain.
    function mint(address to, uint256 amount) external {
        totalSupply += amount;
        balanceOf[to] += amount;
        emit Transfer(address(0), to, amount);
    }

    function approve(address spender, uint256 amount) external returns (bool) {
        allowance[msg.sender][spender] = amount;
        emit Approval(msg.sender, spender, amount);
        return true;
    }

    function transfer(address to, uint256 amount) external returns (bool) {
        _move(msg.sender, to, amount);
        return true;
    }

    function transferFrom(address from, address to, uint256 amount) external returns (bool) {
        uint256 allowed = allowance[from][msg.sender];
        require(allowed >= amount, "SEALED:ALLOWANCE");
        if (allowed != type(uint256).max) {
            allowance[from][msg.sender] = allowed - amount;
        }
        _move(from, to, amount);
        return true;
    }

    function _move(address from, address to, uint256 amount) private {
        require(balanceOf[from] >= amount, "SEALED:BALANCE");
        unchecked {
            balanceOf[from] -= amount;
        }
        balanceOf[to] += amount;
        emit Transfer(from, to, amount);
    }
}


contract SealedBookPool {
    uint256 public constant BPS = 10_000;
    uint256 public constant FEE_BPS = 30; // 0.30%, the usual constant-product fee

    SealedToken public immutable base;  // the volatile asset being quoted
    SealedToken public immutable quote; // the settlement asset (sUSD)

    /// Hard ceiling in quote units for a single swap. Immutable at deploy time
    /// so nobody — operator, agent, or attacker — can raise it after the fact.
    uint256 public immutable maxSwapNotional;

    event Seeded(uint256 baseIn, uint256 quoteIn);
    event Swap(
        address indexed trader,
        address indexed tokenIn,
        uint256 amountIn,
        uint256 amountOut,
        uint256 priceAfter,
        string reasonCode
    );
    event Refused(address indexed trader, uint256 amountIn, string reason);

    constructor(address base_, address quote_, uint256 maxSwapNotional_) {
        require(base_ != quote_, "SEALED:SAME_TOKEN");
        base = SealedToken(base_);
        quote = SealedToken(quote_);
        maxSwapNotional = maxSwapNotional_;
    }

    // ---------------------------------------------------------------- views

    function reserves() public view returns (uint256 baseReserve, uint256 quoteReserve) {
        return (base.balanceOf(address(this)), quote.balanceOf(address(this)));
    }

    /// Quote units per base unit, scaled by 1e18. This is the pool's own price,
    /// not the oracle's — the gap between the two is exactly the slippage the
    /// agent pays for trading.
    function price() public view returns (uint256) {
        (uint256 b, uint256 q) = reserves();
        if (b == 0) return 0;
        return (q * 1e18) / b;
    }

    function quoteOut(address tokenIn, uint256 amountIn) public view returns (uint256) {
        (uint256 b, uint256 q) = reserves();
        bool baseIn = tokenIn == address(base);
        uint256 rIn = baseIn ? b : q;
        uint256 rOut = baseIn ? q : b;
        if (rIn == 0 || rOut == 0) return 0;
        uint256 inWithFee = amountIn * (BPS - FEE_BPS);
        return (rOut * inWithFee) / (rIn * BPS + inWithFee);
    }

    // -------------------------------------------------------------- liquidity

    /// Pull both sides into the pool. Caller must have approved this contract.
    function seed(uint256 baseIn, uint256 quoteIn) external {
        require(baseIn > 0 && quoteIn > 0, "SEALED:ZERO_SEED");
        base.transferFrom(msg.sender, address(this), baseIn);
        quote.transferFrom(msg.sender, address(this), quoteIn);
        emit Seeded(baseIn, quoteIn);
    }

    // ------------------------------------------------------------------ trade

    /// Swap an exact input for as much output as the curve allows.
    ///
    /// `reasonCode` is the agent's own justification, copied into the event log
    /// so the on-chain record can be matched against the HCS audit entry
    /// without trusting either one alone.
    function swap(address tokenIn, uint256 amountIn, uint256 minOut, string calldata reasonCode)
        external
        returns (uint256 amountOut)
    {
        require(tokenIn == address(base) || tokenIn == address(quote), "SEALED:TOKEN");
        require(amountIn > 0, "SEALED:ZERO_IN");

        // Layer two of the guardrail. The off-chain SINGLE_CAP sits at 40 USD;
        // this immutable ceiling sits deliberately looser at 60. So the agent's
        // own policy binds first, and the chain still refuses anything wilder
        // even if the policy layer is removed or the signer is compromised.
        uint256 notional = tokenIn == address(quote) ? amountIn : (amountIn * price()) / 1e18;
        if (notional > maxSwapNotional) {
            emit Refused(msg.sender, amountIn, "SINGLE_CAP");
            revert("SEALED:SINGLE_CAP");
        }

        amountOut = quoteOut(tokenIn, amountIn);
        require(amountOut >= minOut, "SEALED:SLIPPAGE");

        bool baseIn = tokenIn == address(base);
        SealedToken(tokenIn).transferFrom(msg.sender, address(this), amountIn);
        SealedToken(baseIn ? address(quote) : address(base)).transfer(msg.sender, amountOut);

        emit Swap(msg.sender, tokenIn, amountIn, amountOut, price(), reasonCode);
    }
}
