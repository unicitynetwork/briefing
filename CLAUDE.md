# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

A self-updating GitHub Pages site (https://unicitynetwork.github.io/briefing/) that publishes a daily
engineering briefing for the Unicity project, plus a daily Discord summary and a weekly per-project
summary for non-engineers. There is no application here — just three standalone Python generators and
the GitHub Actions jobs that run them: two on cron, and the weekly one by hand (`workflow_dispatch`),
which publishes nothing and uploads its Markdown as a run artifact.

`index.html` is a **build artifact**, not source. It is regenerated wholesale by
`scripts/generate_briefing.py` and pushed straight to `main`. Never hand-edit it — edit the generator's
CSS/render functions instead, or the change is silently overwritten on the next 04:17 EET run.

## Commands

There is no build, no package manager, no dependency file, no test suite, and no linter. All scripts are
pure Python 3 stdlib (`urllib.request`, `json`, `re`, `base64`) — the workflows run `python3 script.py`
with no `pip install` step. Keep it that way; adding a third-party import breaks CI.

```bash
# Run either generator locally (see the warning below before doing this)
GH_TOKEN=... ANTHROPIC_API_KEY=... python3 scripts/generate_briefing.py
GH_TOKEN=... ANTHROPIC_API_KEY=... DISCORD_WEBHOOK=... python3 scripts/discord_summary.py

# Weekly summary: reads only, writes weekly-<monday>_<sunday>.md for the last full week
GH_TOKEN=... ANTHROPIC_API_KEY=... python3 scripts/weekly_summary.py [--week-of YYYY-MM-DD]
# Snapshot the GitHub reads once, then iterate on prompts/models against identical input
... python3 scripts/weekly_summary.py --save-data week.json
... python3 scripts/weekly_summary.py --load-data week.json --model claude-opus-5

# Trigger a real run in CI (all workflows have workflow_dispatch)
gh workflow run generate-briefing.yml
gh workflow run discord-summary.yml
gh run list --workflow=generate-briefing.yml

# Weekly summary: any day of the week reports the previous full Mon–Sun week (Europe/Tallinn)
gh workflow run weekly-summary.yml                       # or -f week_of=2026-09-14 for a past week
gh run download --name weekly-summary                    # latest run's weekly-<monday>_<sunday>.md
```

### Running `generate_briefing.py` locally overwrites the live site

Section 12 (the last block) PUTs the generated HTML to `unicitynetwork/briefing/contents/index.html` on
branch `main` via the GitHub Contents API, then explicitly requests a Pages build. A local run with a
write-capable token publishes immediately — there is no dry-run flag and no confirmation.

The script also **never writes `index.html` to disk**; the API push is the only output path. So to iterate
on layout locally, temporarily replace the push block with `open('index.html','w').write(HTML)` and open
the file in a browser. Revert before committing.

Similarly, `discord_summary.py` posts to the webhook unconditionally on any run where PRs were merged.

Because the bot pushes `index.html` directly to `main`, a local clone goes stale after every scheduled
run. `git pull` before touching anything.

## Architecture

### Two independent pipelines, deliberately not sharing code

| | `generate_briefing.py` (1176 lines) | `discord_summary.py` (266 lines) |
|---|---|---|
| Schedule | GitHub cron `17 2 * * 1-5` — weekdays only | crontab on the dev box, 10:00 Europe/Berlin — every day |
| Window | Yesterday; **Mon looks back 3 days** (Fri–Sun) | Yesterday, or `SUMMARY_DATE` |
| Data | Merged PRs + open PRs + 3 ProjectV2 boards + `involves:` sweep | Merged PRs only |
| Claude | 4 calls, `claude-sonnet-5` (cross-fallback to haiku) | 1 call, `claude-haiku-4-5`, no fallback |
| Output | Full HTML page pushed to `main` | Discord embeds via webhook |

#### The Discord summary is not on GitHub's cron, on purpose

GitHub's `schedule` trigger is best effort and will not hold a time anyone reads off a clock. This
workflow's 01:47 UTC event ran ~1h late through August 2026, then drifted: ~5h in September, ~7h in
November, 15h21m on 11 Dec — so a summary meant for 03:47 EET was arriving after 18:00 local. The run
is *created* that late (`createdAt == startedAt`), so it is the event being held, not a job waiting for
a runner; the job itself takes 16 seconds. Both workflows slid together, keeping their 30-minute cron
gap, and GitHub's status page was green throughout.

Lateness is the lesser half. Once the delay passes 24h GitHub drops a slot, and because the window was
"yesterday" computed at run time, the dropped slot took a day of activity with it: 30 Nov and 1 Dec 2026
were posted, **2 Dec never was**, 3 Dec went out at 02:32 on the 4th, and every run either side was
green. The same hole ate 1 Dec on the briefing page — there is no `auto-report` commit for 2 Dec.

So the trigger lives outside GitHub: `scripts/trigger_daily_summary.sh`, in this machine's crontab at
`0 10 * * *` (Europe/Berlin, so it tracks DST and stays 10:00 to the reader). `workflow_dispatch` starts
within seconds, which is what makes the trigger's clock the summary's clock. Consequences to keep in
mind:

- **The schedule now depends on this machine.** Cron does not catch up a missed run, so a day the box is
  off is a day with no summary — a visible gap rather than the silent wrong-day post GitHub produced.
  Fill it with `scripts/trigger_daily_summary.sh 2026-12-02`, which names the day instead of inferring
  it. Restoring the `schedule:` trigger as a backstop would double-post every day GitHub eventually
  woke up, since nothing records that a day has already been sent.
- **`SUMMARY_DATE` is why a retry is safe, and the trigger always sends it.** With the window inferred
  from run time, a job re-run from the Actions UI after UTC midnight reports a different day. The
  trigger therefore computes yesterday itself and passes it on every dispatch, so the day is fixed when
  the trigger fires, not when the job happens to run. The script's own "yesterday" fallback is now only
  for a hand-run `python3 scripts/discord_summary.py`.
- **Cron discards output**, so `~/.local/state/briefing-trigger.log` is the only evidence the trigger
  fired. A missing line there and a missing Discord post mean the box, not the workflow.
- `generate_briefing.py` is still on GitHub's cron and still drifting the same way — the page has been
  regenerating around 16:45 UTC instead of 02:17. Moving it needs a chosen local time, not just a
  copy of this setup.

They duplicate the org list, member handles, area labels and color values. **A change to the tracked orgs
or team roster must be applied to both files** — and to `weekly_summary.py`'s `ORGS`/`ORG_PROJECT`, which
additionally tracks `unicity-concierge`.

### `generate_briefing.py` flow

Numbered sections in the file map 1:1 to the pipeline; keep the numbering when adding stages.

1. **Window** — `window_start`/`window_label`, Monday special-case.
2. **Helpers** — `gh_search` (REST search), `gh_graphql`, `claude` (model-fallback loop that strips
   ``` fences before returning).
3–4. **Merged PRs** per org, then **open PRs older than 7 days**.
4c. **Release tracking** — ProjectV2 #1 of `unicitynetwork`, filtered to the `Release` field value.
5. **Board fetch** — paginated ProjectV2 #1 for each of the three orgs, plus SIF (`unicitynetwork` #4)
   and Concierge (`unicity-concierge` #1). Items whose status is in `DONE_STATUSES` are dropped.
6. **Board issues / blocked items** — cross-checks: merged PR still sitting in an in-dev column, items
   with `No Status`, open PRs tracked on no board.
7. **`involves:` sweep** — the signature feature. For every member × org × {pr, issue} it runs
   `involves:USERNAME`, which catches reviews, comments, closes and assignments, not just authorship.
8–9c. **Four Claude calls** — themes, per-member narratives, "needs attention", release sentiment.
10–11. **Render** — plain f-string HTML; the whole stylesheet lives in the `CSS` literal at line ~1018.
12. **Push.**

### Ordering and rate limits are load-bearing

The GitHub search API allows ~30 requests/minute. The sweep issues 13 members × 3 orgs × 2 kinds = 78
searches with a 2.5s sleep each (~3 min) and would exhaust the budget for anything after it — which is
why section 4 (long-standing open PRs) is explicitly placed *before* the sweep. Do not reorder these
sections or drop the `time.sleep` calls.

### Failure handling is asymmetric between the two scripts — this is intentional

`discord_summary.py` distinguishes `None` (could not read an org: token, rename, SSO, outage) from `[]`
(read fine, nothing merged). A degraded run posts a red "Daily summary unavailable" embed rather than
silently claiming zero activity. Preserve that distinction when touching its `gh_search`.

`generate_briefing.py` takes the opposite approach *within* the report: every fetch and every Claude
call degrades to an empty list/dict and the page still renders with that section missing or empty
(`boards_ok`, `needs_html`, `apr26_html`, `blocked_html` are all conditionally emitted). Any new
AI-backed section must follow the same pattern — parse in a `try`, fall back to a neutral default.

But §12 gates the publish. `note_fetch_failure` counts `401`s, and the push aborts with a non-zero exit
if there was any `401`, or if the PR sweep *and* every board came back empty. Rationale: on 2026-08-24 an
empty `GH_PAT` made every call 401, each section degraded to empty exactly as designed, and the run
published "0 PRs, no activity" over a good page and exited 0. A stale correct page plus a red run beats a
fresh empty one. `403`/`429` are deliberately *not* fatal — they are usually rate limiting from the
~78-request sweep, and must not block an otherwise sound report.

### `weekly_summary.py` groups by project, not by org

**The audience is not engineers.** The report is new features and major changes, in plain words, per
project — nothing else. The repo owner removed the PR/commit/contributor counts, the per-repo counts,
the direct-push listing and the full list of merged PRs as noise for this audience, and the prompt tells
the model to leave out bug fixes, polish, docs, tests and version numbers. Do not add engineering
detail back to the rendered file; everything below feeds the model, not the page.

Readers outside engineering think in products, and orgs do not map onto them: Codewall lives in
`unicity-aos`, Sphere's Nostr relays live in `unicitynetwork`, and `semanticd` is the backend of both SIF
and Codewall. So:

- **Repo → project is code, never the model.** `ORG_PROJECT` gives each org a default,
  `REPO_PROJECT` overrides it by exact name, and `REPO_PREFIX_PROJECT` by prefix. A repo matched by
  nothing lands in its org's project, so it is reported rather than dropped — but for a project whose
  repos are named after it and arrive a few at a time, "reported" is not the same as "reported once".
  Codewall was listed repo by repo; in the week of 21 Sep 2026 the new `codewall-capsules` and
  `codewall-website` fell to the `unicity-aos` default, and Codewall's first public release was
  written up under both AOS and Codewall. Hence the prefix rule, which matches the prefix itself or
  the prefix plus `-` (so a future `codewallet` would not be swept in). It happened a second time
  in the other direction: `semanticd-models`, created 18 Oct 2026 to hold SIF's training scripts,
  matched nothing, fell to the `unicitynetwork` default, and in the week of 9–15 Nov 2026 its four
  commits were read into Unicity Network — where the model rightly ignored them as off-topic — while
  SIF printed "Nothing new this week". A miss does not announce itself in either direction, so a
  project whose repos share its name gets a prefix rule, not a list. `semanticd` itself keeps its
  exact entry and `SPLIT_REPO` still matches that one name, so a sibling never enters the per-change
  Codewall/SIF split: the siblings are SIF's outright, as `ml-training` already was.
- **The company's web presence is excluded, not sorted.** `IGNORED_REPOS` and `IGNORED_PREFIXES`
  drop a repo before anything reads it — PR search, direct pushes and the release scan all run
  through `ignored()`. The marketing site lives in `unicitynetwork`, so it landed in Unicity
  Network by org default and steadily took the section over: in 23–29 Nov 2026 four of that
  project's seven PRs and sixteen of its direct commits were the website, and both highlights
  were a blog and a staging environment, while the protocol's own week was a CLI changelog, a
  spec tag and a punctuation fix. Giving it its own project was considered and rejected by the
  repo owner — a website is not a product these readers use, so it is not news. It is matched by
  prefix because the site has been rebuilt under a new name five times since Mar 2026
  (`website`, `website-next`, `website-protocol`, `website-new`) and `website-blog` appeared
  three weeks after `website-new`; `webwallet` is a product and the prefix rule deliberately
  does not reach it. `unicity-aos/codewall-website` is **not** excluded: it is a product's own
  site and reports inside that product's section, where it crowds out nothing.
- **`semanticd` is sorted per change.** A `(codewall)`/`(sif)` conventional-commit scope decides
  outright; otherwise one schema-enforced call sorts it from title, body and changed paths. Titles and
  board links were checked and neither is reliable on its own. Anything not specifically Codewall is
  SIF, which owns the shared engine — the product owner's call, not an accident. Each decision and its
  reason is in the run log. This one call runs with **adaptive thinking on** (the others keep it off):
  without it Sonnet 5 sorted by where the code lives, not what it does, and filed Codewall's
  enrolment work under SIF. Its `max_tokens` is raised to cover the thinking.
- **Highlights are labelled** `new feature`, `major change` or `minor`, and `minor` ones are dropped
  in code. Asking the model not to pad did not work — it still listed small fixes on a quiet week;
  a legitimate place to put them does.
- **A section whose overview stops mid-sentence is written again.** The 19–25 Oct 2026 report opened
  Unicity Network with "a gateway authentication gap was fixed, the network now distinguishes" and
  stopped. Nothing could have caught it: the call returned `end_turn` with JSON valid against the
  schema, so only the text itself shows the defect, which is what `ends_mid_sentence` checks. One
  retry costs about 2c and the rewrite was both complete and better — it surfaced non-inclusion
  proof work the first pass dropped. Twice in a row and the overview is left out rather than
  published broken; the highlights carry the section without it. This is the only output check of
  its kind — do not grow it into a style grader, which is the model's job, not the caller's.
- **`md()` drops emphasis the model wrote, and escapes everything else.** Model text is asked to be
  plain prose and nearly always is, but it reached for italics once (`something is *not* present`)
  and escaping published the asterisks to the reader, since `\*` renders as a bare `*`. The report
  formats itself — bold titles, italic descriptions — so model text needs no markers of its own.
  Only a true emphasis span is unwrapped, with no space inside either marker, exactly as Markdown
  requires: without that rule `2 * 3 * 4` parses as emphasis and loses its asterisks.
- **Direct pushes come from the repository activity API**, which separates `push`/`force_push` from
  `pr_merge` and records who pushed and when. Commit dates cannot: a commit written Friday and pushed
  Monday belongs to Monday. Commits that turn out to belong to a merged PR are dropped. They are not
  listed in the report; they go to the model with the PRs, so work that skipped review is still
  summarised. A default branch's first push arrives as `branch_creation`, with no previous head to
  compare, so it goes to the model as one event (commit count, newest few) — a repo imported with
  hundreds of commits of local history would otherwise swamp its project's input. New repos start this
  way, often several a week. But `branch_creation` also covers a branch made from existing commits and
  set as default, where nothing was pushed, and the feed cannot tell them apart; so only a creation
  within 7 days of the repo's own creation counts as a first push. Any other is logged.
- **A force push that replaced a branch is one event, like a creation.** Comparing a push's `before`
  with its `after` fails with a 404 when the two share no history, which is what a rebase or an
  amended root commit leaves behind — there is no diff between the two heads to list. Treating that
  as an unreadable source put a warning banner on the 28 Sep – 4 Oct 2026 report and failed the run,
  over `aos-audit` force-pushing its own initial history twice in fifteen minutes. The branch was
  not read badly, it was *replaced*, so it takes the `branch_creation` route: one event with the new
  history's commit count and newest few (`how: 'rewritten'`). Listing those commits one by one would
  double-count a rebase, where every SHA is new but the work is the work already counted from the
  push it rewrote; as a single event neither reading can mislead, because a genuinely unrelated
  history of 40 commits is reported as 40 rather than as its tip. That is what makes the banner
  unnecessary here rather than merely quiet — do not reduce it to listing the new head, which
  silently drops the rest. Only the branch's final history is kept, since an earlier rewrite of it
  no longer exists. `no_common_ancestor` separates this from a real failure, and only for a
  `force_push`: it needs a 404 *and* GitHub's "no common ancestor" wording, so an unrecognised 404
  still raises the banner. Keep that direction — a wording change at GitHub's end must make the
  report louder, never quieter.
- **Releases** come from a GraphQL scan of *every* org repo — publishing a release from an existing
  tag is not a push, so the pushed-this-week list would miss it — *and* from `chore: release vX.Y.Z`
  titles, because `sphere-sdk` tags versions without ever creating a GitHub Release.
- The week is Monday–Sunday in `Europe/Tallinn`, weekend included. Merged-PR search is paginated — a
  week passes 100 per org, which the daily scripts never need to handle.
- Failure handling follows `discord_summary.py`: an unreadable source is shown at the top of the file
  and the script exits 1; a 401 aborts. A failed section call says so in that project's section.

The model choice (Sonnet 5) was measured against Haiku 4.5 and Opus 5 on real data; the numbers are in
the comment above `SONNET` in the script. Re-measure before changing it.

### The model writes prose, never facts (`discord_summary.py`)

Areas, PR counts and repo coverage in the Discord embeds come from `AREAS` and the search
results — never from the model's JSON. The render loop iterates `AREAS`, so an area that
merged PRs gets an embed even if Claude omitted it entirely, and the count in the title is
the one we counted, not `pr_count` from the response.

After rendering, each area's merged repos are diffed against the theme text; anything
unmentioned is appended verbatim under **Also merged**. The check uses a word-boundary
regex, not `in` — otherwise a theme naming `sphere-sdk` would mark `sphere` as covered.

**Do not turn that backstop into a coverage rule in the prompt.** The first fix told the
model every repo *must* appear in a theme, with the cap at 4. It complied by welding
unrelated projects together — `"Request timeouts and operator notifications" ::
aggregator-go, semanticd`, one a blockchain aggregator and the other agent security.
An area is a GitHub *org*, so unrelated products share one; the model needs room and
permission to leave a repo alone. The prompt now caps at 6, forbids cross-product themes
by name, and says outright that omission is preferred to a wrong grouping because the
caller lists the remainder. Measured on 25 Aug data, 18 trials each:

| prompt | runs with a cross-project theme |
|---|---|
| max 4 themes, every repo must appear | 4/18 |
| max 6 themes, omission allowed, grouping forbidden | 0/18 |

The backstop is what makes omission cheap; the prompt is what makes it preferred. Keep
both — tightening either one alone brings back one of the two failure modes.

On 2026-08-25, `semanticd` took 7 of Unicity Network's 9 PRs and Haiku spent all three
themes on it; both `aggregator-go` PRs vanished from the summary with no trace, while the
HTML briefing (4 themes per org plus per-member narratives and a full timeline) reported
them fine. The fetch was never the problem — the log said `Found 14 PRs`. Cross-check a
"missing PR" report against the run log before suspecting the token or the search.

`gh_search` reads one page and reports `total_count > len(items)` into `truncated_sources`,
which appends a note to the embed. Under-reporting must be visible; that is the same
principle as the `None` vs `[]` split above.

### Claude call configuration

- **`thinking` is explicitly disabled on every call.** Sonnet 5 turns adaptive thinking on when the
  field is omitted (Sonnet 4.6 did not), and `max_tokens` caps thinking *plus* output — measured, the
  themes call hits its 3000 cap and returns truncated JSON. Do not drop the `thinking` key.
- **The "needs attention" call is schema-enforced** via `output_config.format` (`ATTENTION_SCHEMA`),
  and returns `{"items": [...]}` rather than a bare array. That card rendered empty on every run for
  months. The prompt renders PR titles wrapped in quotes, and one long-standing PR — `bft-core #11`,
  whose title is literally `EVM` — comes through as `"EVM"`; the model then echoed those quotes
  unescaped inside its own JSON string, breaking `json.loads`. Measured on real data, 6 trials each:

  | config | parse failures |
  |---|---|
  | `claude-sonnet-4-6`, prompt-only | 6/6 — deterministic, hence "broken every run" |
  | `claude-haiku-4-5`, prompt-only | 2/6 — intermittent, which is why swapping models looked like a fix |
  | `claude-sonnet-5`, prompt-only | 0/6 |
  | either model, schema-enforced | 0/6 |

  Sonnet 5 alone appears to fix it, but only the schema makes it structurally impossible. Keep both.
  Any new call whose output must parse should take the same route.
- Model is a per-call argument (`claude(..., model=)`), not a global, so one call can move without
  moving the others.

### HTML safety

`esc()` (line 555) is the only escaping in the codebase. Every value interpolated into HTML — especially
model-generated text and PR titles — must go through it.

## Hardcoded configuration

There is no config file. These constants are edited in place:

- `ORGS` / `ORG_LABELS` — `unicity-aos` (labeled **Astrid**), `unicity-sphere`, `unicitynetwork`.
  Note the README says `unicity-astrid`; the code has always used `unicity-aos`.
- `MEMBERS` (13 handles) and `MEMBER_NAMES` (display names, only some filled in).
- Project board numbers and `BOARD_URLS` / `ORG_CFG` board links inside `render_standup_card`.
- The release milestone: `if release != 'June'` and `deadline = datetime(2026, 6, 30, ...)`, with the
  section still named `apr26_*` from an earlier milestone. Rolling to a new release means updating the
  field-value string, the deadline, and the "June release" badge text — the variable prefix is cosmetic.
- Status vocabularies: `DONE_STATUSES`, `IN_DEV`, `BLOCKED_STATUSES`, `STANDUP_DEV_L`, `STANDUP_TEST_L`.
  These must match the literal column names configured on the GitHub project boards.
- `ristik/ndsmt-experiments` is listed in the README as tracked but is not covered by either script; the
  page carries a footer note saying its commits need a manual check.

## Secrets and deployment

Repo secrets: `GH_PAT`, `ANTHROPIC_API_KEY`, `DISCORD_WEBHOOK_URL`. The weekly workflow uses the first two.

This repo is **public**, so its run logs are world-readable and its artifacts downloadable by any
signed-in GitHub user. The weekly report summarises private repos (`semanticd`, `codewall`, `concierge`
...) — the same exposure the Pages site already has, since it names them daily — but moving the report
anywhere more visible, or into the job summary, is a decision for the repo owner, not a formatting one. Pages serves the repo root from
`main` (`build_type: legacy`); `.nojekyll` keeps Jekyll from touching it.

### Two credentials, on purpose — do not collapse them back into one

- **`GH_PAT` — reads only.** A human's classic PAT. Needs `repo` (private repos across
  `unicitynetwork`, `unicity-aos`, `unicity-sphere`, `unicity-concierge`), `read:org`, and
  `read:project` (Projects v2 GraphQL — the SIF and Concierge boards are private projects and fetching
  them fails without it). Authorize it for each org if SSO is enforced.
- **`GH_PUSH_TOKEN` — the write.** Supplied by the workflow as `${{ github.token }}`, repo-scoped and
  owned by no person. `generate_briefing.py` falls back to `GH_TOKEN` when it is unset, so local runs
  and any non-Actions caller still work.

This split exists because the site went stale for ten days (17–24 Aug 2026) when the PAT owner left the
org: reads kept working against public repos, so the run looked healthy for five minutes and then died
on a bare `HTTP 404` at the final PUT. Putting the write on a personal token re-creates that failure.

**Degradation is invisible on the read side.** When a PAT loses org access it does not error — private
repos and private project boards simply vanish from results, and `gh_search` returns `[]`. The
`failed_sources` machinery in `discord_summary.py` catches API *failures*, not permission-scoped
*filtering*, so a quietly under-reporting run still looks green. If board counts or PR counts drop
sharply for no reason, suspect the PAT before suspecting the team.
