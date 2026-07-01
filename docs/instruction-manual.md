# Polybot Arena Instruction Manual

This manual explains how to customize the bot arena without assuming you know how to code. The goal is to help you design better bot profiles, run episodes, read the leaderboard, and tune the system until stronger variants separate themselves from weak variants.

This is a dry-run laboratory. The arena simulates trades from live Polymarket CLOB order books, but it does not place live on-chain trades.

## The Mental Model

Think of the system as a racing league.

- The scanner is the track camera. It watches live Polymarket markets and records price action.
- A signal is a possible opportunity noticed by the scanner.
- A profile is a bot personality. It defines what kind of signal the bot likes.
- A knob is a live tuning control that changes how aggressive a profile becomes during an episode.
- The arena is the race. Every bot sees the same market tape, but each bot has its own bankroll and decisions.
- The leaderboard shows which bot is currently surviving, winning, losing, or stabilizing.
- Shared learning is the rumor mill. If a setup repeatedly works or fails, that information can influence other bots.
- Era memory saves strong historical periods so future episodes can lean toward knobs that worked.

The important idea: a bot is not just "buy Yes" or "buy No." A bot decides whether a market move is worth entering after paying the ask, and whether it can exit at the bid with enough profit to matter.

## What Happens During One Cycle

One arena cycle roughly does this:

1. Pulls active markets from Gamma.
2. Pulls executable CLOB order books for top markets.
3. Updates the rolling market tape in `data/market_tape.json`.
4. Builds candidate signals such as price moves, trend moves, and book pressure.
5. Lets every bot profile inspect the same signals.
6. Each bot applies its profile settings and current knobs.
7. Each bot may open positions if the trade clears filters.
8. Open positions are reviewed with executable bid/ask prices.
9. Closed positions update bankroll, profile knobs, shared learning, and the dashboard.

## Dashboard Controls

Open the dashboard at:

```text
http://<host-or-tailnet-ip>:8765
```

### Start Swarm

Starts the dry-run worker. Use this when the dashboard is loaded but no cycles are running.

Effect:

- Scanner starts collecting market tape.
- Arena bots begin opening and resolving simulated positions.
- Leaderboard and equity curves begin updating.

### Stop

Stops the worker. Current state remains on disk.

Effect:

- Existing arena state is preserved.
- You can inspect results without new trades appearing.

### Force Cycle

Runs one scan/plan cycle immediately.

Effect:

- Useful when you do not want to wait for the next daemon loop.
- Good for testing after changing profile settings.

### New Episode

Starts a fresh arena episode.

Effect:

- Bot bankrolls reset.
- Open positions are cleared.
- New equity curves begin.
- Longer-lived memory can be preserved.

Use this when the last run was valid but you want a clean race from the same starting bankroll.

### YOLO Episode

Starts a fresh episode with the dashboard YOLO value applied.

Effect:

- Bots begin with higher or lower risk appetite.
- Higher values open more trades, relax some filters, and allow larger position sizing.
- Lower values make bots more selective and slower.

Use this when you want to stress-test exploration and let weak strategies fail faster.

### Backup + Fresh Reset

Backs up runtime files and resets broad runtime state.

Effect:

- Use this when a previous code bug contaminated the learning data.
- More destructive than New Episode.
- Raw market tape may still be useful, but trade/learning ledgers are cleared by the reset path.

## The Main Profile Settings

Profiles live in `src/polybot/pulse_tuner.py`. Each profile has these fields.

You can think of each profile as a recipe:

```text
name = bot name
direction_model = follow the move or fade the move
regime = momentum or fade
hold_seconds = intended hold time
min_edge_per_min = required expected edge speed
min_equilibrium_score = required signal strength
min_move_pct = required price move size
min_pressure_alignment = required book pressure agreement
max_spread = maximum allowed bid/ask spread
take_profit_pct = profit target
stop_loss_pct = loss limit
min_volume = minimum market volume
min_liquidity = minimum market liquidity
max_price = highest contract price allowed
max_trades = maximum simultaneous trades for that profile
description = human explanation
```

### `name`

The label shown on the leaderboard.

Change it when:

- You create a new variant.
- You want the dashboard to clearly show what experiment is running.

Good names describe behavior:

- `fast_trend_6s`
- `cheap_breakout_20s`
- `tight_spread_scalper`
- `deep_book_fader`

### `direction_model`

Controls whether the profile wants to ride the move or bet against it.

Options:

- `continuation`: if Yes is moving up, prefer buying Yes. If Yes is moving down, prefer buying No.
- `reversion`: if Yes is moving up, prefer buying No. If Yes is moving down, prefer buying Yes.

Raise aggression by:

- Using `continuation` on fast trend profiles.
- Using `reversion` on snapback profiles.

Common mistake:

- Reversion on a strong trend can repeatedly buy the wrong side unless side-local trend filters reject it.

### `regime`

Describes the family of strategy.

Options:

- `momentum`: expects movement to continue.
- `fade`: expects movement to reverse or stall.

Effect:

- Influences pressure alignment logic.
- Influences how knobs self-adjust after wins/losses.

### `hold_seconds`

The base planned hold time.

Lower values:

- More rapid turnover.
- More chances to catch quick pops.
- More vulnerable to spread and noise.
- Can lose by exiting before the market has time to move.

Higher values:

- Gives trends time to develop.
- More time for profitable exits.
- Ties up bankroll longer.
- Can sit through reversals.

Rule of thumb:

- Fast scalps: `6` to `15`.
- Trend follows: `20` to `60`.
- Patient experiments: `60` to `180`.

### `min_edge_per_min`

How much expected movement per minute the bot demands before entering.

Lower values:

- More trades.
- More noise.
- More weak entries.

Higher values:

- Fewer trades.
- Stronger-looking entries.
- Can miss slow but steady opportunities.

If bots are idle, lower this a little.

If bots are trading garbage, raise it.

### `min_equilibrium_score`

Signal strength threshold. Higher means the move must look more meaningful relative to recent local equilibrium, volume, and liquidity.

Lower values:

- More entries.
- More random flicker.

Higher values:

- Fewer entries.
- Better focus on bigger dislocations.

### `min_move_pct`

Minimum observed move size.

Lower values:

- Catches tiny movement.
- Can overtrade meaningless wiggles.

Higher values:

- Waits for real movement.
- Can enter late after the easy move has already happened.

### `min_pressure_alignment`

Required agreement between price movement and order book pressure.

For momentum:

- Positive values demand book pressure support.

For fade:

- Negative values demand pressure disagreement or exhaustion.

Lower or negative values:

- More permissive.
- More experimental.

Higher positive values:

- More confirmation.
- Fewer entries.

### `max_spread`

Maximum bid/ask spread accepted by the profile.

This is one of the most important settings.

Lower values:

- Only trades tight books.
- Lower transaction cost.
- Fewer opportunities.

Higher values:

- More markets become tradable.
- More chance of getting killed by the ask-to-bid gap.

Example:

- If you buy at `0.51` and can only exit at `0.49`, you are down before the market moves.
- A wide spread means the bot needs a bigger move just to break even.

### `take_profit_pct`

Base profit target as percent return.

Lower values:

- Takes small wins faster.
- Higher win count possible.
- Can leave large moves on the table.

Higher values:

- Demands bigger wins.
- May hold winners longer.
- Can turn winners into losers if too ambitious.

The system also adjusts this to cover spread cost. If the spread is large, the effective take-profit target rises.

### `stop_loss_pct`

Base loss threshold.

Lower values:

- Cuts quickly.
- Prevents bleeding.
- Can stop out before a trade has time to work.

Higher values:

- Gives positions more room.
- Can absorb normal wiggles.
- Can let bad entries hurt more.

### `min_volume`

Minimum market trading volume.

Lower values:

- More markets.
- More weird/illiquid markets.
- More unreliable fills.

Higher values:

- Better-known markets.
- More reliable order books.
- Fewer opportunities.

### `min_liquidity`

Minimum liquidity requirement.

Lower values:

- More opportunities.
- More thin books.

Higher values:

- More depth.
- Better chance that bid/ask quotes are real.

### `max_price`

Highest allowed contract price.

Lower values:

- Avoids expensive favorites.
- Focuses on cheaper convex bets.
- Can miss stable high-probability moves.

Higher values:

- Allows favorites and expensive No sides.
- More capital per share.
- More risk that a one-cent move matters a lot.

Be careful above `0.85`. Buying expensive contracts can look safe but still lose quickly if the bid drops.

### `max_trades`

Maximum open trades for that profile.

Lower values:

- Concentrated bets.
- Cleaner analysis.
- Less action.

Higher values:

- More exploration.
- More simultaneous exposure.
- Harder to know which idea worked.

## Current Built-In Profiles

These are the current bots in the arena.

| Profile | Main idea | What it is trying to prove |
| --- | --- | --- |
| `trend_continuation` | Follow confirmed directional movement | Simple trend-following can beat spread |
| `mean_reversion` | Fade stretched moves | Overreactions snap back |
| `pressure_follow_9s` | Follow strong book pressure | Top-of-book pressure predicts next tick |
| `pressure_fade_9s` | Fade crowded pressure bursts | Pressure exhausts and reverses |
| `spread_snap_8s` | Only trade very tight spreads | Small moves can work if spread cost is tiny |
| `micro_breakout_8s` | Fast continuation with stricter confirmation | Strong move plus pressure keeps moving |
| `snapback_12s` | Fade sharper dislocations | Bigger jumps revert enough to scalp |
| `cheap_convex_14s` | Cheap contracts with upside room | Low-price contracts can move more explosively |
| `deep_book_follow_16s` | Follow movement in deep markets | Liquidity plus pressure is more reliable |
| `wide_probe_8s` | Broad permissive exploration | Maybe noisy markets still contain edge |
| `wall_fade_15s` | Fade top-of-book walls | Crowded walls stop progressing |
| `noise_chaser_10s` | Aggressive permissive baseline | Measures whether random-ish action has edge |
| `liquidity_squeeze_11s` | Attack imbalance pockets | Thin side plus pressure can squeeze |

## Arena Knobs

Every arena bot also has knobs. These are live multipliers applied on top of the profile settings.

Knobs live in `src/polybot/strategy_arena.py`.

Current knob names:

- `size_multiplier`
- `hold_multiplier`
- `take_profit_multiplier`
- `stop_loss_multiplier`
- `entry_strictness`
- `yolo_multiplier`

### `size_multiplier`

Changes position size.

Higher:

- Bigger wins.
- Bigger losses.
- Faster leaderboard separation.

Lower:

- Slower learning.
- Less damage from bad ideas.

Current allowed range:

```text
0.30 to 1.45
```

### `hold_multiplier`

Multiplies the profile's base hold time.

Higher:

- Lets trades breathe.
- Better for trends.
- More bankroll tied up.

Lower:

- Faster exits.
- Better for quick scalps.
- Can exit before a trend works.

Current allowed range:

```text
0.45 to 1.80
```

### `take_profit_multiplier`

Multiplies the take-profit target.

Higher:

- Chases bigger wins.
- Fewer take-profit exits.

Lower:

- Captures small wins.
- Can over-optimize for pennies.

Current allowed range:

```text
0.55 to 2.20
```

### `stop_loss_multiplier`

Multiplies stop-loss width.

Higher:

- More room.
- More potential loss per bad trade.

Lower:

- Faster cuts.
- More stop-outs.

Current allowed range:

```text
0.45 to 1.45
```

### `entry_strictness`

Multiplies entry requirements.

Higher:

- More selective.
- Fewer but cleaner trades.

Lower:

- More action.
- More noise.

Current allowed range:

```text
0.45 to 1.80
```

### `yolo_multiplier`

The main aggression knob.

Higher:

- Larger effective size.
- More relaxed filters.
- More allowed trades.
- Wider spread tolerance.
- More book-pressure probing.
- Faster discovery of what breaks.

Lower:

- Safer.
- Slower.
- More selective.

Current allowed range:

```text
0.35 to 3.75
```

Important behavior:

- Around `2.5` and above, the system enters manual-yolo style behavior.
- Filters relax.
- Book-pressure probes become easier.
- Max trades can expand.
- Risk caps still prevent a bot from exceeding its bankroll.

## Risk Tiers

Every new episode seeds bots into risk tiers.

Current tiers:

| Tier | Typical yolo range | Meaning |
| --- | --- | --- |
| `cautious` | `0.45` to `0.85` | Slow, careful, fewer trades |
| `balanced` | `0.85` to `1.25` | Normal operating mode |
| `aggressive` | `1.25` to `2.15` | More action and larger sizing |
| `yolo` | `2.15` to `3.50` | Stress-test mode |

At least a couple bots are pushed toward yolo behavior per episode so the arena has enough exploration.

## Global System Parameters

These live in `src/polybot/config.py`.

### `BANKROLL`

Starting bankroll target.

Current value:

```text
60.0
```

Effect:

- Sets the size of each bot's arena account.
- Used for bankroll caps, target profit math, and reset defaults.

### `ENTRY_SIZE`

Base trade size before profile/knob/yolo adjustments.

Current value:

```text
18.0
```

Higher:

- More action per trade.
- Faster wins/losses.

Lower:

- More conservative.
- Slower signal feedback.

### `MAX_POSITIONS`

Controller-level max positions.

Current value:

```text
4
```

Arena profiles also have `max_trades`, and yolo can expand profile-level max trades.

### `TARGET_HOURLY_PROFIT_USD`

The small-account target.

Current value:

```text
1.0
```

Effect:

- Influences recommended pace and profit expectations.
- Does not guarantee profit.
- Helps shape how aggressive the tuner thinks it must be.

### `PULSE_PACE_MULTIPLIER`

Amplifies the target pace.

Current value:

```text
8.0
```

Higher:

- Demands faster profit.
- Encourages more aggressive behavior.

Lower:

- More patient.
- Less pressure to force trades.

### `PULSE_CASH_USAGE_FRACTION`

How much available cash the pulse system may use.

Current value:

```text
1.00
```

At `1.00`, the bot may commit the full allowed bankroll, subject to risk caps.

### `PULSE_LEVERAGE_MULTIPLIER`

Budget multiplier.

Current value:

```text
1.0
```

Keep this at `1.0` unless you intentionally want simulated exposure beyond cash. For a realistic small-account arena, do not raise it casually.

### `PULSE_RESET_BANKROLL_FLOOR_USD`

Bankroll level where a bot is considered broke or critical.

Current value:

```text
5.0
```

Higher:

- Bots are declared failed sooner.

Lower:

- Bots keep fighting longer.

### `GAMMA_MARKET_SCAN_LIMIT`

How many markets Gamma pulls per scan.

Current value:

```text
1500
```

Higher:

- More markets.
- More possible opportunities.
- Slower scans.

Lower:

- Faster cycles.
- Fewer opportunities.

### `CLOB_SAMPLE_LIMIT`

How many top Gamma markets get enriched with CLOB order books.

Current value:

```text
1000
```

Higher:

- More executable market coverage.
- Slower scans.

Lower:

- Faster cycles.
- Less coverage.

### `CLOB_MAX_WORKERS`

Parallel CLOB request workers.

Current value:

```text
16
```

Higher:

- Faster quote collection if network/API allows it.
- More request pressure.

Lower:

- Gentler on API.
- Slower scans.

### `MARKET_TAPE_MAX_SAMPLES`

How many recent samples per outcome are retained in the compact tape.

Current value:

```text
240
```

Higher:

- More historical context for trend detection.
- Larger `data/market_tape.json`.

Lower:

- Smaller file.
- Less trend memory.

### `SCAN_ARCHIVE_ENABLED`

Whether compressed raw scan archives are saved.

Current value:

```text
enabled
```

Keep enabled if you want future analysis.

Disable if disk growth becomes a problem.

## Entry Signal Types

### `price_move`

A recent price moved enough between scans.

Good for:

- Momentum.
- Snapback.
- Fast scalping.

Risk:

- One-tick noise can look meaningful if filters are too loose.

### `trend_move`

Rolling market tape shows multi-sample movement.

Good for:

- "See trend, hop on."
- Filtering out one-tick fakeouts.

Risk:

- Can enter late if the trend is already exhausted.

### `book_pressure`

Order book imbalance is strong even if price has not moved much yet.

Good for:

- Detecting pressure before price moves.

Risk:

- Can dogpile crowded markets.
- Can sit flat if pressure is spoof-like or stale.
- Should often be treated as a small probe unless trend confirms.

## What Makes a Bot Trade More

To increase action:

- Lower `min_edge_per_min`.
- Lower `min_equilibrium_score`.
- Lower `min_move_pct`.
- Lower `min_volume`.
- Lower `min_liquidity`.
- Raise `max_spread`.
- Raise `max_trades`.
- Raise `yolo_multiplier`.
- Lower `entry_strictness`.
- Raise `CLOB_SAMPLE_LIMIT` or `GAMMA_MARKET_SCAN_LIMIT`.

Tradeoff:

- More action means more noise and more bad fills.

## What Makes a Bot Trade Less But Cleaner

To increase selectivity:

- Raise `min_edge_per_min`.
- Raise `min_equilibrium_score`.
- Raise `min_move_pct`.
- Raise `min_pressure_alignment` for momentum profiles.
- Lower `max_spread`.
- Raise `min_volume`.
- Raise `min_liquidity`.
- Lower `max_price`.
- Lower `yolo_multiplier`.
- Raise `entry_strictness`.

Tradeoff:

- Cleaner bots may sit idle for long periods.

## How to Create a New Bot Profile

The simplest method is to copy an existing profile in `src/polybot/pulse_tuner.py`, paste it below the others, and change the values.

Example concept:

```text
name: tight_trend_20s
direction_model: continuation
regime: momentum
hold_seconds: 20
min_edge_per_min: 0.08
min_equilibrium_score: 0.18
min_move_pct: 0.16
min_pressure_alignment: 0.04
max_spread: 0.018
take_profit_pct: 0.24
stop_loss_pct: 0.18
min_volume: 30000
min_liquidity: 6000
max_price: 0.85
max_trades: 3
description: follow multi-sample trend only in tight books
```

What this bot would do:

- Trade fewer markets.
- Prefer tighter spreads.
- Avoid very expensive contracts.
- Give trends about 20 seconds before normal review pressure starts.

## How to Design Useful Experiments

Do not make every bot similar. The leaderboard becomes useful when bots test meaningfully different hypotheses.

Good experiment families:

- Fast continuation versus slow continuation.
- Tight-spread scalping versus wider-spread probing.
- Cheap-contract convexity versus expensive favorite stability.
- Pressure-follow versus pressure-fade.
- Low-liquidity squeeze versus deep-book confirmation.
- Tiny profit target versus bigger trailing target.

Bad experiment families:

- Thirteen bots with the same `direction_model`.
- Thirteen bots with almost identical spreads and holds.
- Only changing names while leaving behavior the same.

## Example Bot Concepts

### Fast Trend Hopper

Purpose:

- Catch quick continuation.

Settings direction:

- `direction_model = continuation`
- `regime = momentum`
- low-ish `hold_seconds`
- moderate `min_move_pct`
- positive `min_pressure_alignment`
- tight `max_spread`

Expected behavior:

- Fewer but faster entries.
- Should win only if immediate movement continues.

### Patient Trend Rider

Purpose:

- Let a multi-sample trend keep going.

Settings direction:

- longer `hold_seconds`
- higher `take_profit_pct`
- slightly wider `stop_loss_pct`
- moderate `max_spread`
- higher `min_volume`

Expected behavior:

- Fewer exits.
- More time in market.
- Better chance of catching a real run.

### Snapback Goblin

Purpose:

- Fade overextended movement.

Settings direction:

- `direction_model = reversion`
- `regime = fade`
- high `min_move_pct`
- negative `min_pressure_alignment`
- moderate `stop_loss_pct`

Expected behavior:

- Enters after sharp moves.
- Loses when trends keep trending.
- Wins when markets overreact then normalize.

### Cheap Convex Hunter

Purpose:

- Buy cheap contracts that can move several cents.

Settings direction:

- low `max_price`, such as `0.20` or `0.35`
- higher `take_profit_pct`
- small size or low `size_multiplier`
- strict spread checks

Expected behavior:

- Many cheap markets are garbage.
- Winners can be large relative to entry price.

### Book Pressure Probe

Purpose:

- Test whether order book imbalance predicts movement.

Settings direction:

- allow book pressure probing through yolo or probe profiles.
- small size.
- very tight spread.
- short hold.

Expected behavior:

- Good for collecting evidence.
- Should not be allowed to consume large bankroll unless proven.

## Reading The Leaderboard

Important columns:

- `Bankroll`: current simulated bankroll for that bot.
- `P&L`: realized profit/loss.
- `Book`: open position count and exposure.
- `W/L/BE`: wins, losses, breakevens.
- `Knobs`: current tuning values.
- `Last`: recent activity and skip reason.

Do not judge only by total P&L after a few trades. Also inspect:

- Did the bot ever become profitable during trades?
- Did it capture profits or give them back?
- Did it avoid bad markets?
- Did it survive when aggressive bots blew up?
- Did its knobs move in a sensible direction?

## Reading Exit Reasons

Common exit reasons:

- `take_profit`: hit explicit target.
- `micro_take_profit`: captured tiny profit.
- `review_profit`: review cycle saw enough profit to take it.
- `trailing_profit_lock`: was profitable and started giving back gains.
- `stop_loss`: loss threshold hit.
- `policy_cut_loss`: policy decided loss was bad enough.
- `policy_bleed_exit`: small loser not improving.
- `capital_recycle_exit`: position tied up bankroll without edge.
- `stale_no_edge_exit`: no movement and no edge.

Healthy signs:

- Some exits are profit exits.
- Loss exits are not all from the same setup.
- Winners influence future knob changes.

Bad signs:

- Every exit is the same loss reason.
- Most trades never become `ever_profitable`.
- A bot repeatedly buys high-priced sides with weak side-local trend.
- Many bots dogpile the same market.

## How The Bots Learn

Bots update knobs after resolved positions.

If a bot profits:

- Size can rise.
- Take-profit can rise.
- Entry strictness can loosen.
- Yolo can rise.

If a bot loses:

- Size usually shrinks.
- Entry strictness usually tightens.
- Yolo usually falls.
- Momentum bots may shorten holds after stop-heavy losses.

If a bot is flat:

- It may gently increase exploration pressure.

Shared learning:

- Tracks setup buckets and market buckets.
- Repeated bad setups can be down-sized or blocked.
- Repeated good setups can broadcast small knob influence to other bots.

Era memory:

- Saves high-quality periods.
- New episodes can blend toward proven knob states.

## When To Reset

Use New Episode when:

- The code is working.
- You want a clean race.
- You want to preserve useful memory.

Use Backup + Fresh Reset when:

- A bug made previous results invalid.
- Exit pricing was wrong.
- Side selection was wrong.
- You changed a major accounting rule.

Do not wipe raw market tape unless:

- The tape file is corrupted.
- You intentionally want trend detection to rebuild from zero.
- Disk usage is the issue.

Raw market tape is evidence. Bad trade outcomes are contamination. Treat them differently.

## Practical Tuning Recipes

### More Action Without Total Chaos

Try:

- Raise dashboard YOLO to `2.0`.
- Lower `entry_strictness` bias on experimental profiles.
- Keep `max_spread` below `0.03`.
- Keep `max_price` below `0.90` for new experiments.

Expected result:

- More trades.
- Still avoids the worst spread traps.

### Make Trend Following More Serious

Try:

- Add a `trend_move`-focused profile.
- Use `direction_model = continuation`.
- Use `hold_seconds = 20` to `60`.
- Use `min_pressure_alignment = 0.02` to `0.08`.
- Use `max_spread = 0.012` to `0.025`.
- Use `take_profit_pct` larger than `stop_loss_pct` only if the trend has room.

Expected result:

- Fewer fake entries.
- More chance of seeing whether trends persist.

### Stop Dogpiling One Market

Try:

- Lower `max_trades`.
- Add same-market-per-cycle caps in arena policy.
- Keep book-pressure probes tiny.
- Increase `min_volume` and `min_liquidity` for serious profiles.

Expected result:

- Better diversity of experiments.
- Less leaderboard distortion from one bad market.

### Make Bots Die Faster For Science

Try:

- Raise YOLO episode value to `3.0` or higher.
- Increase `ENTRY_SIZE`.
- Increase `max_trades`.
- Lower `entry_strictness`.

Expected result:

- More action.
- Faster separation.
- More busted bots.

Use this only when you are intentionally stress-testing.

### Make Bots More Production-Like

Try:

- YOLO around `1.0`.
- Tighter `max_spread`.
- Higher `min_liquidity`.
- Lower single-trade risk caps.
- Higher `min_edge_per_min`.

Expected result:

- Less excitement.
- More realistic survivability.

## Editing Checklist

When changing profiles:

1. Change only a few values at a time.
2. Give the profile a name that describes the experiment.
3. Start a New Episode.
4. Let it run long enough to resolve trades.
5. Compare against other bots on the same tape.
6. Keep winners, mutate losers, delete nonsense.

When changing global settings:

1. Write down the old value.
2. Change one global behavior at a time.
3. Run a short episode.
4. Watch scan time, trade count, and exit reasons.
5. Revert if it only creates noise.

## Beginner Safe Defaults

If you are unsure, start here:

- `BANKROLL = 60.0`
- `ENTRY_SIZE = 18.0`
- Dashboard YOLO between `1.0` and `2.0`
- `max_spread` between `0.012` and `0.030`
- `hold_seconds` between `10` and `45`
- `max_price` at or below `0.95`
- `min_liquidity` at or above `2,000`
- `min_volume` at or above `5,000`

## High-IQ ADHD Playground Rules

If you want wild experimentation, do it methodically:

- Make profiles weird in different ways, not randomly identical.
- Keep one or two boring baseline bots so you know if the weird bots are actually better.
- Use New Episode often.
- Preserve good era memory.
- Wipe bad trade memory after known bugs.
- Do not wipe raw market tape unless you must.
- Watch `ever_profitable`, not just final P&L.
- Watch spread cost before celebrating a signal.
- Reward bots that capture profit, not bots that merely looked smart for one tick.

The leaderboard gets useful when each bot is a clear hypothesis. A chaotic bot can be valuable, but only if its behavior is distinct enough that success or failure teaches the system something.
