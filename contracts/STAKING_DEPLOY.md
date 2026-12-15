# Deploying MemoriaStaking

Holders lock their own $MEMORIA in this contract to raise their Memoria limits. These steps
are for Windows PowerShell, run from the memoria folder. Nothing here is sent anywhere until
step c.

## a. Build and test

The contract is already built (`contracts/MemoriaStaking.json`). To run its tests:

```powershell
.venv\Scripts\python.exe -m pytest tests/test_staking_contract.py tests/test_deploy_staking.py
```

Every test should pass. (`.venv\Scripts\python.exe -m pytest` runs all of Memoria's tests.)

## b. Dry run

1. Open a new PowerShell window in the memoria folder.
2. Set the deploying wallet's private key **for this window only**. Type it yourself, here on
   your computer. Never paste it into a chat, an email or a file.

   ```powershell
   $env:MEMORIA_STAKING_DEPLOY_KEY = "..."
   ```

   The contract's owner is this wallet. To make another wallet the owner, also set
   `$env:MEMORIA_STAKING_OWNER = "0x..."`.
3. Run the script:

   ```powershell
   .venv\Scripts\python.exe contracts\deploy_staking.py
   ```

4. Read what it prints: the deployer's address and ETH, the owner, the token
   (0xc84b…bd35), the cooldown (7 days), and the estimated gas and cost. Nothing is sent.

The script refuses to run on any chain but Robinhood Chain (4663). It never prints the key.

## c. Deploy

1. In the same window, run it with `--send`:

   ```powershell
   .venv\Scripts\python.exe contracts\deploy_staking.py --send
   ```

2. When it asks, type `deploy` and press Enter. Anything else cancels.
3. Wait for it to finish. It reads the new contract back to check it, then prints the
   contract address, the transaction, the explorer link, the **constructor arguments** (a
   long hex line: keep it for step d) and the setting to add on the server:
   `MEMORIA_STAKING_CONTRACT=<address>`.
4. Close the PowerShell window, so the key is gone from memory.

The deploying wallet needs a little ETH on Robinhood Chain for gas: a few cents is enough
(Robinhood Chain fees are very low).

## d. Verify on the explorer

In a browser:

1. Open https://robinhoodchain.blockscout.com/contract-verification
2. Choose the **Solidity (Standard JSON input)** method.
3. Enter the contract address.
4. Pick compiler version **v0.8.28**.
5. Upload `contracts/MemoriaStaking.standard-input.json`.
6. Paste the constructor arguments hex the script printed.
7. Submit.

Then open the contract's **Code** tab and check it shows a green verified mark.

(Robinhood's own guide shows the same explorer's API, https://robinhoodchain.blockscout.com/api/,
for command-line verification tools.)

## e. First real test

1. From the owner's wallet, approve the staking contract for a very small amount (for
   example 10 $MEMORIA), then call `stake` with it.
2. Call `requestUnstake` with part of it (for example 4 $MEMORIA).
3. On the explorer's **Read contract** tab, check `stakedOf` (6 left in this example) and
   `positionOf` (staked 6, pending 4, withdrawable 0, and the unlock time 7 days from the
   request).

Amounts are in the token's smallest units: 10 $MEMORIA is 10 followed by 18 zeros.

## f. What the owner can and cannot do

The owner **can**:

- change the cooldown, between 1 and 30 days. It applies to new unstake requests only: a
  request keeps the unlock time it was made with.
- hand over ownership (two steps: the new owner must accept), or give it up.

The owner **cannot** move, freeze or take anyone's tokens. There is no pause, no rescue, no
withdrawal by the owner and no upgrade. Tokens sent straight to the contract (not through
`stake`) count for no one and can't be recovered.
