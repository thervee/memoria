// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {Ownable} from "@openzeppelin/contracts/access/Ownable.sol";
import {Pausable} from "@openzeppelin/contracts/utils/Pausable.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";

/// @title MemoriaOTCEscrow
/// @notice A fixed-price $MEMORIA buyback on Robinhood Chain. Whitelisted wallets sell up to
/// their allocation of $MEMORIA for USDG held here: the $MEMORIA goes to the treasury and the
/// USDG to the seller, in the same transaction. The owner funds the escrow by sending it USDG,
/// sets each wallet's allocation, and can pause, reprice (only while paused) and withdraw.
contract MemoriaOTCEscrow is Ownable, Pausable, ReentrancyGuard {
    using SafeERC20 for IERC20;

    /// @notice $MEMORIA (18 decimals): 0xc84b411cae3b86eec20e9699256be7c43b17bd35 on Robinhood Chain.
    IERC20 public immutable memoria;
    /// @notice USDG (6 decimals): 0x5fc5360D0400a0Fd4f2af552ADD042D716F1d168 on Robinhood Chain.
    IERC20 public immutable usdg;

    /// @notice Most $MEMORIA bought back in all: 50,000,000 (5% of supply) to start.
    uint256 public totalCap = 50_000_000e18;
    /// @notice USDG (6 decimals) paid per 1,000,000 $MEMORIA: 12_000_000 = 12.000000 USDG.
    uint256 public usdgPerMillionMemoria = 12_000_000;
    /// @notice Where sold $MEMORIA goes. The owner, to start.
    address public treasury;

    /// @notice Most $MEMORIA each wallet may sell in all (0: not whitelisted).
    mapping(address => uint256) public allocation;
    /// @notice $MEMORIA each wallet has sold so far.
    mapping(address => uint256) public sold;
    /// @notice $MEMORIA bought back so far, from every wallet.
    uint256 public totalSold;

    /// @dev 1,000,000 $MEMORIA in its smallest units (1e6 * 1e18).
    uint256 private constant ONE_MILLION_MEMORIA = 1e24;

    event Sold(address indexed seller, uint256 memoriaAmount, uint256 usdgOut);
    event WhitelistSet(address indexed wallet, uint256 maxMemoria);
    event PriceSet(uint256 usdgPerMillionMemoria);
    event TreasurySet(address indexed treasury);
    event TotalCapSet(uint256 totalCap);
    event USDGWithdrawn(address indexed to, uint256 amount);

    error ZeroAmount();
    error OverAllocation(uint256 remaining);
    error OverTotalCap(uint256 remaining);
    error PayoutTooSmall();
    error NotEnoughUSDG(uint256 available);
    error ZeroAddress();
    error LengthMismatch();
    error CapBelowSold(uint256 totalSold);

    constructor(address memoria_, address usdg_) Ownable(msg.sender) {
        if (memoria_ == address(0) || usdg_ == address(0)) revert ZeroAddress();
        memoria = IERC20(memoria_);
        usdg = IERC20(usdg_);
        treasury = msg.sender;
    }

    /// @notice USDG (6 decimals) paid for `memoriaAmount` $MEMORIA at the current price,
    /// rounded down.
    function quote(uint256 memoriaAmount) public view returns (uint256) {
        return (memoriaAmount * usdgPerMillionMemoria) / ONE_MILLION_MEMORIA;
    }

    /// @notice How much more $MEMORIA `wallet` may sell now (its allocation left, within
    /// what's left of the total cap).
    function remaining(address wallet) external view returns (uint256) {
        uint256 mine = allocation[wallet] > sold[wallet] ? allocation[wallet] - sold[wallet] : 0;
        uint256 all = totalCap > totalSold ? totalCap - totalSold : 0;
        return mine < all ? mine : all;
    }

    /// @notice Sell `memoriaAmount` $MEMORIA (approved to this contract first) for USDG.
    function sell(uint256 memoriaAmount) external whenNotPaused nonReentrant {
        if (memoriaAmount == 0) revert ZeroAmount();
        uint256 already = sold[msg.sender];
        if (already + memoriaAmount > allocation[msg.sender]) {
            revert OverAllocation(allocation[msg.sender] > already ? allocation[msg.sender] - already : 0);
        }
        if (totalSold + memoriaAmount > totalCap) {
            revert OverTotalCap(totalCap > totalSold ? totalCap - totalSold : 0);
        }
        uint256 usdgOut = (memoriaAmount * usdgPerMillionMemoria) / ONE_MILLION_MEMORIA;
        if (usdgOut == 0) revert PayoutTooSmall();
        uint256 available = usdg.balanceOf(address(this));
        if (available < usdgOut) revert NotEnoughUSDG(available);

        sold[msg.sender] = already + memoriaAmount;
        totalSold += memoriaAmount;

        memoria.safeTransferFrom(msg.sender, treasury, memoriaAmount);
        usdg.safeTransfer(msg.sender, usdgOut);
        emit Sold(msg.sender, memoriaAmount, usdgOut);
    }

    // ---------- owner ----------

    /// @notice Let `wallet` sell up to `maxMemoria` $MEMORIA in all (0 removes it).
    function setWhitelist(address wallet, uint256 maxMemoria) external onlyOwner {
        _setWhitelist(wallet, maxMemoria);
    }

    function setWhitelistBatch(address[] calldata wallets, uint256[] calldata maxMemoria)
        external
        onlyOwner
    {
        if (wallets.length != maxMemoria.length) revert LengthMismatch();
        for (uint256 i = 0; i < wallets.length; i++) {
            _setWhitelist(wallets[i], maxMemoria[i]);
        }
    }

    /// @notice Change the price. Only while paused, so no sale is in flight at the old one.
    function setPrice(uint256 newUsdgPerMillionMemoria) external onlyOwner whenPaused {
        if (newUsdgPerMillionMemoria == 0) revert ZeroAmount();
        usdgPerMillionMemoria = newUsdgPerMillionMemoria;
        emit PriceSet(newUsdgPerMillionMemoria);
    }

    function setTreasury(address newTreasury) external onlyOwner {
        if (newTreasury == address(0)) revert ZeroAddress();
        treasury = newTreasury;
        emit TreasurySet(newTreasury);
    }

    /// @notice Change the total cap (never below what's already been bought back).
    function setTotalCap(uint256 newCap) external onlyOwner {
        if (newCap < totalSold) revert CapBelowSold(totalSold);
        totalCap = newCap;
        emit TotalCapSet(newCap);
    }

    function pause() external onlyOwner {
        _pause();
    }

    function unpause() external onlyOwner {
        _unpause();
    }

    /// @notice Take `amount` USDG out of the escrow, to `to`.
    function withdrawUSDG(uint256 amount, address to) external onlyOwner nonReentrant {
        if (to == address(0)) revert ZeroAddress();
        if (amount == 0) revert ZeroAmount();
        usdg.safeTransfer(to, amount);
        emit USDGWithdrawn(to, amount);
    }

    function _setWhitelist(address wallet, uint256 maxMemoria) private {
        if (wallet == address(0)) revert ZeroAddress();
        allocation[wallet] = maxMemoria;
        emit WhitelistSet(wallet, maxMemoria);
    }
}
