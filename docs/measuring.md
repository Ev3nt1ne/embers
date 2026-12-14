# Measuring cold rewrites, and recomputing the thresholds

The measured case behind Embers with its method, the tool that counts cold rewrites in your own
transcripts, and how to recompute the thresholds from the price file. [math.md](math.md) derives
the formulas.

## The measured case

A measured case, from one user's two weeks of ordinary work: 117 subagents rewrote 19 cold
caches of 150k to 620k tokens, about 7.1M tokens in all. At Opus 5.5 list prices that is about
$35.50, of which about $34 would have been avoided had each found its cache warm. A later
recount covered the same two weeks (2026-11-05 to 2026-11-19 13:00 UTC) with a different
criterion, so its counts differ from the study's: it counted as a cold rewrite any subagent
request that wrote at least 100k tokens to the cache while reading at least 100k fewer than the
request before it had cached, and asked what came before each one. It found 24 in 134
subagents, about 8.1M tokens written again (8.5M written in all, the new tails included):

- 13 (4.9M tokens) were work sent back, 6 to 117 minutes after the agent's previous request began (a little
  less from its hand-back);
- 4 (1.4M) came when an agent that had ended its turn was woken by a system notification, 1 to
  11 minutes later;
- 7 (1.9M) followed a single response of 28k to 63k output tokens that ran 5 to 8 minutes.

None followed a wait on a tool result. Public reports show that pattern, a subagent blocked on a
long tool, at larger scale: in one, 190 rewrites of over 100k tokens each followed test suites that ran 10 to 15 minutes and
drained 54% of a weekly limit in under a day
([#103309](https://github.com/anthropics/claude-code/issues/103309)).

The pricing and the three recounts in full are in
[math.md, the author's measured case](math.md#the-authors-measured-case).

### The first week with Embers

The same user installed Embers on 2026-11-19 at about 12:30 UTC. The tool compares the week
that followed with the two weeks of the recount, on the recount's criterion:

```
python3 tools/rewrites.py --since 2026-11-05 --split 2026-11-19T13:00Z --until 2026-11-26T13:00Z
```

| | Before: 2026-11-05 to 11-19 13:00 | After: 11-19 13:00 to 11-26 13:00 |
|---|---|---|
| subagents seen | 134 | 146 |
| requests | 7,633 | 6,410 |
| cold rewrites | 24 | 7 |
| on a resume | 13 | 2 |
| on a system notification | 4 | 0 |
| after a long request | 7 | 0 |
| after a tool wait | 0 | 5 |
| tokens rewritten | 8,095,708 | 966,717 |
| rewrites at list price | $53.99 | $4.12 |
| cache writes, all requests | 34,134,199 | 25,233,260 |
| of which 1-hour | 38,021 | 7,532,275 |
| prompt cost, all requests | $494.66 | $310.91 |
| rewrites, share of writes | 23.7% | 3.8% |
| rewrites, share of prompt cost | 10.9% | 1.3% |
| relay agents | 1 | 24 |
| relay requests, all writing to the 1-hour cache | 3 | 2,203 |

The before window is two weeks and the after window one, so compare the shares, not the totals.
The one relay before the split is the install day's test.

The seven rewrites after:

- **2 were work sent back, both small**: a 5-minute agent of 106k tokens resumed 6.4 minutes
  after its previous request began, and a relay of 161k resumed after 94.7 minutes, past its
  hour ($1.82 together). Before, a rewrite averaged 337k tokens.
- **3 were waits chained in one response** (480k tokens, $1.20). One agent followed the waiting
  rule's form, with each Bash call under 170 seconds, but made two or three of them in one
  response. Claude Code runs them one after another, so the next request came 5.2 to 7.9
  minutes after the previous one began. The rule now asks for one wait per response.
- **2 were a permission prompt** (220k tokens, $1.10). One agent's command waited about 13
  minutes on a prompt, twice, before anyone answered it: see
  [limits.md](limits.md). The tool counts these as tool waits, since a tool result came last;
  the result line's `permissionDecision` shows that a person decided.

None came on a system notification or after a long response, the two kinds the relay and the
waiting rule were built for besides work sent back.

**The relay.** 24 relays ran 2,203 requests, every one writing to the 1-hour cache: 7,532,275
tokens, $22.60 more than the same writes at 5 minutes. 25 of their requests, in 14 relays, came
5 to 43 minutes after the previous request began, and every one read the whole prefix the
previous request had cached. On a 5-minute cache each would have written that prefix again:
$32.81. The relay saved $10.21 net in the week. That counts each late return as a cold resume
of the same agent, which is what the main session did without Embers (13 times in the two weeks
before). A main session that started fresh agents instead would have saved less on those
returns, and the relay's margin would shrink (inference).

**What Embers saved**, by date:

```
python3 tools/rewrites.py --since 2026-11-05 --until 2026-11-26T13:00Z --savings --embers-on 2026-11-19T13:00Z..
```

| Subagent prompt cost | Embers off: the two weeks before | Embers on: the week after |
|---|---|---|
| subagents | 134 | 146 |
| requests | 7,633 | 6,410 |
| without Embers | $494.66 measured | $321.12 computed |
| with Embers | $460.71 computed | $310.91 measured |
| Embers saved | $33.95, 6.9% | $10.21, 3.2% |

How to read it:

- **Each column on its own.** The off column is the two weeks before, re-priced as if Embers had
  been installed: the 7 subagents that were sent work back become relays, which costs $45.46
  more in 1-hour writes, and 22 of their rewrites, all under an hour, read their cache instead
  ($79.41 less). The 4 notification rewrites were all in those 7 agents, so no polls are
  computed. The install day's relay test, already on a 1-hour cache, is left as it ran. The on
  column is the week after, re-priced as if Embers had not been installed: the 24 relays lose
  their premium ($22.60 less) and the 25 late requests above rewrite their cache ($32.81 more).
  The 113 subagents with the waiting rule, and the 9 counted on by date that ran without it, are
  left as they ran.
- **The on column's 3.2% is neither a floor nor a ceiling.** The tool cannot see the rewrites
  the waiting rule prevented, nor the cold resumes the guide replaced with fresh agents: both
  would make the saving larger. Nor can it see the polls the rule kept up past the break-even
  of [math.md](math.md#3-waiting-on-a-tool), where letting the cache go cold costs less: those
  would make it smaller.
- **The off column's 6.9% assumes the relay is picked exactly where work comes back.** In the
  week after, 8 of the 24 relays never had a gap over 240 seconds: one-shot work, which pays the
  1-hour write for nothing.
- **The ceiling was low.** Before Embers, all the rewrites together were 10.9% of subagent prompt
  cost, and had every one found its cache warm at no premium, $52.37 (10.6%) would have been
  saved: the tool's *avoidable had each been warm* row.

Sorted by transcript instead of by date (no `--embers-on`), each column moves by about 1%, and
the savings stay at $33.95 and $10.24: 3 subagents that ran before the split, tests on the
install day, held the rule, and 9 after it ran without the hook. Five of those were in a session started
the day before the install; four were `web-fetch` agents, which get no hook (see
[limits.md](limits.md)).

The table above was read with the tool as it was on 2026-11-26, which left the subagents with
the waiting rule as they ran. The tool now prices the rule too, by folding its poll chains (see
[Did Embers save you money?](#did-embers-save-you-money)). The same command, run on 2026-12-14,
gives the on column $325.33 without Embers and a saving of $14.42, 4.4%: the relay +$10.21 as
above, and the waiting rule +$4.21, 27 poll chains whose 63 later polls would not have run
($1.41), against 16 waits past 5 minutes that would have gone cold ($5.61). The off column is
unchanged: none of its rewrites came after a tool wait.

## Measure your own

[tools/rewrites.py](../tools/rewrites.py) counts the cold rewrites in your own subagent transcripts
and prices them, so you can see what the problem costs you before installing Embers, and what
changed after. It only reads `~/.claude/projects` (or `$CLAUDE_CONFIG_DIR/projects`, or
`--root`), and prints a table:

```
python3 tools/rewrites.py --since 2026-11-01                       # one window
python3 tools/rewrites.py --since 2026-11-01 --split 2026-11-15    # before and after, side by side
python3 tools/rewrites.py --since 2026-11-01 --list                # and every rewrite, one per line
python3 tools/rewrites.py --since 2026-11-01 --detail              # and what came before each one
```

`--detail` prints, under each rewrite, the tool calls of the agent's previous request and every
line of the transcript in the gap: tool results, messages, attachments, with their times. It
prints tool names, line kinds and leading tags only, never a command, a prompt or a result. A
message that starts with a bracket shows as `[...]`, unless the bracket is Claude Code's own
wording, such as `[SYSTEM NOTIFICATION - NOT USER INPUT]`.

Dates are UTC days; `--split` and `--until` name the first day not counted in the window before
them. `--json` prints everything as JSON.

**What it counts.** A *cold rewrite* is a subagent request, not the agent's first, that writes
at least 100,000 tokens to the cache and reads at least 100,000 fewer than the previous request
had cached: the cache it should have found was gone. Change the threshold with `--min-write`. A
large write that read the whole previous prefix, such as a big file coming back from a tool, is
not a rewrite; the table counts those apart, as *large writes, not cold*. For each window:

- subagents seen and their requests, by the time each request was sent;
- cold rewrites, the tokens they wrote again, and what writing those cost at list prices from
  [config/prices.toml](../config/prices.toml), each request priced at its own model. The tokens
  written again are the part of the write that the previous request had cached; the new tail,
  which a warm request writes too, is left out;
- what those tokens would have cost had each rewrite found its cache warm and read them, and
  the difference;
- the gap before each rewrite, from the previous request's start (the cache's clock), and its
  cause. A *long request* when the gap reached the agent's cache lifetime (5 minutes, or 1 hour
  once the agent has written to the 1-hour cache) and the previous request ran longer than the
  agent then sat idle: the request outlived its own cache, which counts from its start. A
  rewrite after a shorter gap is never a long request. Otherwise, by what the agent
  was waiting for, the last tool result or message to arrive: a *tool wait* for a tool result,
  a *notification* for a system notification, a *resume* for any other message, which is work
  sent back by the manager. An agent that hands back to its manager with a tool call and is
  sent more work later counts as a resume, because the message came last;
- the cache cost of every subagent request in the window, and the rewrites' share of it;
- how often `embers:relay` ran, and whether its requests wrote to the 1-hour cache.

**Its limits.**

- A *notification* is recognised by the tag Claude Code puts at the start of its system
  notifications. What the notification was about, a background job or something else, is not
  read. A message without such a tag counts as a resume.
- The cause says what the agent was waiting for, not why the cache was gone. A rewrite after a
  short gap may come from a changed prefix (a model switch, thinking blocks dropped) rather than
  from an expired cache; `--detail` shows such lines in the gap.
- An agent's type comes from the `.meta.json` beside its transcript. Without one, the agent is
  counted but cannot be recognised as the relay.
- It reads only `<session>/subagents/agent-*.jsonl`. Subagents recorded anywhere else, for
  example by a Claude Code version that kept them elsewhere, are not counted. A transcript that
  cannot be read is not counted either; the table says how many there were.
- On a subscription, list prices stand for weight against your usage limit, not for money you
  were charged.
- A before and after compares two different stretches of work. Fewer rewrites after may also
  mean fewer subagents, or shorter waits; read the requests and the gaps beside the count.

### Did Embers save you money?

`--savings` prints a different table: what your subagents' prompts cost without Embers and with
it, each group measured the way it ran and computed the other way.
[math.md](math.md#4-what-embers-saved) derives the computed cells, and
[the first week with Embers](#the-first-week-with-embers) reads one such table.

```
python3 tools/rewrites.py --since 2026-11-01 --savings                           # by transcript
python3 tools/rewrites.py --since 2026-11-01 --savings --embers-on 2026-11-15..  # by date
python3 tools/rewrites.py --since 2026-11-01 --savings --rates-before 2026-10-01..2026-11-15
```

**Which subagents had Embers.** A subagent counts as *Embers on* when its transcript holds the
waiting rule that Embers' `SubagentStart` hook injects, or its type is the relay
(`--relay-type`); any other subagent counts as *Embers off*. A 1-hour agent of your own gets no
rule, so it counts as off, and so does a subagent in which the hook did not run, whatever the
date. When your transcripts predate the hook's current wording, or you switched Embers on and off,
name the dates instead with `--embers-on FROM..TO` (UTC, repeatable, either end may be left out).
Each request then counts by when it started, whatever its transcript holds, and an agent that
spans a boundary counts on both sides. `--since` and `--until` set the window as usual;
`--split`, `--list` and `--detail` do not go with `--savings`.

**The table.** One column per group, one row per way of running:

| Subagent prompt cost | Embers off | Embers on |
|---|---|---|
| without Embers | measured | computed |
| with Embers | computed | measured |
| Embers saved | $ and % | $ and % |

A measured cell is the prompt side of every request in the window as it ran: uncached input,
cache reads and cache writes, at list prices from [config/prices.toml](../config/prices.toml),
each request at its own model. A computed cell prices the same requests the other way:

- *Off, computed with Embers: the best Embers could have done, in hindsight.* A subagent with a
  cold rewrite on a resume would have been the relay. All its writes are priced at the 1-hour
  write, and each of its rewrites less than an hour after the previous request's start reads the
  tokens it wrote again; its new tail is still written. Its rewrites past the hour stay. In any
  other subagent, a rewrite after a tool wait or on a system notification is replaced by the
  waiting rule's polls: one per `chunk_s` of the gap (170 s), less the request that ends the
  wait, at least one. Each poll reads the context and writes the `[poll]` tail; its output is
  counted too. Every other request stays as it ran, a rewrite after a long request included. A
  subagent that already writes to the 1-hour cache, such as an agent of your own with
  `cacheTtl: 1h`, stays as it ran: Embers gives it nothing.
- *On, computed without Embers: each part undone.* The relay's 1-hour writes are priced at the
  5-minute write. Each relay request that started between 5 minutes and an hour after the
  previous request's start, and read its cache, would have found a 5-minute cache gone: what it
  read is priced as a 5-minute write. In a subagent with the waiting rule, each run of two or
  more requests that each waited in the rule's form (a Bash `until …; do sleep` loop) folds into
  one long wait: the first poll's request stays, as the one blocking call, and the polls after
  it never happen, prompt and output. The request after the run would have come at the same
  time; when it started more than 5 minutes after the first poll's request began, it finds the
  cache gone, and what it read is priced as a 5-minute write. Every other subagent is left as
  it ran, with `--embers-on` those counted on by date without the rule.

Under the table, one small table per column gives each part of Embers, the relay, the waiting
rule and the guide, with what it cost, what it saved and the net, measured and, in the row
under it, projected; then Embers' own costs; then two totals. The measured total is the
column's *Embers saved*; the projected total adds the projected rows and the own costs.

| Part | Cost | Saved |
|---|---|---|
| on: relay | the 1-hour premium on its writes | its late requests, which a 5-minute cache would have rewritten |
| on: waiting rule | the polls after the first in each chain | the chains' next requests, which one long wait would have left cold |
| on: guide | nothing measurable | nothing measurable |
| off: relay | the 1-hour premium on the writes it does not read instead | the rewrites under an hour, read instead |
| off: waiting rule | the polls | the rewrites after a tool wait or a notification |
| off: guide | none in hindsight | none in hindsight |
| own costs | the guide, the rule and the relay's line in every context that carries them | |

**The projected rows** price the main session's behaviour, which the measured rows hold fixed,
from rates measured in a reference period: how often work went back to a subagent after its
5-minute cache had lapsed (a *late return*), how large the subagent was, and how often agents
kept a long wait warm by polling. The on column takes them from the period before Embers, the
off column from the period with it; by default the first request with Embers splits the two,
and `--rates-before FROM..TO` and `--rates-with FROM..TO` name them. Under each column's table,
the rates and the period they came from are printed.

| Part | On column: without Embers, from the rates before | Off column: with Embers, from the rates with |
|---|---|---|
| relay | as measured, but credited only with the late returns the rate before Embers expects | the 1-hour premium per subagent; relays catch late returns under the hour at the rate with Embers |
| waiting rule | as measured, less the share of long waits agents polled on their own | the hindsight's polls, for the share of cold waits the rule's agents would have polled |
| guide | the late returns over 150,000 tokens the rate expects and the week did not show went to fresh agents: each saves a cold resume and costs a fresh agent | the week's late returns over 150,000 tokens that relays do not catch, and that the rate with Embers does not leave cold, go to fresh agents |

[math.md](math.md#4-what-embers-saved) derives each one, and how a fresh agent is priced.

**The own costs** are the guide (in every main session, background sessions included), the
waiting rule (in every 5-minute subagent) and the relay's line in the list of agent types (in
every main session, and every subagent that can start agents). Each is priced request by
request, written once and read after, written again when the cache was gone. With `--savings`
the tool also reads the main sessions' transcripts, `<project>/<session>.jsonl`, for this row;
it keeps only the length of Embers' text, never the text. A fork carries its parent session's
guide. Where Embers was off, the row is what today's texts would have cost there.

A note beside each row counts what it priced. Then the same nets week by week, one table per
column, 7 days from `--since` (from the first request's day when `--since` is left out), with the
column's measured cost beside them, to see whether one week drives the result. Each amount
falls in the week its request started, a projected amount in its week. `--json` carries the
same figures: the parts (`parts`), the own costs (`own`), the rates and the per-week counts of
each projection (`projection`), and the weeks (`weeks`).

**How to read it.**

- Read each column's *Embers saved* row on its own. The two columns are different subagents
  doing different work, so their costs are not comparable with each other.
- The measured rows replay what happened; the projected rows ask what the main session would
  have done otherwise, from what it did in another period. Read the two totals side by side:
  where they differ, the difference is behaviour the replay holds fixed.
- The guide's fresh agents are never observed: a resume that did not happen leaves nothing in
  the transcripts. The projected guide row counts the late returns over 150,000 tokens that the
  reference rate expects and the window did not show, and prices each as a fresh agent, whose
  lost work is the one the guide's threshold implies. If such work was simply not sent back, the
  real saving was larger; if the window's work would have come back less often anyway, smaller.
- A projection applies another period's rates per subagent. Work that differs between the two
  periods, in how often it comes back or how large it grows, moves the projected rows; name the
  periods with `--rates-before` and `--rates-with` to test that.
- The measured on column's saving is no bound either way. The waiting rule's row credits the
  rule with every poll chain in a subagent that had it, though agents polled long jobs before
  Embers too; its projected row takes out the share they polled on their own. A wait in another
  form than the rule's, which the rule kept warm, is credited in neither, which makes the real
  saving larger. The relay's measured row counts each late return as a cold resume of the same
  agent; its projected row credits only as many as the rate before Embers expects.
- The off column is the best Embers could have done: the relay picked exactly where work came
  back, and nowhere else, and every wait that went cold polled, however long, as the rule does,
  past the break-even of [math.md](math.md#3-waiting-on-a-tool) included. A relay picked for
  one-shot work pays the 1-hour write for nothing, so the real saving there may be smaller.
- A negative saving means Embers cost that group more than it saved.
- The own costs count Embers' text at 2.85 characters a token (`config/prices.toml`, `[text]`,
  measured on the author's transcripts).
- Prompt side only, at list prices; the polls' output, added or taken away, is the one output
  cost counted. On a
  subscription, the dollars stand for weight against your usage limit.

## Recompute the thresholds

1. Change a number in [config/prices.toml](../config/prices.toml); each entry says where it comes
   from, or that it is an assumption.
2. Run `python3 tools/thresholds.py` (add `--json` for JSON, `--model sonnet-5-5` for another
   model, `--set section.key=value` for any number).
3. Run the tests: `python3 -m unittest discover -s tests -v`.

The injected texts read the same file at every session start, so nothing else needs changing.
