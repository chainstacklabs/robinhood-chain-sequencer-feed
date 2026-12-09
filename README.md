<img width="1200" alt="Labs" src="https://user-images.githubusercontent.com/99700157/213291931-5a822628-5b8a-4768-980d-65f324985d32.png">

<p>
 <h3 align="center">Chainstack is the leading suite of services connecting developers with Web3 infrastructure</h3>
</p>

<p align="center">
  • <a target="_blank" href="https://chainstack.com/?utm_source=github&utm_medium=referral&utm_campaign=robinhood-chain-sequencer-feed">Homepage</a> •
  <a target="_blank" href="https://chainstack.com/protocols/?utm_source=github&utm_medium=referral&utm_campaign=robinhood-chain-sequencer-feed">Supported protocols</a> •
  <a target="_blank" href="https://chainstack.com/blog/?utm_source=github&utm_medium=referral&utm_campaign=robinhood-chain-sequencer-feed">Chainstack blog</a> •
  <a target="_blank" href="https://docs.chainstack.com/reference/blockchain-apis?utm_source=github&utm_medium=referral&utm_campaign=robinhood-chain-sequencer-feed">Blockchain API reference</a> • <br> 
  • <a target="_blank" href="https://console.chainstack.com/sign-up?utm_source=github&utm_medium=referral&utm_campaign=robinhood-chain-sequencer-feed">Start for free</a> •
</p>

# Robinhood Chain sequencer feed decoder

> **Experimental.** Not for production use.

Robinhood Chain has no public mempool. The sequencer publishes every block it orders on a
WebSocket feed, with full calldata and no receipts: the feed tells what was sent, not what
happened.

`rhfeed` reads that feed, decodes the transactions, and turns calls to known trade contracts into
intents: who swaps or transfers what. It reads every Arbitrum Nitro chain the same way.

## Quick start

Requires Docker and [uv](https://docs.astral.sh/uv/getting-started/installation/).

```bash
docker compose up -d --wait relay
uv sync
uv run rhfeed
```

```
seq 20543500  2 tx
    0xd438f08d61ca9e1cd2cecabfeb9471cb79922940d7c5f61173d1340d41c08f3d  call     0x73991a25C8…  0xac9650d8
    0xd23ff04ac94df64183ed3546b70201ab15c8d0f0a19f5c673e91de592d67b8c4  call     0x65050A9b7E…  0x4d819a2a
        ↳ swap          in WETH 10000000000000000  out 0xaebf7814… min 160321143103458484898880  via steps_router
```

A transaction line is `hash · kind · to · selector`, a `↳` line is a decoded intent. If nothing
arrives, `docker compose logs relay` shows whether the relay reached the feed.

The relay is the Offchain Labs Nitro `relay` binary. The public feed rate-limits per client and
requires compression; the relay holds one connection and serves plain JSON to any number of local
clients. It does not check signatures, so add `--verify`.

## Options

| Flag | Effect |
|---|---|
| `--to ADDR` | Transactions to this contract |
| `--selector 0x…` | Calls with this 4-byte selector |
| `--sender ADDR` | Transactions signed by this address |
| `--actor ADDR` | Intents of this wallet, see [Decode](#decode) |
| `--verify` | Drop messages without a valid Robinhood Chain mainnet sequencer signature |
| `--feed URL` | Read another feed; `mainnet` and `testnet` are aliases. Default: the local relay |
| `--json` | One JSON object per block, full addresses |
| `--seconds N` | Stop after N seconds |

Repeat a filter flag to match any of its values. Different filter flags must all match.

## Decode

| Calls | Intent |
|---|---|
| ERC-20 `transfer`, `transferFrom`, `approve`; Permit2 `approve`; ETH transfer | transfer, approve |
| Uniswap V2 and V3 routers, Universal Router (V2, V3, V4 commands) | swap |
| `swap(steps[])` aggregator, Pons launchpad buy, 0x AllowanceHolder `exec` | swap |
| ERC-4337 v0.7/v0.8 `handleOps` | the intents of the inner calls |
| Relay router `permit2TransferAndMulticall`, `transferAndMulticall` | relay_fill, relay_sell |

Amounts are raw integers. Other calls give no intent.

`actor` is the wallet behind an intent when the sender is someone else: the smart account inside
an ERC-4337 bundle, or the wallet a Relay fill pays. It comes from the calldata, so only the
receipt confirms it.

Retryable tickets and ETH deposits from the parent chain come with the transaction ArbOS builds
from them (`0x69`, `0x64`), under the hash it has in the block. That hash needs the chain ID: the
feed sends it or `rhfeed` knows it for Robinhood Chain and Arbitrum One; otherwise pass
`chain_id=` to `FeedConsumer`. The auto-redeem (`0x68`) is not built.

## Use from Python

```bash
uv add git+https://github.com/chainstacklabs/robinhood-chain-sequencer-feed
```

`FeedConsumer(url).live()` yields decoded blocks; `verify=MAINNET_VERIFIER` does what `--verify`
does. Fields are decoded only when read, and `sender` costs a signature recovery, so filter on
`to_bytes` and `selector` first.

| Example | What it does |
|---|---|
| [`token_flow.py`](examples/token_flow.py) | Watches token transfers |
| [`copy_trade_signals.py`](examples/copy_trade_signals.py) | Emits a JSON signal for each trade of given wallets |
| [`replay_capture.py`](examples/replay_capture.py) | Decodes saved frames, no network |
| [`bench.py`](examples/bench.py) | Measures decode cost on your machine |
| [`local_execution/`](examples/local_execution/) | Executes feed blocks in a local EVM and compares the logs with receipts |

## Before you trade

- **A feed message is a soft confirmation.** A transaction in it can still revert. Confirm on a
  node.
- **The chain can void a transaction.** Robinhood Chain filters transactions for compliance; a
  voided one stays in its block with status `0x0` and no logs. `rhfeed.is_filtered_call(tx_hash)`
  builds the `eth_call` that checks it.
- **A message can be reorged.** `msg.reorg` is set when a sequence number repeats with a different
  block hash. A relay can hide reorgs; read `--feed mainnet` directly to see them all.

## Endpoints

| | Mainnet | Testnet |
|---|---|---|
| Sequencer feed | `wss://feed.mainnet.chain.robinhood.com` | `wss://feed.testnet.chain.robinhood.com` |

Robinhood [documents](https://docs.robinhood.com/chain/connecting) the public endpoints as
rate-limited and not for production. For receipts, logs, and state, use a node, for example
[Chainstack Robinhood Chain nodes](https://docs.chainstack.com/reference/robinhood-getting-started?utm_source=github&utm_medium=referral&utm_campaign=robinhood-chain-sequencer-feed).

A feed URL is sent as given, so a key in the path, query, or `user:pass@` works; a bearer header
does not. Logs show only the host.

## Other Arbitrum Nitro chains

Arbitrum One, Arbitrum Nova, and Orbit chains such as Elysium publish the same feed. Pass its URL:

| Chain | Feed | Chain ID | Block number |
|---|---|---|---|
| Arbitrum One | `wss://arb1.arbitrum.io/feed` | 42161 | `seq` + 22207817 |
| Arbitrum Nova | `wss://nova.arbitrum.io/feed` | 42170 | `seq` |
| Elysium mainnet | `wss://relay-elysium-mainnet.t.conduit.xyz/` | 99901 | `seq` |
| Elysium testnet | `wss://relay-elysium-testnet.t.conduit.xyz/` | 99801 | `seq` |

Conduit runs the Elysium feeds. Without a key, a client must negotiate compression, which rhfeed
does, and gets 2 connections and an hourly data budget per IP. A connection over either limit gets
`429`, and an open one is closed when the budget runs out. With a
[Conduit API key](https://docs.conduit.xyz/rpc-nodes/guides/sequencer-feed) in the path,
`wss://relay-elysium-mainnet.t.conduit.xyz/<API_KEY>`, the per-IP limits go away and feed traffic
counts toward the key's compute units. A key over its compute-unit limit, or an invalid one, gets
the keyless limits without an error.

Transaction hashes match the chain's RPC. Three things are Robinhood Chain only:

- **The relay** in `docker-compose.yml`. For another chain, change `--node.feed.input.url` and
  `--chain.id`.
- **`--verify`** knows only the Robinhood Chain mainnet signer. Leave it off elsewhere, or use
  `Verifier(chain_id, [signer])` from Python for a chain that signs its feed.
- **Compliance voiding.** `is_filtered_call` has nothing to find on other chains.
