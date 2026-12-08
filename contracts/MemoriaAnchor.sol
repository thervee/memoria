// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/// @title Memoria's anchors: one Merkle root per batch of memory changes.
/// @notice Memoria gathers every new memory version, delete and restore into batches (one
/// an hour, and a first "genesis" batch of the memories that existed when anchoring began),
/// and posts each batch's Merkle root here. Each post names the root before it and the
/// batch's sequence numbers, which must carry on exactly from the last batch, so once a
/// batch is posted it can't be replaced, skipped or reordered. Only the posting address set
/// when the contract is deployed can post. The contract holds no funds and has nothing to
/// change or pause: it only keeps the latest root and announces each one.
contract MemoriaAnchor {
    /// The only address allowed to post roots (Memoria's posting wallet).
    address public immutable poster;

    /// The latest root posted (zero before the first batch).
    bytes32 public lastRoot;
    /// The sequence number of the last change in the latest batch (zero before the first).
    uint64 public lastSeq;
    /// How many batches have been posted.
    uint64 public batches;

    /// One posted batch: its number (from 1), its Merkle root, the root before it, and the
    /// sequence numbers of its first and last change (count = lastSeq - firstSeq + 1).
    event Anchored(
        uint64 indexed batch,
        bytes32 indexed root,
        bytes32 previousRoot,
        uint64 firstSeq,
        uint64 lastSeq,
        uint32 count
    );

    error NotPoster();
    error WrongPreviousRoot(bytes32 expected);
    error WrongFirstSeq(uint64 expected);
    error BadBatch();

    constructor(address poster_) {
        if (poster_ == address(0)) revert NotPoster();
        poster = poster_;
    }

    /// Post the next batch's root.
    function post(bytes32 root, bytes32 previousRoot, uint64 firstSeq, uint64 lastSeq_, uint32 count)
        external
    {
        if (msg.sender != poster) revert NotPoster();
        if (previousRoot != lastRoot) revert WrongPreviousRoot(lastRoot);
        uint64 expected = lastSeq + 1;
        if (firstSeq != expected) revert WrongFirstSeq(expected);
        if (root == bytes32(0) || count == 0 || lastSeq_ < firstSeq || lastSeq_ - firstSeq + 1 != count) {
            revert BadBatch();
        }
        uint64 number = batches + 1;
        lastRoot = root;
        lastSeq = lastSeq_;
        batches = number;
        emit Anchored(number, root, previousRoot, firstSeq, lastSeq_, count);
    }
}
