"""Velocity features.

There are two implementations of the same feature definitions:

* ``ReferenceFeatureState`` is plain Python. Training uses it to build the offline
  dataset, and the tests use it as the oracle.
* ``RedisFeatureStore`` is the online version. One Lua script reads the sliding
  windows, computes every aggregate and appends the current event in a single
  round trip, so the hot path costs one network hop.

A parity test replays the same event stream through both and asserts they agree,
which is how training/serving skew is kept out.
"""

from __future__ import annotations

import math
from collections import defaultdict, deque
from dataclasses import dataclass

import numpy as np

MINUTE = 60.0
HOUR = 3_600.0
DAY = 86_400.0
CARD_HISTORY = 1000  # transactions remembered per card; each call reads them all
NO_HISTORY_GAP = DAY  # value of secs_since_last when the card has no recent history

FEATURE_NAMES: list[str] = [
    "amount",
    "log_amount",
    "hour_utc",
    "mcc",
    "is_online",
    "is_foreign",
    "card_cnt_1m",
    "card_cnt_1h",
    "card_sum_1h",
    "card_cnt_24h",
    "card_sum_24h",
    "amount_to_avg_24h",
    "card_distinct_merch_1h",
    "secs_since_last",
    "merch_cnt_1h",
    "is_new_merchant",
]
N_FEATURES = len(FEATURE_NAMES)
IDX = {name: i for i, name in enumerate(FEATURE_NAMES)}


@dataclass(slots=True)
class Event:
    txn_id: str
    card_id: str
    merchant_id: str
    amount: float
    mcc: int
    country: str
    card_country: str
    channel: str
    ts: float


@dataclass(slots=True)
class Aggregates:
    card_cnt_1m: int = 0
    card_cnt_1h: int = 0
    card_sum_1h: float = 0.0
    card_cnt_24h: int = 0
    card_sum_24h: float = 0.0
    card_distinct_merch_1h: int = 0
    last_ts: float | None = None
    merch_cnt_1h: int = 0
    is_new_merchant: bool = True


def assemble(ev: Event, agg: Aggregates) -> np.ndarray:
    """Turn the request plus windowed aggregates into the model's input row."""
    avg24 = agg.card_sum_24h / agg.card_cnt_24h if agg.card_cnt_24h else 0.0
    gap = ev.ts - agg.last_ts if agg.last_ts is not None else NO_HISTORY_GAP
    row = np.empty(N_FEATURES, dtype=np.float32)
    row[:] = (
        ev.amount,
        math.log1p(ev.amount),
        int(ev.ts // HOUR) % 24,
        ev.mcc,
        1.0 if ev.channel == "online" else 0.0,
        1.0 if ev.country != ev.card_country else 0.0,
        agg.card_cnt_1m,
        agg.card_cnt_1h,
        agg.card_sum_1h,
        agg.card_cnt_24h,
        agg.card_sum_24h,
        ev.amount / avg24 if avg24 > 0 else -1.0,
        agg.card_distinct_merch_1h,
        max(0.0, min(gap, NO_HISTORY_GAP)),
        agg.merch_cnt_1h,
        1.0 if agg.is_new_merchant else 0.0,
    )
    return row


def request_only_row(ev: Event) -> np.ndarray:
    """Row used when the feature store is down: velocity fields are unknown (NaN)."""
    row = assemble(ev, Aggregates())
    for name in FEATURE_NAMES[6:]:
        row[IDX[name]] = np.nan
    return row


class ReferenceFeatureState:
    """In-memory implementation with the exact window semantics of the Lua script.

    Window rule: a past event at time t counts toward a window of width W for an
    event at time T when T - W < t <= T. Events must arrive in time order, each once:
    only the Lua script handles retries, by leaving the transaction's own entry out, and only it
    forgets all but the newest CARD_HISTORY transactions of a card, which training data never reaches.
    """

    def __init__(self) -> None:
        self._card: dict[str, deque[tuple[float, float, str]]] = defaultdict(deque)
        self._merch: dict[str, deque[float]] = defaultdict(deque)
        self._seen: dict[str, set[str]] = defaultdict(set)

    def observe(self, ev: Event) -> Aggregates:
        agg = Aggregates()
        hist = self._card[ev.card_id]
        lo24, lo1h, lo1m = ev.ts - DAY, ev.ts - HOUR, ev.ts - MINUTE
        while hist and hist[0][0] <= lo24:
            hist.popleft()
        merchants_1h: set[str] = set()
        for t, amt, m in hist:
            agg.card_cnt_24h += 1
            agg.card_sum_24h += amt
            if t > lo1h:
                agg.card_cnt_1h += 1
                agg.card_sum_1h += amt
                merchants_1h.add(m)
                if t > lo1m:
                    agg.card_cnt_1m += 1
            agg.last_ts = t if agg.last_ts is None else max(agg.last_ts, t)
        agg.card_distinct_merch_1h = len(merchants_1h)

        mh = self._merch[ev.merchant_id]
        while mh and mh[0] <= lo1h:
            mh.popleft()
        agg.merch_cnt_1h = len(mh)

        seen = self._seen[ev.card_id]
        agg.is_new_merchant = ev.merchant_id not in seen

        hist.append((ev.ts, ev.amount, ev.merchant_id))
        mh.append(ev.ts)
        seen.add(ev.merchant_id)
        return agg

    def row(self, ev: Event) -> np.ndarray:
        return assemble(ev, self.observe(ev))


# KEYS: card zset, merchant zset, hash of merchant -> txn_id that first used it on this card
# ARGV: ts, lo24, lo1h, lo1m, card member, merchant id, txn id, card trim bound, merchant trim bound,
#       newest ts that counts, CARD_HISTORY
# The shebang makes Redis check maxmemory before the script runs. Without it the first command decides,
# and ZREMRANGEBYSCORE is allowed when full, so the script would grow Redis past any limit.
# A transaction scored again (a retry after a failure) must see the features it saw the first
# time, so its own entries are left out. Trimming lags the windows by the allowed clock skew;
# otherwise one fast clock would delete history that other events still need.
# Lua numbers are truncated to integers when returned to Redis, so sums go back as strings.
VELOCITY_LUA = """#!lua
local card_z, merch_z, first = KEYS[1], KEYS[2], KEYS[3]
local ts, lo24, lo1h, lo1m = tonumber(ARGV[1]), ARGV[2], tonumber(ARGV[3]), tonumber(ARGV[4])
local member, merchant, txn, newest = ARGV[5], ARGV[6], ARGV[7], ARGV[10]

redis.call('ZREMRANGEBYSCORE', card_z, '-inf', ARGV[8])
redis.call('ZREMRANGEBYRANK', card_z, 0, -1 - tonumber(ARGV[11]))
local items = redis.call('ZRANGEBYSCORE', card_z, '(' .. lo24, newest, 'WITHSCORES')
local c1m, c1h, c24 = 0, 0, 0
local s1h, s24 = 0.0, 0.0
local last = nil
local merchants, distinct = {}, 0
for i = 1, #items, 2 do
  local t = tonumber(items[i + 1])
  local _, _, id, amt, m = string.find(items[i], '^([^|]*)|([^|]*)|(.*)$')
  amt = tonumber(amt)
  if amt and id ~= txn then
    c24 = c24 + 1
    s24 = s24 + amt
    if t > lo1h then
      c1h = c1h + 1
      s1h = s1h + amt
      if not merchants[m] then merchants[m] = true; distinct = distinct + 1 end
      if t > lo1m then c1m = c1m + 1 end
    end
    if last == nil or t > last then last = t end
  end
end

redis.call('ZREMRANGEBYSCORE', merch_z, '-inf', ARGV[9])
local mcnt = redis.call('ZCOUNT', merch_z, '(' .. ARGV[3], newest)
local own = redis.call('ZSCORE', merch_z, txn)
own = own and tonumber(own)
if own and own > lo1h and (newest == '+inf' or own <= ts) then mcnt = mcnt - 1 end
local is_new = redis.call('HSETNX', first, merchant, txn)
if is_new == 0 and redis.call('HGET', first, merchant) == txn then is_new = 1 end

redis.call('ZADD', card_z, ts, member)
redis.call('EXPIRE', card_z, 90000)
redis.call('ZADD', merch_z, ts, txn)
redis.call('EXPIRE', merch_z, 7200)
redis.call('EXPIRE', first, 2592000)

local last_s = '-1'
if last ~= nil then last_s = string.format('%.6f', last) end
return {c1m, c1h, string.format('%.6f', s1h), c24, string.format('%.6f', s24),
        distinct, last_s, mcnt, is_new}
"""


def _fmt(x: float) -> str:
    return f"{x:.6f}"


class RedisFeatureStore:
    """Online feature store. One EVALSHA per authorization.

    ``live`` is for events stamped with this server's clock. Everything already stored has then
    happened, so it all counts, even if two workers reach Redis in the other order than they read
    the clock. Without it, an event later than this one doesn't count, as in training.
    """

    def __init__(self, redis_client, trim_slack_s: float = 300.0, live: bool = False) -> None:
        self._live = live
        self._r = redis_client
        self._slack = trim_slack_s
        self._script = redis_client.register_script(VELOCITY_LUA)

    @staticmethod
    def keys_for(ev: Event) -> list[str]:
        # Hash tags keep a card's keys on one slot if this ever runs on Redis Cluster.
        # The merchant key is separate, so on a cluster it would need its own call.
        return [f"v:{{{ev.card_id}}}:z", f"v:m:{ev.merchant_id}:z", f"v:{{{ev.card_id}}}:first"]

    async def observe(self, ev: Event) -> Aggregates:
        # The card member encodes txn_id so a retried request re-adds the same member
        # (ZADD is idempotent) instead of double-counting velocity.
        member = f"{ev.txn_id}|{ev.amount:.2f}|{ev.merchant_id}"
        res = await self._script(
            keys=self.keys_for(ev),
            args=[
                _fmt(ev.ts),
                _fmt(ev.ts - DAY),
                _fmt(ev.ts - HOUR),
                _fmt(ev.ts - MINUTE),
                member,
                ev.merchant_id,
                ev.txn_id,
                _fmt(ev.ts - DAY - self._slack),
                _fmt(ev.ts - HOUR - self._slack),
                "+inf" if self._live else _fmt(ev.ts),
                CARD_HISTORY,
            ],
        )
        last = float(res[6])
        return Aggregates(
            card_cnt_1m=int(res[0]),
            card_cnt_1h=int(res[1]),
            card_sum_1h=float(res[2]),
            card_cnt_24h=int(res[3]),
            card_sum_24h=float(res[4]),
            card_distinct_merch_1h=int(res[5]),
            last_ts=None if last < 0 else last,
            merch_cnt_1h=int(res[7]),
            is_new_merchant=bool(int(res[8])),
        )

    async def load_script(self) -> None:
        await self._r.script_load(VELOCITY_LUA)

    async def row(self, ev: Event) -> np.ndarray:
        return assemble(ev, await self.observe(ev))
