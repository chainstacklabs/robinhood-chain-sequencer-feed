"""Read frames from a Nitro relay and hand them to the decoder.

    async for msg in FeedConsumer().live():
        for tx in msg.txs:
            ...

This is deliberately thin — the relay does the work of holding the upstream
connection, and `codec` does the work of decoding. What is left is the handful of
things a bare `websockets.connect` loop still gets wrong against a relay.

**Backlog.** Every new client is replayed the relay's backlog before live messages
start, and requesting a sequence number is the only way to skip it. Measured
against a local relay carrying Robinhood Chain: a default connection is handed
~1,200 messages about two minutes old, and because the relay is local they all
arrive within ~50 ms. So the backlog costs decode time, not wall-clock time — which
is why `live()` skips decoding transactions for messages it is going to drop
anyway. Anything you *time* before the drain is history racing the present.

**Reconnects.** On reconnect we ask for the highest sequence number already seen,
which trims the replay to messages we actually missed. Once the first backlog has
drained, that replay is delivered although it is seconds old: it is what you missed,
not history. We ask for that number rather than the next one on purpose: before
v3.13.0, a Nitro relay could not find a sequence number past its tail in its lookup
map, and fell back to sending *the entire backlog* (`clientconnection.go`, "error
finding requested sequence number in backlog: sending the entire backlog instead").
From v3.13.0 such a request gets no backlog at all, but a feed you do not run may be
older. Re-requesting the last seen number is in range on every version, and costs
exactly one duplicate, which is dropped.

**Reorgs.** A re-sent sequence number is not necessarily a duplicate. Nitro has no
reorg message type at all: `addMessagesAndReorg` re-broadcasts from the reorg point, so
the replacement arrives under a sequence number you have already seen, carrying a
different `blockHash`. Comparing that hash is the only detection the protocol offers,
which is why recent hashes are kept here. A real reorg rewinds the watermark, is
counted in `stats["reorgs"]`, warns, and arrives with `msg.reorg` set; a true duplicate
is still dropped silently. Worth knowing that a relay hop destroys this signal —
`broadcastclients.go` dedups by sequence number on a 10-second window and returns the
replacement to nobody — so reorg visibility is a reason to read the sequencer feed
directly even though a relay is the better place to fan out from.

**Sender recovery on the hot path.** Never done here. `tx.sender` is lazy — ask for
it on the handful of transactions that survive your filter, not on all of them.

**Signatures.** Pass `verify=MAINNET_VERIFIER` and messages that do not carry a good
signature from the chain's sequencer key are dropped before you see them. A rejected
message does not advance the sequence watermark, so injecting one cannot make a
reconnect skip the real ones behind it. See `verify.py` for what the signature covers.

Off by default for backward compatibility only. Pointing at a relay you run is *not* a
reason to skip it: the stock `relay` binary verifies nothing. It passes `nil` for
`NewBroadcastClients`' `addrVerifier` because it has no L1 connection to resolve batch
posters with, and `DefaultFeedVerifierConfig` ships `AcceptMissing: true`, so
`verifier.go` short-circuits every signature to accepted. The relay copies `signatureV2`
through verbatim and refuses to re-sign, which is what makes end-to-end verification
work — but it means the checking has to happen here.

**Silence.** A relay that is not running, a relay whose own upstream connection is
down, a relay still replaying its backlog, and a chain that happens to be quiet all
look identical from here: no messages. So this module says which one it is, through
`logging` — warnings for a connection that will not open and for one that has gone
quiet, info for connecting, draining and going live. Warnings reach stderr with no
setup; `logging.getLogger("rhfeed").setLevel(...)` mutes or unmutes the rest.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncGenerator
from json import loads as _loads
from urllib.parse import urlsplit

import websockets

from .codec import FeedMessage, parse_frame
from .verify import MAINNET_CHAIN_ID, Verifier

_log = logging.getLogger(__name__)

#: A relay you run. This is the default because it is what you should be pointing at.
DEFAULT_RELAY = "ws://127.0.0.1:9642"

#: Robinhood's public endpoints. Rate-limited per client and not recommended for
#: production by Robinhood themselves — point a relay at these, not your bot.
MAINNET_FEED = "wss://feed.mainnet.chain.robinhood.com"
TESTNET_FEED = "wss://feed.testnet.chain.robinhood.com"

FEED_CLIENT_VERSION = "Arbitrum-Feed-Client-Version"
REQUESTED_SEQ = "Arbitrum-Requested-Sequence-Number"
#: Sent by Nitro relays and by Conduit's and Arbitrum Nova's feeds. The public edges of
#: Robinhood Chain and Arbitrum One send none, so their feeds are known by URL instead.
CHAIN_ID = "Arbitrum-Chain-Id"
#: Testnet's is eth_chainId on rpc.testnet.chain.robinhood.com, 2026-10-29.
KNOWN_CHAIN_IDS = {
    MAINNET_FEED: MAINNET_CHAIN_ID,
    TESTNET_FEED: 46630,
    "wss://arb1.arbitrum.io/feed": 42161,
}


class WrongChain(Exception):
    """The feed announced a chain the verifier does not check.

    Every message would fail verification, and reconnecting cannot change that, so the
    consumer stops instead of retrying. Nitro's own broadcastclient treats the same
    mismatch as fatal.
    """


def _redact(url: str) -> str:
    """The feed URL as it is safe to log: scheme, host and port.

    Third-party feeds take the access key in the path, the query or `user:pass@`, and
    the consumer logs the URL on every connect and every warning, so anything after the
    host is cut. A URL with nothing after the host is returned unchanged.
    """
    parts = urlsplit(url)
    if not (
        parts.username or parts.password or parts.path.strip("/") or parts.query or parts.fragment
    ):
        return url
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}/…"


def _is_relay(url: str) -> bool:
    """Whether the URL looks like a relay you run: plain ws://, as `docker compose`
    serves it. The public feeds are wss://, with no relay or Docker behind them."""
    return urlsplit(url).scheme == "ws"


class FeedConsumer:
    """One connection to a relay, reconnecting, with backlog and duplicate handling."""

    def __init__(
        self,
        url: str = DEFAULT_RELAY,
        *,
        verify: Verifier | None = None,
        live_threshold: float = 5.0,
        max_backlog_seconds: float = 120.0,
        reconnect_delay: float = 0.5,
        max_reconnect_delay: float = 30.0,
        stall_warning: float = 30.0,
        reorg_window: int = 1024,
        chain_id: int | None = None,
    ) -> None:
        self.url = url
        #: Needed to build the transactions of SubmitRetryable and EthDeposit messages,
        #: whose hashes cover it. When None, taken from the feed's handshake, the known
        #: Robinhood feeds or the verifier, on first connect. Still None means those
        #: messages arrive with no transactions.
        self.chain_id = chain_id
        #: Drop messages that do not carry a good signature from an allowed signer.
        #: Off by default for backward compatibility, not because it is unnecessary —
        #: a relay you run verifies nothing of its own (see the module docstring), so
        #: passing `MAINNET_VERIFIER` is the right call against any feed, local or not.
        #: Costs one ECDSA recovery per message, ~0.1 ms.
        self.verify = verify
        self.live_threshold = live_threshold
        self.max_backlog_seconds = max_backlog_seconds
        self.reconnect_delay = reconnect_delay
        self.max_reconnect_delay = max_reconnect_delay
        #: Warn after this long with an open connection and no frames. Robinhood Chain
        #: produces several blocks a second, so silence this long is a fault
        #: somewhere, usually the relay's own upstream. A quiet chain, such as Arbitrum
        #: Nova, can go minutes without a block. 0 disables the check.
        self.stall_warning = stall_warning
        #: How many recent block hashes to keep for reorg detection. At ~115 ms a block
        #: the default covers about two minutes, comfortably past the 10-second window
        #: within which a relay would have swallowed the replay anyway.
        self.reorg_window = reorg_window

        self.stats = {
            "frames": 0,
            "backlog_messages": 0,
            "live_messages": 0,
            "duplicate_messages": 0,
            "unverified_messages": 0,
            "malformed_messages": 0,
            "reconnects": 0,
            "reorgs": 0,
        }
        self._live = False
        self._backlog_at_connect = 0
        self._highest_seq = -1
        self._last_frame_at = 0.0
        self._warned_unverified = False
        self._warned_malformed = False
        self._hashes: dict[int, str] = {}

    @property
    def is_live(self) -> bool:
        """Whether the backlog has drained. `live()` is the stream; this is the flag."""
        return self._live

    @property
    def highest_seq(self) -> int:
        """Highest sequence number seen. On this chain, the L2 block number."""
        return self._highest_seq

    def _headers(self) -> dict[str, str]:
        headers = {FEED_CLIENT_VERSION: "2"}
        if self._highest_seq >= 0:
            # Re-request the last seen number, not the next one — see module docstring.
            headers[REQUESTED_SEQ] = str(self._highest_seq)
        return headers

    def _is_current(self, entry: dict, started: float) -> bool:
        now = time.time()
        header = ((entry.get("message") or {}).get("message") or {}).get("header") or {}
        timestamp = header.get("timestamp", 0)
        return (
            # Primary: the sequencer stamps each message; a live one is seconds old.
            (bool(timestamp) and (now - timestamp) <= self.live_threshold)
            # Fallback for a skewed clock: the backlog is finite, so stop waiting.
            or (now - started) > self.max_backlog_seconds
        )

    async def _monitor(self) -> None:
        """Narrate an open connection that has not started producing yet.

        Two silences look identical from outside and mean different things. A relay
        whose own upstream is down holds the socket open and never sends anything —
        that is a fault, and it warns. A relay still replaying its backlog is sending
        plenty, none of it live yet — that is normal, and it just reports progress.
        """
        # Poll well inside the threshold, or a stall that starts just after a tick
        # goes unreported for twice as long as advertised.
        interval = max(self.stall_warning / 4, 0.1)
        warned = False
        while True:
            await asyncio.sleep(interval)
            if not self._last_frame_at:
                # No connection to be stalled on; the reconnect loop is already saying so.
                warned = False
                continue

            idle = time.monotonic() - self._last_frame_at
            if idle >= self.stall_warning:
                if not warned:
                    warned = True  # once per stall, not once per poll
                    _log.warning(
                        "no frames from %s for %.0fs — connected, but nothing is arriving. %s",
                        _redact(self.url),
                        idle,
                        "Usually the relay's own upstream is down "
                        "(check: docker compose logs relay)"
                        if _is_relay(self.url)
                        else "The feed is down or the chain is idle",
                    )
                continue

            warned = False
            if not self._live:
                # Frames are flowing but none are current yet. Common on a relay that
                # has just started, because it is replaying its own upstream backlog.
                _log.info(
                    "draining backlog — %d messages so far, none current yet",
                    self.stats["backlog_messages"],
                )

    async def messages(self, decode_backlog: bool = True) -> AsyncGenerator[FeedMessage, None]:
        """Yield every message, backlog first, reconnecting until cancelled.

        Each message carries `.live`. With `decode_backlog=False`, messages from
        before the drain arrive with an empty `.txs` — the frame is still parsed for
        its sequence number, but no transaction is decoded.
        """
        delay = self.reconnect_delay
        failures = 0
        monitor = asyncio.create_task(self._monitor()) if self.stall_warning else None
        try:
            while True:
                try:
                    _log.info("connecting to %s", _redact(self.url))
                    async with websockets.connect(
                        self.url,
                        additional_headers=self._headers(),
                        max_size=2**24,
                        # Since 2026-09-17 the public feed refuses a handshake that does
                        # not offer RFC 7692 permessage-deflate — no extension header, no
                        # upgrade, HTTP 400. `websockets` offers it by default, so this
                        # argument changes nothing today; it is here so the behaviour is
                        # ours rather than a library default that a future release or a
                        # port to another language could quietly drop. A local relay
                        # serves uncompressed and ignores the offer.
                        compression="deflate",
                        # Leaving waits this long for the feed's answer to the close
                        # frame, 10 s by default. Mid-backlog the answer is stuck behind
                        # frames nobody reads: websockets stops reading at 16 queued
                        # messages. A 3-second run against Elysium's feed took 13 s to exit.
                        close_timeout=1,
                    ) as ws:
                        self._check_chain(ws)
                        if self.chain_id is None:
                            self.chain_id = self._find_chain_id(ws)
                        if failures:
                            _log.warning("%s is reachable again", _redact(self.url))
                        failures = 0
                        delay = self.reconnect_delay
                        started = time.time()
                        # `_live` stays as it was. Once live, the replay after a
                        # reconnect is what was missed while disconnected, so it is
                        # delivered, not skipped as backlog.
                        self._backlog_at_connect = self.stats["backlog_messages"]
                        self._last_frame_at = time.monotonic()
                        async for raw in ws:
                            self.stats["frames"] += 1
                            received = time.time()
                            mono = self._last_frame_at = time.monotonic()
                            for msg in self._frame(_loads(raw), started, decode_backlog):
                                msg.received_at = received
                                msg.received_monotonic = mono
                                yield msg
                except (asyncio.CancelledError, WrongChain):
                    raise
                except Exception as exc:
                    failures += 1
                    self.stats["reconnects"] += 1
                    # Never fail silently here. A relay that was never started is the
                    # single most common way to end up staring at an empty terminal,
                    # and the retry loop would otherwise hide it forever.
                    _log.warning(
                        "cannot read %s (%s: %s) — retrying in %.1fs%s",
                        _redact(self.url),
                        type(exc).__name__,
                        # websockets quotes the URL in some errors, an invalid URI for one
                        str(exc).replace(self.url, _redact(self.url)),
                        delay,
                        "; is the relay running? (docker compose up -d relay)"
                        if failures == 1 and _is_relay(self.url)
                        else "",
                    )
                    self._last_frame_at = 0.0
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, self.max_reconnect_delay)
        finally:
            if monitor is not None:
                # Cancel without awaiting: this runs during aclose(), which may itself
                # be unwinding a cancellation.
                monitor.cancel()

    def _find_chain_id(self, ws) -> int | None:
        for value in ws.response.headers.get_all(CHAIN_ID):
            try:
                return int(value, 0)
            except ValueError:
                continue
        if self.url in KNOWN_CHAIN_IDS:
            return KNOWN_CHAIN_IDS[self.url]
        return self.verify.chain_id if self.verify is not None else None

    def _check_chain(self, ws) -> None:
        """Refuse a feed that announces a chain other than the verifier's."""
        if self.verify is None:
            return
        for value in ws.response.headers.get_all(CHAIN_ID):
            try:
                announced = int(value, 0)
            except ValueError:
                continue
            if announced != self.verify.chain_id:
                # Drop the connection rather than close it. Mid-backlog, the feed's
                # answer to a close frame is stuck behind frames nobody reads, so
                # websockets waits out close_timeout, and a --seconds deadline
                # expiring meanwhile swallows this error.
                ws.transport.abort()
                raise WrongChain(
                    f"{_redact(self.url)} serves chain {announced}, and the verifier checks "
                    f"chain {self.verify.chain_id}, so it would drop every message"
                )

    def _frame(self, frame: dict, started: float, decode_backlog: bool):
        # Decide liveness from each entry's own timestamp before deciding whether the
        # transactions inside are worth decoding. Not from the frame's last entry: a
        # relay replays its backlog in frames of hundreds of messages, and on
        # 2026-10-29 one frame ran from 28.5 s old to 0.7 s old.
        entries = [e for e in frame.get("messages") or () if self._has_valid_seq(e)]
        if not entries:
            return
        # Verify each entry once, up front, so that only a trusted entry can end the
        # backlog: a fresh timestamp on a forged one would otherwise promote the real,
        # older entries behind it.
        accepted = [self.verify is None or self.verify.accepts(e) for e in entries]
        was_live = self._live
        first_live = (
            0
            if was_live
            else next(
                (i for i, e in enumerate(entries) if accepted[i] and self._is_current(e, started)),
                len(entries),
            )
        )
        messages = parse_frame(
            {"messages": entries[:first_live]}, decode_txs=decode_backlog, chain_id=self.chain_id
        ) + parse_frame({"messages": entries[first_live:]}, chain_id=self.chain_id)
        # parse_frame returns one message per entry, in order. strict=True turns any
        # future drift in that contract into an error rather than a signature checked
        # against the wrong message.
        for i, (entry, msg) in enumerate(zip(entries, messages, strict=True)):
            live = i >= first_live
            if i == first_live and not was_live:
                # Only now: `is_live` stays false while this frame's backlog is delivered,
                # and the backlog has been counted.
                self._live = True
                _log.info(
                    "live at seq %d — %d backlog messages skipped",
                    msg.seq,
                    self.stats["backlog_messages"] - self._backlog_at_connect,
                )
            # Verify before the watermark is consulted, not after. Both branches below
            # can move the watermark — forward for a new message, *backward* for a
            # reorg — so a message that cannot be trusted must not reach either.
            if not accepted[i]:
                self._reject(entry, msg.seq)
                continue
            if msg.seq <= self._highest_seq:
                if not self._is_reorg(msg):
                    self.stats["duplicate_messages"] += 1
                    continue
                # A reorg replaces this sequence number and everything after it, so the
                # watermark rewinds to just below it and the replacements that follow
                # are delivered as ordinary new messages.
                self.stats["reorgs"] += 1
                msg.reorg = True
                self._highest_seq = msg.seq - 1
                _log.warning(
                    "feed reorg at seq %d: block hash changed from %s to %s. "
                    "Anything you derived from the old block is now stale",
                    msg.seq,
                    self._hashes.get(msg.seq),
                    msg.block_hash,
                )
            self._highest_seq = msg.seq
            self._remember(msg)
            msg.live = live
            self.stats["live_messages" if live else "backlog_messages"] += 1
            yield msg

    def _is_reorg(self, msg: FeedMessage) -> bool:
        """Whether a re-sent sequence number is a replacement rather than a duplicate.

        Nitro has no reorg message type. `addMessagesAndReorg` simply re-broadcasts from
        the reorg point, so the same sequence number arrives again carrying a different
        block hash — that difference is the entire signal, which is why `block_hash` has
        to be kept rather than decoded and dropped.

        Unknown hash on either side means unknown, so this says no. Better to treat a
        reorg as a duplicate than to rewind the watermark on a message we cannot compare.
        """
        previous = self._hashes.get(msg.seq)
        return bool(previous and msg.block_hash) and previous != msg.block_hash

    def _remember(self, msg: FeedMessage) -> None:
        """Record seq -> block hash, keeping the window bounded."""
        if not msg.block_hash:
            return
        self._hashes[msg.seq] = msg.block_hash
        if len(self._hashes) > self.reorg_window * 2:
            cutoff = self._highest_seq - self.reorg_window
            self._hashes = {s: h for s, h in self._hashes.items() if s > cutoff}

    def _has_valid_seq(self, entry: dict) -> bool:
        """Whether the entry's sequence number is a uint64, as Nitro sends it.

        Checked before anything reads it. The stdlib decoder turns `1e999` into inf and
        accepts `NaN`; either one as the watermark would make every later message look
        like a duplicate, and a reconnect would re-request it.
        """
        seq = entry.get("sequenceNumber")
        if type(seq) is int and 0 <= seq < 1 << 64:
            return True
        self.stats["malformed_messages"] += 1
        if not self._warned_malformed:
            self._warned_malformed = True
            _log.warning(
                "dropping a message with sequence number %r. "
                "Further ones are counted in stats['malformed_messages'] but not logged",
                seq,
            )
        return False

    def _reject(self, entry: dict, seq: int) -> None:
        """Drop a message that failed verification, without advancing the watermark.

        Not advancing matters: the watermark is what a reconnect re-requests from, so
        honouring a rejected sequence number would let anything that can inject one
        frame make us skip the real messages behind it.
        """
        self.stats["unverified_messages"] += 1
        if self._warned_unverified:
            return
        # Once, then counted. A wrong chain id or a stale signer set rejects *every*
        # message, and a warning per message would bury the reason it started.
        self._warned_unverified = True
        signer = self.verify.signer_of(entry)
        _log.warning(
            "dropping unverified message at seq %d: %s, expected one of %s. "
            "Further ones are counted in stats['unverified_messages'] but not logged. "
            "Check the verifier's chain id (%d) and signer set before suspecting the feed",
            seq,
            "signed by 0x" + signer.hex() if signer else "no usable signature",
            ", ".join(sorted("0x" + s.hex() for s in self.verify.signers)),
            self.verify.chain_id,
        )

    async def live(self) -> AsyncGenerator[FeedMessage, None]:
        """Only messages from after the backlog drained, and only those decoded.

        After a reconnect this includes the messages missed while disconnected, which
        arrive seconds old. Check `msg.timestamp` if staleness matters to you.
        """
        # aclosing, so that leaving this generator early also closes the connection
        # inside messages(), here and now. Left to the garbage collector, the two close
        # concurrently while asyncio.run shuts down, and websockets reports
        # "aclose(): asynchronous generator is already running".
        async with contextlib.aclosing(self.messages(decode_backlog=False)) as stream:
            async for msg in stream:
                if msg.live:
                    yield msg
