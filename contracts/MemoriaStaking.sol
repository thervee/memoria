// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";

/// @title MemoriaStaking
/// @notice Holders lock their own $MEMORIA here to raise their Memoria limits. There are no
/// rewards. To get tokens back, a holder requests an unstake, waits out the cooldown, then
/// withdraws. The cooldown is fixed at 7 days. There is no owner or admin: nobody can change
/// the rules, or move, freeze or take anyone else's tokens.
/// @dev Tokens sent straight to this contract (not through stake) are not counted for anyone
/// and cannot be recovered: there is no rescue function.
contract MemoriaStaking is ReentrancyGuard {
    using SafeERC20 for IERC20;

    /// @notice Wait between an unstake request and its withdrawal: 604800 seconds, forever.
    uint256 public constant cooldown = 7 days;
    /// @notice Most unstake requests one wallet may have open at a time (keeps withdraw cheap).
    uint256 public constant MAX_REQUESTS = 20;

    /// @notice An unstake request: `amount` can be withdrawn from `unlockAt` (a Unix time).
    struct Request {
        uint256 amount;
        uint256 unlockAt;
    }

    /// @notice $MEMORIA (18 decimals): 0xc84b411cae3b86eec20e9699256be7c43b17bd35 on Robinhood Chain.
    IERC20 public immutable token;
    /// @notice Active stake of every wallet together (requests not included).
    uint256 public totalStaked;
    /// @notice Requested and not yet withdrawn, of every wallet together.
    uint256 public totalPending;

    /// @notice Each wallet's active stake.
    mapping(address => uint256) public staked;
    mapping(address => Request[]) private _requests;

    event Staked(address indexed user, uint256 amount);
    event UnstakeRequested(address indexed user, uint256 amount, uint256 unlockAt);
    event Withdrawn(address indexed user, uint256 amount);

    error ZeroAddress();
    error ZeroAmount();
    error NotEnoughStaked(uint256 staked);
    error TooManyRequests();
    error NothingToWithdraw();

    constructor(address token_) {
        if (token_ == address(0)) revert ZeroAddress();
        token = IERC20(token_);
    }

    // ---------- holders ----------

    /// @notice Lock `amount` $MEMORIA (approved to this contract first). Only what actually
    /// arrives is credited.
    function stake(uint256 amount) external nonReentrant {
        if (amount == 0) revert ZeroAmount();
        uint256 before = token.balanceOf(address(this));
        token.safeTransferFrom(msg.sender, address(this), amount);
        uint256 received = token.balanceOf(address(this)) - before;
        if (received == 0) revert ZeroAmount();
        staked[msg.sender] += received;
        totalStaked += received;
        emit Staked(msg.sender, received);
    }

    /// @notice Start unstaking `amount`: it stops counting as stake now and can be withdrawn
    /// once the cooldown has passed.
    function requestUnstake(uint256 amount) external nonReentrant {
        if (amount == 0) revert ZeroAmount();
        uint256 mine = staked[msg.sender];
        if (amount > mine) revert NotEnoughStaked(mine);
        if (_requests[msg.sender].length >= MAX_REQUESTS) revert TooManyRequests();
        staked[msg.sender] = mine - amount;
        totalStaked -= amount;
        totalPending += amount;
        uint256 unlockAt = block.timestamp + cooldown;
        _requests[msg.sender].push(Request(amount, unlockAt));
        emit UnstakeRequested(msg.sender, amount, unlockAt);
    }

    /// @notice Withdraw every request of yours whose unlock time has passed.
    function withdraw() external nonReentrant {
        Request[] storage list = _requests[msg.sender];
        uint256 total;
        uint256 i;
        while (i < list.length) {
            if (list[i].unlockAt <= block.timestamp) {
                total += list[i].amount;
                list[i] = list[list.length - 1]; // (order doesn't matter)
                list.pop();
            } else {
                i++;
            }
        }
        if (total == 0) revert NothingToWithdraw();
        totalPending -= total;
        token.safeTransfer(msg.sender, total);
        emit Withdrawn(msg.sender, total);
    }

    // ---------- views ----------

    /// @notice `user`'s active stake.
    function stakedOf(address user) external view returns (uint256) {
        return staked[user];
    }

    /// @notice The active stake of each wallet in `users`, in the same order.
    function stakedOfMany(address[] calldata users) external view returns (uint256[] memory amounts) {
        amounts = new uint256[](users.length);
        for (uint256 i = 0; i < users.length; i++) {
            amounts[i] = staked[users[i]];
        }
    }

    /// @notice `user`'s active stake, everything requested and not yet withdrawn (pending),
    /// the part of that already unlocked (withdrawable), and the earliest unlock still to come
    /// (0 if none).
    function positionOf(address user)
        external
        view
        returns (uint256 stakedAmount, uint256 pending, uint256 withdrawable, uint256 nextUnlockAt)
    {
        stakedAmount = staked[user];
        Request[] storage list = _requests[user];
        for (uint256 i = 0; i < list.length; i++) {
            pending += list[i].amount;
            if (list[i].unlockAt <= block.timestamp) {
                withdrawable += list[i].amount;
            } else if (nextUnlockAt == 0 || list[i].unlockAt < nextUnlockAt) {
                nextUnlockAt = list[i].unlockAt;
            }
        }
    }

    /// @notice `user`'s open unstake requests (in no particular order).
    function requestsOf(address user) external view returns (Request[] memory) {
        return _requests[user];
    }
}
