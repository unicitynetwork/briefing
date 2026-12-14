import urllib.request, urllib.parse, json, os, re, base64, time
from datetime import datetime, timedelta, timezone

GH_TOKEN      = os.environ['GH_TOKEN'].strip()
ANTHROPIC_KEY = os.environ['ANTHROPIC_API_KEY'].strip()

# ── 1. Window ─────────────────────────────────────────────────────────────────────────────────
now     = datetime.now(timezone.utc)
weekday = now.weekday()  # 0=Mon

if weekday == 0:
    window_start = (now - timedelta(days=3)).strftime('%Y-%m-%d')
    window_label = 'Friday \u2013 Sunday'
else:
    window_start = (now - timedelta(days=1)).strftime('%Y-%m-%d')
    window_label = (now - timedelta(days=1)).strftime('%A, %-d %B %Y')

window_end   = (now - timedelta(days=1)).strftime('%Y-%m-%d')
date_range   = f'{window_start}..{window_end}'
report_date  = now.strftime('%A, %-d %B %Y')
generated_at = now.strftime('%-d %B %Y, %H:%M UTC')
print(f'Window: {date_range} ({window_label})')

# ── 2. Helpers ──────────────────────────────────────────────────────────────────────────────
# Every fetch below degrades to an empty result so one dead endpoint cannot sink the report.
# That is right for a single flaky call and wrong for a broken credential: on 2026-08-24 an
# empty GH_PAT made all 100+ calls 401, every section rendered empty, and the run published
# "0 PRs, no activity" over a good page and still exited 0. Count auth failures so §12 can
# tell "quiet weekend" apart from "we cannot see anything".
fetch_failures = {'auth': 0, 'other': 0}

def note_fetch_failure(exc):
    # Only 401 is unambiguously a bad credential. 403/429 are usually GitHub rate limiting
    # (the involves sweep fires ~78 searches), and a transient limit must not block a report
    # whose data is otherwise fine — the blackout check below still catches the total-loss case.
    code = getattr(exc, 'code', None)
    fetch_failures['auth' if code == 401 else 'other'] += 1

def gh_search(q, per_page=50):
    url = 'https://api.github.com/search/issues?q=' + urllib.parse.quote(q) + f'&per_page={per_page}'
    req = urllib.request.Request(url, headers={
        'Authorization': f'token {GH_TOKEN}',
        'Accept': 'application/vnd.github.v3+json',
        'User-Agent': 'unicity-briefing'
    })
    try:
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read()).get('items', [])
    except Exception as e:
        note_fetch_failure(e)
        print(f'  search error: {e} | {q[:80]}')
        return []

def gh_graphql(query, variables=None):
    payload = json.dumps({'query': query, 'variables': variables or {}}).encode()
    req = urllib.request.Request('https://api.github.com/graphql', data=payload,
        headers={'Authorization': f'bearer {GH_TOKEN}', 'Content-Type': 'application/json',
                 'User-Agent': 'unicity-briefing'})
    try:
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read())
    except Exception as e:
        note_fetch_failure(e)
        print(f'  graphql error: {e}')
        return {}

# Model per call, chosen by measured A/B on real 2026-08-21..23 data, not by vibes:
#   themes     -> Sonnet. Haiku dropped the whole Astrid section (0 themes for an org with 2 PRs).
#   narratives -> Sonnet. Haiku fabricated a headline count (said 26 merged for jvsteiner; truth 15).
#   attention  -> Haiku.  Sonnet reproduces PR titles' own quotes UNESCAPED inside the JSON string
#                 ("bft-core #11 "EVM" ..."), which is why this card has been silently missing for
#                 months. Haiku parenthesises instead. This is luck, not a guarantee — the durable
#                 fix is structured outputs (output_config.format), which Haiku 4.5 supports.
# Each call falls back to the other model if its first choice errors.
SONNET = 'claude-sonnet-5'
HAIKU  = 'claude-haiku-4-5-20251001'

# thinking is ON BY DEFAULT on Sonnet 5 (it was off on Sonnet 4.6), and max_tokens caps
# thinking + output together. Measured: with adaptive thinking the themes call hits the
# 3000 cap and returns truncated JSON (stop_reason=max_tokens). These are summarisation
# tasks, so disable it — that is also 2x faster and cheaper than 4.6 was.
def claude(prompt, max_tokens=3000, model=SONNET, schema=None):
    for model in (model, HAIKU if model != HAIKU else SONNET):
        try:
            body = {'model': model, 'max_tokens': max_tokens,
                    'messages': [{'role': 'user', 'content': prompt}],
                    'thinking': {'type': 'disabled'}}
            if schema:
                body['output_config'] = {'format': {'type': 'json_schema', 'schema': schema}}
            payload = json.dumps(body).encode()
            req = urllib.request.Request('https://api.anthropic.com/v1/messages', data=payload,
                headers={'x-api-key': ANTHROPIC_KEY, 'anthropic-version': '2023-06-01',
                         'content-type': 'application/json'})
            with urllib.request.urlopen(req) as r:
                resp = json.loads(r.read())
            raw = re.sub(r'^```[a-z]*\n?', '', resp['content'][0]['text'].strip()).rstrip('`').strip()
            print(f'Claude OK ({model})')
            return raw
        except Exception as e:
            print(f'Claude error ({model}): {e}')
    return None

ORGS = ['unicity-aos', 'unicity-sphere', 'unicitynetwork']
ORG_LABELS = {'unicity-aos': 'Astrid', 'unicity-sphere': 'Sphere', 'unicitynetwork': 'Unicity Network'}
MEMBERS = ['joshuajbouw','MastaP','igmahl','KruGoL','ristik','martti007','jvsteiner',
           'ahtotruu','b3y0urs3lf','jait91','lploom','vrogojin','0xt1mo']
MEMBER_NAMES = {
    'joshuajbouw':'Joshua J. Bouw', 'MastaP':'Pavel Grigorenko',
    'igmahl':'Igor Mahlinovski',    'KruGoL':'Alexander Khrushkov',
    'ristik':'Risto Laanoja',       'martti007':'Martti Marran',
    'jvsteiner':'Jamie Steiner',
}

# ── 3. Merged PRs ─────────────────────────────────────────────────────────────────────────────
org_prs = {}; all_prs = []; releases = []; contributors = set(); merged_keys = set()

for org in ORGS:
    prs = gh_search(f'org:{org} is:pr is:merged merged:{date_range}', per_page=100)
    time.sleep(2)
    org_prs[org] = prs; all_prs.extend(prs)
    for pr in prs:
        contributors.add(pr['user']['login'])
        repo = pr['repository_url'].split('/')[-1]
        merged_keys.add((repo, pr['number']))
        m = re.search(r'v\d+\.\d+\.\d+', pr['title'])
        if m and re.search(r'chore:\s*release|release\s+v', pr['title'].lower()):
            releases.append(f'{repo} {m.group()}')

total_merged = len(all_prs)
print(f'Merged PRs: {total_merged}')

# ── 4. Long-standing open PRs — BEFORE involves sweep to avoid rate limit
cutoff = (now - timedelta(days=7)).strftime('%Y-%m-%d')
long_prs = []
for org in ORGS:
    long_prs.extend(gh_search(f'org:{org} is:pr is:open created:<{cutoff}', per_page=100))
    time.sleep(2)
long_prs.sort(key=lambda p: p['created_at'])
print(f'Long-standing open PRs: {len(long_prs)}')

# ── 4c. June release tracking ─────────────────────────────────────────────────────────────────
RELEASE_Q = '''
query($cursor: String) {
  organization(login: "unicitynetwork") {
    projectV2(number: 1) {
      items(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          fieldValues(first: 20) {
            nodes {
              ... on ProjectV2ItemFieldSingleSelectValue {
                name
                field { ... on ProjectV2SingleSelectField { name } }
              }
            }
          }
          content {
            ... on Issue {
              number title url state
              repository { name }
              assignees(first: 3) { nodes { login } }
            }
          }
        }
      }
    }
  }
}'''

apr26_all = []; apr26_open = []; apr26_done_items = []
apr26_by_status = {}
DONE_STATUSES_APR = {'done', 'closed', 'complete', 'completed', 'shipped'}
deadline         = datetime(2026, 6, 30, tzinfo=timezone.utc)
days_to_deadline = max(0, (deadline - now).days)

apr26_cursor = None
while True:
    result = gh_graphql(RELEASE_Q, {'cursor': apr26_cursor})
    try:
        pd = result['data']['organization']['projectV2']['items']
        for node in pd['nodes']:
            fvs = node.get('fieldValues', {}).get('nodes', [])
            status = None; release = None
            for fv in fvs:
                if not fv or 'name' not in fv or not isinstance(fv.get('field'), dict): continue
                fname = fv['field'].get('name', '').lower()
                if fname == 'status':  status  = fv['name']
                if fname == 'release': release = fv['name']
            if release != 'June': continue
            c = node.get('content')
            if not c or not c.get('title'): continue
            status = status or 'No Status'
            assignees = [a['login'] for a in c.get('assignees', {}).get('nodes', [])]
            item = {
                'title':     c.get('title', ''),
                'url':       c.get('url', ''),
                'repo':      c.get('repository', {}).get('name', ''),
                'number':    c.get('number'),
                'status':    status,
                'assignees': assignees,
            }
            apr26_all.append(item)
            if status.lower() in DONE_STATUSES_APR:
                apr26_done_items.append(item)
            else:
                apr26_open.append(item)
                apr26_by_status.setdefault(status, []).append(item)
        if not pd['pageInfo']['hasNextPage']: break
        apr26_cursor = pd['pageInfo']['endCursor']
    except Exception as e:
        print(f'  June release fetch failed: {e}'); break

apr26_total = len(apr26_all)
apr26_pct   = int(len(apr26_done_items) / apr26_total * 100) if apr26_total else 0
print(f'June release: {len(apr26_done_items)}/{apr26_total} done ({apr26_pct}%), {days_to_deadline} days left, {len(apr26_open)} open')

# ── 5. Board fetch — paginated, includes assignees for standup dashboard
BOARD_Q = '''
query($org: String!, $num: Int!, $cursor: String) {
  organization(login: $org) {
    projectV2(number: $num) {
      title
      items(first: 100, after: $cursor) {
        totalCount
        pageInfo { hasNextPage endCursor }
        nodes {
          fieldValues(first: 15) {
            nodes {
              ... on ProjectV2ItemFieldSingleSelectValue {
                name
                field { ... on ProjectV2SingleSelectField { name } }
              }
            }
          }
          content {
            ... on PullRequest {
              number title url state mergedAt isDraft
              repository { name }
              assignees(first: 3) { nodes { login } }
            }
            ... on Issue {
              number title url state closedAt
              repository { name }
              assignees(first: 3) { nodes { login } }
            }
          }
        }
      }
    }
  }
}'''

boards = {}; board_keys = set(); board_counts = {}
DONE_STATUSES = {'done','closed','complete','completed','shipped'}

for org in ORGS:
    all_nodes = []; cursor = None; page = 0; status_counts = {}
    while True:
        page += 1
        result = gh_graphql(BOARD_Q, {'org': org, 'num': 1, 'cursor': cursor})
        try:
            proj = result['data']['organization']['projectV2']
            pd   = proj['items']
            if page == 1: print(f'  Board {org} "{proj.get("title","")}" : {pd["totalCount"]} items')
            all_nodes.extend(pd['nodes'])
            if not pd['pageInfo']['hasNextPage']: break
            cursor = pd['pageInfo']['endCursor']
        except Exception as e:
            print(f'  Board {org} page {page} failed: {e}'); break

    items_out = []
    for node in all_nodes:
        status = None
        for fv in node.get('fieldValues',{}).get('nodes',[]):
            if fv and 'name' in fv and isinstance(fv.get('field'), dict):
                if 'status' in fv['field'].get('name','').lower():
                    status = fv.get('name'); break
        if status is None:
            for fv in node.get('fieldValues',{}).get('nodes',[]):
                if fv and 'name' in fv and isinstance(fv.get('field'), dict):
                    status = fv.get('name'); break
        c = node.get('content')
        if not c: continue
        repo   = c.get('repository',{}).get('name','')
        number = c.get('number')
        is_pr  = 'isDraft' in c or 'mergedAt' in c
        status = status or 'No Status'
        status_counts[status] = status_counts.get(status, 0) + 1
        assignees = [a['login'] for a in c.get('assignees',{}).get('nodes',[])]
        if repo and number: board_keys.add((repo, number))
        if status.lower() not in DONE_STATUSES:
            items_out.append({
                'status':    status,
                'type':      'pr' if is_pr else 'issue',
                'number':    number, 'repo': repo,
                'title':     c.get('title',''), 'url': c.get('url',''),
                'state':     c.get('state',''), 'merged_at': c.get('mergedAt'),
                'is_draft':  c.get('isDraft', False),
                'assignees': assignees,
            })
    boards[org] = items_out; board_counts[org] = status_counts
    print(f'  Board {org}: {len(items_out)} non-Done | {dict(sorted(status_counts.items()))}')

# ── 5b. SIF project board (project #4 in unicitynetwork) ─────────────────────────────────────
sif_items = []
sif_cursor = None
while True:
    result = gh_graphql(BOARD_Q, {'org': 'unicitynetwork', 'num': 4, 'cursor': sif_cursor})
    try:
        pd = result['data']['organization']['projectV2']['items']
        if not sif_items: print(f'  SIF board: {pd["totalCount"]} items')
        for node in pd['nodes']:
            status = None
            for fv in node.get('fieldValues',{}).get('nodes',[]):
                if fv and 'name' in fv and isinstance(fv.get('field'), dict):
                    if 'status' in fv['field'].get('name','').lower():
                        status = fv.get('name'); break
            if status is None:
                for fv in node.get('fieldValues',{}).get('nodes',[]):
                    if fv and 'name' in fv and isinstance(fv.get('field'), dict):
                        status = fv.get('name'); break
            c = node.get('content')
            if not c: continue
            repo      = c.get('repository',{}).get('name','')
            number    = c.get('number')
            status    = status or 'No Status'
            assignees = [a['login'] for a in c.get('assignees',{}).get('nodes',[])]
            if status.lower() not in DONE_STATUSES:
                sif_items.append({
                    'status':    status,
                    'number':    number, 'repo': repo,
                    'title':     c.get('title',''), 'url': c.get('url',''),
                    'assignees': assignees,
                })
        if not pd['pageInfo']['hasNextPage']: break
        sif_cursor = pd['pageInfo']['endCursor']
    except Exception as e:
        print(f'  SIF board failed: {e}'); break

print(f'SIF: {len(sif_items)} non-Done items')

# ── 5c. Concierge project board (project #1 in unicity-labs) ─────────────────────────────
concierge_items = []
concierge_cursor = None
while True:
    # unicity-concierge was renamed unicity-labs in Dec 2026. GraphQL returns NOT_FOUND for the old
    # login, which this loop catches and degrades to an empty board - the publish gate in §12 does not
    # trip on one empty board, so the page went out without the column and stayed green. Board #1 in
    # the new org is still the Concierge board.
    result = gh_graphql(BOARD_Q, {'org': 'unicity-labs', 'num': 1, 'cursor': concierge_cursor})
    try:
        pd = result['data']['organization']['projectV2']['items']
        if not concierge_items: print(f'  Concierge board: {pd["totalCount"]} items')
        for node in pd['nodes']:
            status = None
            for fv in node.get('fieldValues',{}).get('nodes',[]):
                if fv and 'name' in fv and isinstance(fv.get('field'), dict):
                    if 'status' in fv['field'].get('name','').lower():
                        status = fv.get('name'); break
            if status is None:
                for fv in node.get('fieldValues',{}).get('nodes',[]):
                    if fv and 'name' in fv and isinstance(fv.get('field'), dict):
                        status = fv.get('name'); break
            c = node.get('content')
            if not c: continue
            repo      = c.get('repository',{}).get('name','')
            number    = c.get('number')
            status    = status or 'No Status'
            assignees = [a['login'] for a in c.get('assignees',{}).get('nodes',[])]
            if status.lower() not in DONE_STATUSES:
                concierge_items.append({
                    'status':    status,
                    'number':    number, 'repo': repo,
                    'title':     c.get('title',''), 'url': c.get('url',''),
                    'assignees': assignees,
                })
        if not pd['pageInfo']['hasNextPage']: break
        concierge_cursor = pd['pageInfo']['endCursor']
    except Exception as e:
        print(f'  Concierge board failed: {e}'); break

print(f'Concierge: {len(concierge_items)} non-Done items')

# ── 6. Board issues ────────────────────────────────────────────────────────────────────────────
IN_DEV = {'In Dev','In Development','In Progress','In Review','Review','Test','Testing','Blocked','In Prod','Ready','Todo','Backlog'}
board_issues = []

for org, items in boards.items():
    label = ORG_LABELS.get(org, org)
    for item in items:
        repo, num, status, title, url = item['repo'], item['number'], item['status'], item['title'], item['url']
        if item['type'] == 'pr' and status in IN_DEV and (item['state'] == 'MERGED' or item.get('merged_at')):
            board_issues.append({'org': label, 'sev': 'stale',
                'msg': f'PR merged, still \u201c{status}\u201d on board',
                'title': title, 'url': url, 'ref': f'{repo} #{num}'})
        if status == 'No Status':
            board_issues.append({'org': label, 'sev': 'nostatus',
                'msg': 'No Status assigned', 'title': title, 'url': url, 'ref': f'{repo} #{num}'})

for pr in long_prs:
    repo = pr['repository_url'].split('/')[-1]
    if (repo, pr['number']) not in board_keys:
        pr_org = next((o for o in ORGS if f'/{o}/' in pr['repository_url']), '')
        board_issues.append({'org': ORG_LABELS.get(pr_org,'Unknown'), 'sev': 'missing',
            'msg': 'Open PR not tracked on any board',
            'title': pr['title'], 'url': pr['html_url'], 'ref': f'{repo} #{pr["number"]}'})

print(f'Board issues: {len(board_issues)}')

# ── 6b. Blocked items — simple list from board status column only
BLOCKED_STATUSES = {'blocked', 'blocking'}
BOARD_URLS = {
    'unicity-aos':  'https://github.com/orgs/unicity-aos/projects/1/views/1',
    'unicity-sphere':  'https://github.com/orgs/unicity-sphere/projects/1/views/1',
    'unicitynetwork':  'https://github.com/orgs/unicitynetwork/projects/1/views/17',
}
blocked_items = []
for org, items in boards.items():
    label = ORG_LABELS.get(org, org)
    for item in items:
        if item['status'].lower() in BLOCKED_STATUSES:
            blocked_items.append({
                'org':       label,
                'board_url': BOARD_URLS.get(org, ''),
                'type':      item['type'],
                'repo':      item['repo'],
                'number':    item['number'],
                'title':     item['title'],
                'url':       item['url'],
                'is_draft':  item.get('is_draft', False),
            })

print(f'Blocked items: {len(blocked_items)}')

# ── 7. involves sweep — 2.5s sleep keeps rate comfortably under 24/min
member_data = {m: {'authored_merged':[], 'authored_open':[], 'involved':[]} for m in MEMBERS}
seen_per_member = {m: set() for m in MEMBERS}

for member in MEMBERS:
    for org in ORGS:
        for kind in ('pr', 'issue'):
            items = gh_search(f'involves:{member} updated:>={window_start} is:{kind} org:{org}')
            time.sleep(2.5)
            for item in items:
                uid = (item['number'], item['repository_url'])
                if uid in seen_per_member[member]: continue
                seen_per_member[member].add(uid)
                is_author = item['user']['login'].lower() == member.lower()
                is_merged = bool(item.get('pull_request',{}).get('merged_at'))
                is_open   = item['state'] == 'open'
                if is_author and is_merged:   member_data[member]['authored_merged'].append(item)
                elif is_author and is_open:   member_data[member]['authored_open'].append(item)
                else:                         member_data[member]['involved'].append(item)

print('Involves sweep done')

# ── 8. Claude call 1 — thematic summaries ─────────────────────────────────────────────────────
def pr_lines(prs, limit=60):
    return '\n'.join(
        f'- [{pr["repository_url"].split("/")[-1]}] #{pr["number"]} "{pr["title"]}" by @{pr["user"]["login"]}'
        for pr in prs[:limit]
    )

theme_prompt = f"""You are writing the daily engineering briefing for the Unicity project.
Period: {window_label} | PRs merged: {total_merged} | Releases: {', '.join(releases) or 'none'}

=== unicity-aos ({len(org_prs.get('unicity-aos',[]))} PRs) ===
{pr_lines(org_prs.get('unicity-aos',[])) or 'No activity'}

=== unicity-sphere ({len(org_prs.get('unicity-sphere',[]))} PRs) ===
{pr_lines(org_prs.get('unicity-sphere',[])) or 'No activity'}

=== unicitynetwork ({len(org_prs.get('unicitynetwork',[]))} PRs) ===
{pr_lines(org_prs.get('unicitynetwork',[])) or 'No activity'}

For each org with activity, group PRs into 1-4 meaningful themes.
Each theme: title (punchy, max 10 words, name actual capability), repos (comma-sep), description (3-5 sentences, specific: name PR numbers, technical terms, what changed, why it matters).

Respond ONLY with valid JSON no fences:
{{"astrid":[{{"title":"...","repos":"...","description":"..."}}],"sphere":[...],"network":[...]}}"""

raw = claude(theme_prompt)
try:    themes = json.loads(raw)
except: themes = {'astrid':[], 'sphere':[], 'network':[]}

# ── 9. Claude call 2 — member narratives (dedicated, 6k tokens) ───────────────────────────────
def member_summary_lines():
    lines = []
    for member in MEMBERS:
        d = member_data[member]
        merged = d['authored_merged']; opened = d['authored_open']; inv = d['involved']
        if not merged and not opened and not inv: continue
        merged_items = ', '.join(f'{pr["repository_url"].split("/")[-1]} #{pr["number"]} "{pr["title"]}"' for pr in merged[:15])
        open_items   = ', '.join(f'{pr["repository_url"].split("/")[-1]} #{pr["number"]} "{pr["title"]}"' for pr in opened[:6])
        inv_items    = ', '.join(f'{it["repository_url"].split("/")[-1]} #{it["number"]} "{it["title"]}"' for it in inv[:6])
        lines.append(f'@{member} ({MEMBER_NAMES.get(member, "")}):')
        if merged_items: lines.append(f'  merged: {merged_items}')
        if open_items:   lines.append(f'  open PRs: {open_items}')
        if inv_items:    lines.append(f'  involved: {inv_items}')
    return '\n'.join(lines)

narrative_prompt = f"""You are writing the daily engineering briefing for the Unicity project. Period: {window_label}.

TEAM ACTIVITY THIS WINDOW:
{member_summary_lines() or 'No activity'}

For each active team member write a narrative (2-3 sentences, specific: mention PR numbers, repo names, what they merged, what's open, what they reviewed). Also write 2-4 short tags.

Example: "35 PRs merged: sdk-rust #7 + 7 capsule doc PRs + v0.3.0 release + 16 sdk-bump PRs across all capsule repos. 4 PRs open targeting state support and richer capsule memory/identity."
Example tags: ["35 merged", "sdk-rust v0.3.0", "all capsule repos"]

Respond ONLY with valid JSON object mapping username to narrative — no fences, no wrapper key:
{{"joshuajbouw":{{"detail":"...","tags":["tag1","tag2"]}},"MastaP":{{"detail":"...","tags":["tag1"]}},...}}"""

raw2 = claude(narrative_prompt, max_tokens=6000)
try:
    member_narratives = json.loads(raw2)
    print(f'Narratives OK: {len(member_narratives)} members')
except Exception as e:
    print(f'Narrative parse error: {e}')
    member_narratives = {}

# ── 9b. Claude call 3 — needs attention (separate, 1.5k tokens) ──────────────────────────────
def long_pr_summary():
    return '\n'.join(
        f'- {pr["repository_url"].split("/")[-1]} #{pr["number"]} "{pr["title"]}" by @{pr["user"]["login"]}'
        f' — open {(now - datetime.fromisoformat(pr["created_at"].replace("Z","+00:00"))).days} days'
        for pr in long_prs[:15]
    )

attention_prompt = f"""You are writing the daily engineering briefing for the Unicity project. Period: {window_label}.

LONG-STANDING OPEN PRs (>7 days):
{long_pr_summary() or 'None'}

BOARD ISSUES:
{chr(10).join(f'- [{i["sev"].upper()}] {i["ref"]} ({i["org"]}): {i["title"]} — {i["msg"]}' for i in board_issues[:20]) or 'None'}

Write 3-6 "Needs attention" items. Name exact PR/issue, age, owner, blocker, action needed.
Pick the badge and colour that best fit each item."""

# Schema-enforced. This card produced NOTHING on every run for months: the prompt feeds PR
# titles wrapped in quotes and the model echoed them unescaped inside its JSON string
# ('"title":"bft-core #11 "EVM" ...'), failing json.loads. Asking for valid JSON in prose
# could not fix that — routing the call to a different model only changed which run it
# broke on. Constrained decoding makes it structurally impossible.
ATTENTION_SCHEMA = {
    'type': 'object',
    'properties': {'items': {'type': 'array', 'items': {
        'type': 'object',
        'properties': {
            'title':       {'type': 'string'},
            'badge':       {'type': 'string', 'enum': ['review needed', 'decision needed',
                                                       'close or revive', 'assign reviewer',
                                                       'unblock', 'critical']},
            'badge_color': {'type': 'string', 'enum': ['purple', 'amber', 'blue', 'red', 'green']},
            'detail':      {'type': 'string'},
        },
        'required': ['title', 'badge', 'badge_color', 'detail'],
        'additionalProperties': False}}},
    'required': ['items'],
    'additionalProperties': False,
}

raw3 = claude(attention_prompt, max_tokens=1500, schema=ATTENTION_SCHEMA)
try:
    needs_attention = json.loads(raw3)['items']
    print(f'Needs attention OK: {len(needs_attention)} items')
except Exception as e:
    print(f'Needs attention parse error: {e}')
    needs_attention = []

# ── 9c. Claude call 4 — June release sentiment ───────────────────────────────────────────────
def apr26_open_lines():
    lines = []
    for status in ['Todo', 'In Dev', 'Test', 'Blocked', 'No Status']:
        items = apr26_by_status.get(status, [])
        if not items: continue
        lines.append(f'{status} ({len(items)}):')
        for it in items[:10]:
            owner = ', '.join(it['assignees']) if it['assignees'] else 'unassigned'
            lines.append(f'  - [{it["repo"]}] {it["title"]} (@{owner})')
    return '\n'.join(lines)

apr26_sentiment = {'sentiment': 'unknown', 'badge_color': 'amber', 'moving': [], 'risks': []}
if apr26_total > 0:
    sentiment_prompt = f"""You are assessing the June 2026 release for the Unicity project.
Deadline: June 30, 2026 ({days_to_deadline} days from now)
Progress: {len(apr26_done_items)} of {apr26_total} items done ({apr26_pct}%)

Open items ({len(apr26_open)} remaining):
{apr26_open_lines() or 'None'}

Produce a structured release readiness assessment:
1. "sentiment": one of "on track", "at risk", "critical"
2. "badge_color": "green" / "amber" / "red"
3. "moving": 3-5 items — what is actively progressing. Each: "title" (max 8 words), "detail" (1-2 sentences, specific: tasks, repos, owners).
4. "risks": 3-6 items — concerns. Each: "title" (max 8 words), "detail" (1-3 sentences, name exact tasks blocked, dependency chains, concentration risk, unassigned work).

Be direct. Use repo names and owner handles.

Respond ONLY with valid JSON no fences:
{{"sentiment":"...","badge_color":"...","moving":[{{"title":"...","detail":"..."}}],"risks":[{{"title":"...","detail":"..."}}]}}"""

    raw4 = claude(sentiment_prompt, max_tokens=1200)
    try:
        apr26_sentiment = json.loads(raw4)
        print(f'June release sentiment: {apr26_sentiment.get("sentiment")} | {len(apr26_sentiment.get("moving",[]))} moving, {len(apr26_sentiment.get("risks",[]))} risks')
    except Exception as e:
        print(f'June release sentiment parse error: {e}')

# ── 10. HTML helpers ────────────────────────────────────────────────────────────────────────────
def esc(s):
    return str(s).replace('&','&amp;').replace('<','&lt;').replace('>','&gt;').replace('"','&quot;')

def age_days(ts):
    return (now - datetime.fromisoformat(ts.replace('Z','+00:00'))).days

def age_class(ts):
    d = age_days(ts)
    if d >= 90: return 'age-critical'
    if d >= 30: return 'age-high'
    if d >= 14: return 'age-medium'
    return 'age-low'

def pr_dot_class(title):
    t = title.lower()
    if re.search(r'chore:\s*release|release\s+v\d', t): return 'tl-rel'
    if t.startswith('fix') or t.startswith('revert'):   return 'tl-fix'
    if t.startswith('feat') or t.startswith('add '):    return 'tl-feat'
    if t.startswith('chore') or t.startswith('ci') or t.startswith('bump'): return 'tl-chore'
    if t.startswith('refactor'): return 'tl-refactor'
    return 'tl-done'

def fmt_time(ts):
    try:
        dt = datetime.fromisoformat(ts.replace('Z','+00:00')) + timedelta(hours=2)
        return dt.strftime('%a %H:%M')
    except: return ''

def build_timeline(prs):
    if not prs: return ''
    def get_ts(pr):
        return pr.get('pull_request',{}).get('merged_at') or pr.get('closed_at') or pr.get('updated_at') or ''
    sorted_prs = sorted(prs, key=get_ts)
    groups, grp, cur = [], [], None
    for pr in sorted_prs:
        ts_str = get_ts(pr)
        if not ts_str: continue
        try: ts = datetime.fromisoformat(ts_str.replace('Z','+00:00'))
        except: continue
        if cur is None or (ts - cur).total_seconds() <= 300:
            grp.append((ts, pr)); cur = cur or ts
        else:
            if grp: groups.append(grp)
            grp, cur = [(ts, pr)], ts
    if grp: groups.append(grp)
    out = '<div class="timeline">'
    for group in groups:
        times = [t for t,_ in group]
        t_start = fmt_time(times[0].strftime('%Y-%m-%dT%H:%M:%SZ'))
        if len(times) > 1:
            t_end = fmt_time(times[-1].strftime('%Y-%m-%dT%H:%M:%SZ'))
            t_label = t_start if t_start == t_end else f'{t_start.split(" ")[0]} {t_start.split(" ")[1]}\u2013{t_end.split(" ")[1]}'
        else:
            t_label = t_start
        prs_g = [pr for _,pr in group]
        if len(prs_g) == 1:
            pr = prs_g[0]; repo = pr['repository_url'].split('/')[-1]
            label = f'<a href="{esc(pr["html_url"])}" class="tl-link">{esc(repo)} #{pr["number"]}</a> \u2014 {esc(pr["title"])}'
            out += f'<div class="tl-item {pr_dot_class(pr["title"])}"><span class="tl-time">{esc(t_label)}</span><span class="tl-label">{label}</span></div>'
        else:
            parts = [f'<a href="{esc(pr["html_url"])}" class="tl-link">{esc(pr["repository_url"].split("/")[-1])} #{pr["number"]}</a> ({esc(pr["title"])})' for pr in prs_g]
            out += f'<div class="tl-item {pr_dot_class(prs_g[0]["title"])}"><span class="tl-time">{esc(t_label)}</span><span class="tl-label">{" &middot; ".join(parts)}</span></div>'
    return out + '</div>'

def theme_cards(tlist, color):
    if not tlist:
        return '<p style="font-size:13px;color:#888;padding:4px 0">No activity this period.</p>'
    out = ''
    for t in tlist:
        out += f'''<div class="event-row"><div class="event-dot" style="background:{color}"></div>
  <div class="event-body">
    <div class="event-title">{esc(t.get("title",""))}</div>
    <div class="event-detail">{esc(t.get("description",""))}</div>
    <div class="event-meta"><code>{esc(t.get("repos",""))}</code></div>
  </div></div>'''
    return out

def org_card(org_key, badge_class, border_color, dot_color, theme_key, n_prs):
    prs = org_prs.get(org_key, []); tlist = themes.get(theme_key, [])
    label = ORG_LABELS.get(org_key, org_key)
    html  = f'<div class="card" style="border-color:{border_color}">'
    html += f'<div class="org-header"><span class="badge {badge_class}">{esc(label)}</span>'
    html += f'<span style="font-size:13px;color:#666">{n_prs} PRs merged</span></div>'
    html += theme_cards(tlist, dot_color)
    if len(prs) >= 5:
        html += f'<p class="section-title" style="margin-top:14px">Timeline \u2014 {esc(window_label)}</p>'
        html += build_timeline(prs)
    return html + '</div>'

def board_status_line(org):
    counts = board_counts.get(org, {})
    if not counts: return ''
    done_key = next((k for k in counts if k.lower() in DONE_STATUSES), None)
    done_val = counts.get(done_key, 0) if done_key else 0
    parts = [f'{k} {v}' for k,v in sorted(counts.items()) if k.lower() not in DONE_STATUSES]
    if done_val: parts.append(f'Done {done_val}')
    return ' \u00b7 '.join(parts)

def render_standup_card():
    STANDUP_DEV_L  = {'in dev', 'in development', 'in progress', 'in review', 'review'}
    STANDUP_TEST_L = {'test', 'testing', 'in test', 'qa'}

    ORG_CFG = {
        'unicity-aos': {
            'label': 'Astrid',
            'dot':   '#7F77DD',
            'bg':    '#EEEDFE',
            'text':  '#3C3489',
            'board': 'https://github.com/orgs/unicity-aos/projects/1/views/1',
        },
        'unicity-sphere': {
            'label': 'Sphere',
            'dot':   '#1D9E75',
            'bg':    '#E1F5EE',
            'text':  '#085041',
            'board': 'https://github.com/orgs/unicity-sphere/projects/1/views/1',
        },
        'unicitynetwork': {
            'label': 'Protocol',
            'dot':   '#378ADD',
            'bg':    '#E6F1FB',
            'text':  '#0C447C',
            'board': 'https://github.com/orgs/unicitynetwork/projects/1/views/17',
        },
        '_sif': {
            'label': 'SIF',
            'dot':   '#6366F1',
            'bg':    '#EEF2FF',
            'text':  '#3730A3',
            'board': 'https://github.com/orgs/unicitynetwork/projects/4/views/2',
        },
        '_concierge': {
            'label': 'Concierge',
            'dot':   '#0891B2',
            'bg':    '#E0F7FA',
            'text':  '#0E4F5E',
            'board': 'https://github.com/orgs/unicity-labs/projects/1/views/1',
            # This page is public. Concierge's work is publishable except where it names a client,
            # a client-specific integration or the handling of a client's data - and a board column
            # is raw item titles and assignees, 187 of them on 11 Dec 2026, so there is nothing to
            # read the exception off. Titles cannot be filtered for a client nobody has listed yet,
            # and the repo names alone carry integrations (crossmint-capsule is public). So this
            # column publishes its counts and its board link and withholds the items; everything
            # else on the page is a product update, which is publishable as it stands.
            'titles': False,
        },
    }

    def standup_item(item, kind='dev'):
        title  = item['title']
        short  = title[:56] + '\u2026' if len(title) > 56 else title
        ref    = f'{item["repo"]} #{item["number"]}'
        owners = item.get('assignees', [])
        owner_str   = '\u00a0'.join(f'@{a}' for a in owners) if owners else 'unassigned'
        is_sif = kind.startswith('sif')
        is_con = kind.startswith('con')
        if is_con:
            owner_color = '#0891B2' if 'dev' in kind else '#D97706'
            item_bg = 'rgba(8,145,178,0.06)'; border = 'rgba(8,145,178,0.25)'
            if 'test' in kind:
                item_bg = 'rgba(217,119,6,0.07)'; border = 'rgba(217,119,6,0.3)'
        elif is_sif:
            owner_color = '#6366F1' if 'dev' in kind else '#D97706'
            item_bg = 'rgba(99,102,241,0.06)'; border = 'rgba(99,102,241,0.25)'
            if 'test' in kind:
                item_bg = 'rgba(217,119,6,0.07)'; border = 'rgba(217,119,6,0.3)'
        else:
            owner_color = '#7F77DD' if kind == 'dev' else '#D97706'
            item_bg = 'rgba(55,138,221,0.06)' if kind == 'dev' else 'rgba(217,119,6,0.07)'
            border  = 'rgba(55,138,221,0.25)' if kind == 'dev' else 'rgba(217,119,6,0.3)'
        if not owners: owner_color = '#bbb'
        return f'''<a href="{esc(item['url'])}" style="text-decoration:none;display:block;margin-bottom:5px">
  <div style="background:{item_bg};border:1px solid {border};border-radius:6px;padding:6px 8px">
    <code style="font-size:10px;color:#888;background:transparent;padding:0;display:block;margin-bottom:2px">{esc(ref)}</code>
    <div style="font-size:12px;font-weight:500;color:#1a1a18;line-height:1.35;margin-bottom:3px">{esc(short)}</div>
    <div style="font-size:11px;font-family:'SF Mono',Monaco,monospace;color:{owner_color};font-weight:500">{esc(owner_str)}</div>
  </div>
</a>'''

    def withheld(n):
        """A column that keeps its counts and withholds its items."""
        word = 'item' if n == 1 else 'items'
        return ('<div style="font-size:12px;color:#8a8a8a;padding:5px 0;font-style:italic">'
                f'{n} {word} \u00b7 titles not published</div>')

    def render_col(key, item_list):
        cfg      = ORG_CFG[key]
        dev      = [i for i in item_list if i['status'].lower() in STANDUP_DEV_L]
        test     = [i for i in item_list if i['status'].lower() in STANDUP_TEST_L]
        is_sif   = key == '_sif'
        is_con   = key == '_concierge'
        titles   = cfg.get('titles', True)
        dev_kind  = 'sif_dev' if is_sif else ('con_dev' if is_con else 'dev')
        test_kind = 'sif_test' if is_sif else ('con_test' if is_con else 'test')

        out  = f'<div style="padding:14px 15px;border-right:1px solid rgba(0,0,0,0.07);flex:1;min-width:0">'
        out += f'''<div style="display:flex;align-items:center;gap:7px;margin-bottom:12px;padding-bottom:9px;border-bottom:2px solid {cfg['dot']}">
  <div style="width:9px;height:9px;border-radius:50%;background:{cfg['dot']};flex-shrink:0"></div>
  <span style="font-size:13px;font-weight:700;color:{cfg['text']}">{cfg['label']}</span>
  <a href="{cfg['board']}" style="font-size:10px;color:{cfg['dot']};font-family:'SF Mono',Monaco,monospace;text-decoration:none;margin-left:auto;opacity:.7">board \u2197</a>
</div>'''

        out += f'<div style="font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:.07em;color:#378ADD;margin-bottom:6px">\U0001f527\u00a0In Progress\u00a0({len(dev)})</div>'
        if dev and not titles:
            out += withheld(len(dev))
        elif dev:
            for item in dev:
                out += standup_item(item, dev_kind)
        else:
            out += '<div style="font-size:12px;color:#bbb;padding:5px 0;font-style:italic">\u2713 Nothing in progress</div>'

        out += f'<div style="font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:.07em;color:#D97706;margin:10px 0 6px">\U0001f9ea\u00a0In Test\u00a0({len(test)})</div>'
        if test and not titles:
            out += withheld(len(test))
        elif test:
            for item in test[:4]:
                out += standup_item(item, test_kind)
            if len(test) > 4:
                out += f'<div style="font-size:11px;color:#aaa;padding:2px 0">+ {len(test)-4} more</div>'
        else:
            out += '<div style="font-size:12px;color:#bbb;padding:5px 0;font-style:italic">\u2713 Nothing in test</div>'

        out += '</div>'
        return out

    all_sources = {
        'unicity-aos': boards.get('unicity-aos', []),
        'unicity-sphere':  boards.get('unicity-sphere', []),
        'unicitynetwork':  boards.get('unicitynetwork', []),
        '_sif':            sif_items,
        '_concierge':      concierge_items,
    }
    total_dev  = sum(len([i for i in v if i['status'].lower() in STANDUP_DEV_L])  for v in all_sources.values())
    total_test = sum(len([i for i in v if i['status'].lower() in STANDUP_TEST_L]) for v in all_sources.values())

    out  = '<div style="background:#fff;border:0.5px solid rgba(0,0,0,0.12);border-radius:12px;overflow:hidden;margin-bottom:12px">'
    out += f'<div style="background:#111827;padding:12px 20px;display:flex;align-items:center;gap:10px">'
    out += f'<span style="font-size:14px;font-weight:700;color:#fff;letter-spacing:-.01em">Daily Standup</span>'
    out += f'<span style="font-size:13px;color:rgba(255,255,255,.4)">{esc(report_date)}</span>'
    out += f'<div style="margin-left:auto;display:flex;gap:16px;align-items:center">'
    out += f'<span style="font-size:12px;color:rgba(255,255,255,.55)"><span style="color:#6FA3E0;font-weight:700">{total_dev}</span> in progress</span>'
    out += f'<span style="font-size:12px;color:rgba(255,255,255,.55)"><span style="color:#F0B429;font-weight:700">{total_test}</span> in test</span>'
    out += '</div></div>'
    out += '<div style="display:flex">'
    out += render_col('unicity-aos', boards.get('unicity-aos', []))
    out += render_col('unicity-sphere',  boards.get('unicity-sphere', []))
    out += render_col('unicitynetwork',  boards.get('unicitynetwork', []))
    out += render_col('_sif',            sif_items)
    out += render_col('_concierge',      concierge_items)
    out += '</div></div>'
    return out

def render_board_section():
    if not board_issues and not any(board_counts.values()):
        return '<p style="font-size:13px;color:#888;padding:8px 0">No board issues detected \u2014 all active items correctly tracked.</p>'
    SEV_LABELS = {
        'stale':    ('\u26a0 STALE STATUS', '#D97706'),
        'nostatus': ('\u2298 NO STATUS',    '#3C3489'),
        'missing':  ('\u2717 NOT ON BOARD', '#791F1F'),
    }
    CHIP_CLASS = {'stale': 'chip-stale', 'nostatus': 'chip-nostatus', 'missing': 'chip-miss'}
    org_order = ['Astrid', 'Sphere', 'Unicity Network']
    by_org = {}
    for issue in board_issues[:40]:
        by_org.setdefault(issue['org'], []).append(issue)
    org_keys  = {'Astrid': 'unicity-aos', 'Sphere': 'unicity-sphere', 'Unicity Network': 'unicitynetwork'}
    board_urls = {
        'Astrid':          'https://github.com/orgs/unicity-aos/projects/1/views/1',
        'Sphere':          'https://github.com/orgs/unicity-sphere/projects/1/views/1',
        'Unicity Network': 'https://github.com/orgs/unicitynetwork/projects/1/views/17',
    }
    out = ''
    for org_label in org_order:
        org_key     = org_keys.get(org_label, '')
        status_line = board_status_line(org_key)
        board_url   = board_urls.get(org_label, '')
        org_issues  = by_org.get(org_label, [])
        link_html   = f' <a href="{board_url}" style="font-size:11px;color:#378ADD;font-family:\'SF Mono\',monospace;text-decoration:none">board \u2197</a>' if board_url else ''
        status_html = f'<span style="font-size:11px;color:#888;margin-left:8px">{status_line}</span>' if status_line else ''
        out += f'<p class="section-title">{esc(org_label)}{link_html}{status_html}</p>'
        if not org_issues:
            out += '<p style="font-size:12px;color:#888;margin-bottom:10px">\u2713 No issues detected.</p>'
            continue
        by_sev = {}
        for issue in org_issues:
            by_sev.setdefault(issue['sev'], []).append(issue)
        for sev in ('stale', 'nostatus', 'missing'):
            items = by_sev.get(sev, [])
            if not items: continue
            label_text, label_color = SEV_LABELS[sev]
            chip_cls = CHIP_CLASS[sev]
            out += f'<div class="board-wrap"><div class="board-head"><span style="font-size:11px;font-weight:700;color:{label_color}">{label_text}</span></div>'
            for issue in items:
                out += f'''<div class="board-row">
  <span class="chip {chip_cls}">{sev.upper()}</span>
  <div class="board-body">
    <div class="board-title"><a href="{esc(issue['url'])}" class="pr-link">{esc(issue['title'])}</a></div>
    <div class="board-detail"><code>{esc(issue['ref'])}</code> \u00b7 {esc(issue['msg'])}</div>
  </div></div>'''
            out += '</div>'
    return out

def render_blocked_items():
    if not blocked_items: return ''
    org_order = ['Astrid', 'Sphere', 'Unicity Network']
    by_org = {}
    for item in blocked_items:
        by_org.setdefault(item['org'], []).append(item)
    out = ''
    for org_label in org_order:
        items = by_org.get(org_label, [])
        if not items: continue
        board_url = items[0]['board_url']
        link_html = f' <a href="{board_url}" style="font-size:11px;color:#378ADD;font-family:\'SF Mono\',monospace;text-decoration:none">board \u2197</a>' if board_url else ''
        out += f'<p class="section-title">{esc(org_label)}{link_html}</p>'
        out += '<div class="board-wrap"><div class="board-head"><span style="font-size:11px;font-weight:700;color:#791F1F">\u26d4 BLOCKED</span></div>'
        for item in items:
            kind  = 'PR' if item['type'] == 'pr' else 'Issue'
            draft = ' <span class="draft-tag">Draft</span>' if item.get('is_draft') else ''
            out += f'''<div class="board-row">
  <span class="chip chip-blocked">{kind}</span>
  <div class="board-body">
    <div class="board-title"><a href="{esc(item['url'])}" class="pr-link">{esc(item['title'])}</a>{draft}</div>
    <div class="board-detail"><code>{esc(item['repo'])} #{item['number']}</code></div>
  </div></div>'''
        out += '</div>'
    return out

def render_needs_attention():
    if not needs_attention: return ''
    BADGE_COLORS = {
        'purple': 'background:#EEEDFE;color:#3C3489', 'amber': 'background:#FAEEDA;color:#633806',
        'blue':   'background:#E6F1FB;color:#0C447C', 'red':   'background:#FCEBEB;color:#791F1F',
        'green':  'background:#E1F5EE;color:#085041',
    }
    DOT_COLORS = {'purple':'#7F77DD','amber':'#EF9F27','blue':'#378ADD','red':'#E24B4A','green':'#1D9E75'}
    out = ''
    for item in needs_attention[:6]:
        color     = item.get('badge_color', 'amber')
        badge_css = BADGE_COLORS.get(color, BADGE_COLORS['amber'])
        dot_color = DOT_COLORS.get(color, '#EF9F27')
        detail    = esc(item.get('detail',''))
        out += f'''<div class="event-row">
  <div class="event-dot" style="background:{dot_color}"></div>
  <div class="event-body">
    <div class="event-title">{esc(item.get("title",""))}</div>
    {f'<div class="event-detail">{detail}</div>' if detail else ''}
    <div class="event-meta"><span class="badge" style="{badge_css}">{esc(item.get("badge",""))}</span></div>
  </div></div>'''
    return out

def render_apr26_card():
    if not apr26_total: return ''
    sentiment    = apr26_sentiment.get('sentiment', 'unknown')
    badge_color  = apr26_sentiment.get('badge_color', 'amber')
    moving       = apr26_sentiment.get('moving', [])
    risks        = apr26_sentiment.get('risks', [])
    BADGE_CSS    = {
        'green': 'background:#E1F5EE;color:#085041',
        'amber': 'background:#FAEEDA;color:#633806',
        'red':   'background:#FCEBEB;color:#791F1F',
    }
    BORDER_COLOR = {'green': '#1D9E75', 'amber': '#EF9F27', 'red': '#E24B4A'}
    badge_css    = BADGE_CSS.get(badge_color, BADGE_CSS['amber'])
    border_color = BORDER_COLOR.get(badge_color, '#EF9F27')
    bar_color    = BORDER_COLOR.get(badge_color, '#EF9F27')
    board_link   = 'https://github.com/orgs/unicitynetwork/projects/1/views/20'

    status_chips = ''
    for status in ['In Dev', 'Todo', 'Test', 'Blocked', 'No Status']:
        items = apr26_by_status.get(status, [])
        if items:
            status_chips += f'<span style="font-size:11px;color:#555;margin-right:14px"><strong>{len(items)}</strong> {esc(status)}</span>'

    out  = f'<div class="card" style="border-color:{border_color}">'
    out += f'<div class="org-header">'
    out += f'<span class="badge" style="{badge_css}">June release</span>'
    out += f'<span style="font-size:13px;color:#666">{len(apr26_done_items)}/{apr26_total} done &middot; {days_to_deadline} day{"s" if days_to_deadline!=1 else ""} to deadline</span>'
    out += f'<span class="badge" style="{badge_css};margin-left:auto">{esc(sentiment)}</span>'
    out += f'<a href="{board_link}" style="font-size:11px;color:#378ADD;font-family:\'SF Mono\',monospace;text-decoration:none">board \u2197</a>'
    out += '</div>'
    out += f'<div style="background:#f5f4f0;border-radius:4px;height:5px;margin-bottom:12px;overflow:hidden">'
    out += f'<div style="background:{bar_color};width:{apr26_pct}%;height:100%;border-radius:4px"></div>'
    out += '</div>'
    if status_chips:
        out += f'<div style="margin-bottom:14px">{status_chips}</div>'

    out += '<div style="display:grid;grid-template-columns:1fr 1fr;gap:16px">'
    out += '<div>'
    out += '<p class="section-title" style="margin-top:0;color:#085041">\u2714 What\'s moving</p>'
    for item in moving[:5]:
        out += f'''<div class="event-row">
  <div class="event-dot" style="background:#1D9E75"></div>
  <div class="event-body">
    <div class="event-title">{esc(item.get("title",""))}</div>
    <div class="event-detail">{esc(item.get("detail",""))}</div>
  </div></div>'''
    if not moving:
        out += '<p style="font-size:12px;color:#888">No active progress detected.</p>'
    out += '</div>'

    out += '<div>'
    out += f'<p class="section-title" style="margin-top:0;color:{BORDER_COLOR.get(badge_color,"#D97706")}">\u26a0 What worries</p>'
    for item in risks[:6]:
        out += f'''<div class="event-row">
  <div class="event-dot" style="background:{BORDER_COLOR.get(badge_color,"#EF9F27")}"></div>
  <div class="event-body">
    <div class="event-title">{esc(item.get("title",""))}</div>
    <div class="event-detail">{esc(item.get("detail",""))}</div>
  </div></div>'''
    if not risks:
        out += '<p style="font-size:12px;color:#888">No significant risks detected.</p>'
    out += '</div>'
    out += '</div>'
    out += '</div>'
    return out

def render_member_cards():
    active, inactive = [], []
    for member in MEMBERS:
        d = member_data[member]
        if len(d['authored_merged']) + len(d['authored_open']) + len(d['involved']) > 0: active.append(member)
        else: inactive.append(member)
    out = '<div class="member-grid">'
    for member in active:
        d    = member_data[member]; name = MEMBER_NAMES.get(member, '')
        narr = member_narratives.get(member, {})
        detail = narr.get('detail', ''); tags = narr.get('tags', [])
        if not detail:
            n_m = len(d['authored_merged']); n_o = len(d['authored_open']); n_i = len(d['involved'])
            parts = []
            if n_m: parts.append(f'{n_m} PR{"s" if n_m!=1 else ""} merged')
            if n_o: parts.append(f'{n_o} open PR{"s" if n_o!=1 else ""}')
            if n_i: parts.append(f'involved in {n_i} item{"s" if n_i!=1 else ""}')
            detail = ', '.join(parts)
        if not tags:
            repos = set()
            for item in d['authored_merged'] + d['authored_open'] + d['involved']:
                r = item.get('repository_url','').split('/')[-1]
                if r: repos.add(r)
            tags = sorted(repos)[:4]
        tags_html = ''.join(f'<span class="tag">{esc(t)}</span>' for t in tags[:5])
        out += f'''<div class="member-card">
  <div class="mc-name">{esc(name) + " " if name else ""}<span class="mc-handle">@{esc(member)}</span></div>
  <div class="mc-detail">{esc(detail)}</div>
  <div style="margin-top:6px">{tags_html}</div>
</div>'''
    out += '</div>'
    if inactive:
        quiet = ', '.join(f'@{m}' for m in inactive)
        out += f'<div style="margin-top:12px;padding-top:10px;border-top:0.5px solid rgba(0,0,0,0.08)"><p style="font-size:11px;font-weight:500;color:#666;text-transform:uppercase;letter-spacing:.05em;margin-bottom:4px">No activity this window</p><p style="font-size:11.5px;color:#888;line-height:1.7">{esc(quiet)}</p></div>'
    out += '''<div class="method-note"><strong>Sweep method (permanent):</strong> Each report runs
<code>involves:USERNAME</code> for every team member in addition to org-level PR/issue sweeps.
Catches closes, reviews, comments, and assignments \u2014 not just authored items.</div>'''
    return out

def long_pr_rows(prs):
    if not prs:
        return '<tr><td colspan="3" style="padding:12px;font-size:13px;color:#888;text-align:center">No open PRs older than 7 days.</td></tr>'
    rows = ''
    for pr in prs[:25]:
        repo  = pr['repository_url'].split('/')[-1]
        days  = age_days(pr['created_at'])
        draft = '<span class="draft-tag">Draft</span>' if pr.get('draft') else ''
        rows += f'''<tr>
  <td><span class="age-pill {age_class(pr["created_at"])}">{days}d</span></td>
  <td><a href="{esc(pr["html_url"])}" class="pr-link">{esc(pr["title"])}</a>{draft}
    <div class="pr-repo">{esc(repo)} #{pr["number"]}</div></td>
  <td class="pr-author">@{esc(pr["user"]["login"])}</td></tr>'''
    return rows

# ── 11. Build HTML ────────────────────────────────────────────────────────────────────────────
n_astrid  = len(org_prs.get('unicity-aos', []))
n_sphere  = len(org_prs.get('unicity-sphere', []))
n_network = len(org_prs.get('unicitynetwork', []))
rel_str   = ' &middot; '.join(f'<span class="badge badge-release">{esc(r)}</span>' for r in releases)
boards_ok = any(board_counts.values())
needs_html    = render_needs_attention()
blocked_html  = render_blocked_items()
apr26_html    = render_apr26_card()
standup_html  = render_standup_card()

CSS = '''*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;color:#1a1a18;background:#f5f4f0;padding:1.5rem}
.card{background:#fff;border:0.5px solid rgba(0,0,0,0.12);border-radius:12px;padding:1rem 1.25rem;margin-bottom:12px}
.badge{display:inline-block;font-size:11px;font-weight:500;padding:2px 8px;border-radius:6px}
.badge-purple{background:#EEEDFE;color:#3C3489}.badge-teal{background:#E1F5EE;color:#085041}
.badge-blue{background:#E6F1FB;color:#0C447C}.badge-release{background:#FDF3C7;color:#92400E}
.metric-grid{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:10px;margin-bottom:16px}
.metric{background:#f5f4f0;border-radius:8px;padding:12px}
.metric-label{font-size:12px;color:#666;margin-bottom:4px}
.metric-val{font-size:22px;font-weight:500}
.metric-val.hi{color:#1D9E75}.metric-val.pu{color:#7F77DD}.metric-val.am{color:#D97706}.metric-val.re{color:#E24B4A}
.event-row{display:flex;gap:10px;align-items:flex-start;padding:9px 0;border-bottom:0.5px solid rgba(0,0,0,0.08)}
.event-row:last-child{border-bottom:none}
.event-dot{width:7px;height:7px;border-radius:50%;flex-shrink:0;margin-top:6px}
.event-body{flex:1;min-width:0}
.event-title{font-size:13px;font-weight:500;line-height:1.5;margin-bottom:3px}
.event-detail{font-size:12px;color:#666;line-height:1.6;margin-bottom:3px}
.event-meta{display:flex;flex-wrap:wrap;gap:5px;align-items:center;margin-top:4px}
code{font-family:'SF Mono',Monaco,monospace;font-size:11.5px;background:#f5f4f0;padding:1px 5px;border-radius:4px}
.header{margin-bottom:20px;padding-bottom:14px;border-bottom:0.5px solid rgba(0,0,0,0.1)}
.header h2{font-size:18px;font-weight:500}
.header p{font-size:13px;color:#666;margin-top:3px}
.header-meta{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-top:6px}
.window-badge{display:inline-block;font-size:11px;font-weight:500;padding:2px 8px;border-radius:6px;background:#E6F1FB;color:#0C447C}
.updated-badge{display:inline-block;font-size:11px;font-weight:500;padding:2px 8px;border-radius:6px;background:#F1EFE8;color:#444}
.org-header{display:flex;align-items:center;gap:8px;margin-bottom:12px;flex-wrap:wrap}
.section-title{font-size:11px;font-weight:500;color:#666;text-transform:uppercase;letter-spacing:.05em;margin:14px 0 6px}
.section-title:first-child{margin-top:0}
.timeline{position:relative;padding-left:14px}
.timeline::before{content:'';position:absolute;left:3px;top:6px;bottom:6px;width:1px;background:rgba(0,0,0,0.1)}
.tl-item{position:relative;padding:3px 0 4px 12px;font-size:12px;color:#444;line-height:1.55}
.tl-item::before{content:'';position:absolute;left:-3px;top:9px;width:7px;height:7px;border-radius:50%;background:#ccc}
.tl-done::before,.tl-feat::before{background:#1D9E75}
.tl-fix::before{background:#E24B4A}.tl-rel::before{background:#D97706}
.tl-chore::before{background:#888}.tl-refactor::before{background:#378ADD}
.tl-time{font-family:'SF Mono',Monaco,monospace;font-size:10.5px;color:#aaa;margin-right:8px;min-width:80px;display:inline-block}
.tl-label{color:#1a1a18}
.tl-link{color:#1a1a18;text-decoration:none;font-weight:500}
.tl-link:hover{text-decoration:underline}
.board-wrap{border:0.5px solid rgba(0,0,0,0.1);border-radius:8px;overflow:hidden;margin-bottom:8px}
.board-head{background:#f5f4f0;padding:8px 12px;border-bottom:0.5px solid rgba(0,0,0,0.08)}
.board-row{display:flex;gap:10px;align-items:flex-start;padding:8px 12px;border-bottom:0.5px solid rgba(0,0,0,0.06);font-size:12px}
.board-row:last-child{border-bottom:none}
.chip{display:inline-block;font-size:10px;font-weight:600;padding:2px 7px;border-radius:4px;flex-shrink:0;min-width:72px;text-align:center;margin-top:1px}
.chip-stale{background:#FAEEDA;color:#633806}.chip-nostatus{background:#EEEDFE;color:#3C3489}
.chip-miss{background:#FCEBEB;color:#791F1F}.chip-blocked{background:#FCEBEB;color:#791F1F}
.board-body{flex:1}
.board-title{font-size:12px;color:#1a1a18;line-height:1.4}
.board-detail{font-size:11.5px;color:#666;margin-top:2px}
.pr-table{width:100%;border-collapse:collapse;font-size:12px}
.pr-table th{font-size:10.5px;font-weight:600;color:#666;text-transform:uppercase;letter-spacing:.04em;padding:6px 10px;background:#f5f4f0;border-bottom:0.5px solid rgba(0,0,0,0.1);text-align:left}
.pr-table td{padding:8px 10px;border-bottom:0.5px solid rgba(0,0,0,0.06);vertical-align:top}
.pr-table tr:last-child td{border-bottom:none}
.age-pill{display:inline-block;font-size:10.5px;font-weight:600;padding:1px 7px;border-radius:10px;white-space:nowrap}
.age-critical{background:#FCEBEB;color:#791F1F}.age-high{background:#FAEEDA;color:#633806}
.age-medium{background:#FDF3C7;color:#92400E}.age-low{background:#F1EFE8;color:#444}
.pr-link{color:#1a1a18;font-weight:500;line-height:1.4;display:block;text-decoration:none}
.pr-link:hover{text-decoration:underline}
.pr-repo{font-size:11px;font-family:'SF Mono',Monaco,monospace;color:#888;margin-top:1px}
.pr-author{font-size:11px;font-family:'SF Mono',Monaco,monospace;color:#666}
.draft-tag{display:inline-block;font-size:10px;padding:1px 5px;border-radius:3px;background:#F1EFE8;color:#888;margin-left:4px;font-style:italic}
.member-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:10px}
.member-card{background:#f5f4f0;border-radius:8px;padding:10px 12px;border-left:3px solid #1D9E75}
.mc-name{font-size:13px;font-weight:500}
.mc-handle{font-family:'SF Mono',Monaco,monospace;font-size:11px;color:#888;margin-left:4px}
.mc-detail{font-size:12px;color:#666;margin-top:5px;line-height:1.5}
.tag{font-size:11px;color:#666;background:#fff;padding:1px 6px;border-radius:4px;display:inline-block;margin:2px 2px 0 0}
.method-note{font-size:11px;color:#666;background:#f5f4f0;border-radius:8px;padding:8px 12px;margin-top:12px;border-left:3px solid #7F77DD;line-height:1.5}
.footer-note{font-size:11px;color:#aaa;margin-top:16px;text-align:center;padding-bottom:8px}'''

HTML = f'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Unicity Briefing &mdash; {esc(report_date)}</title>
<style>{CSS}</style>
</head>
<body>
<div style="max-width:960px;margin:0 auto;padding:1.25rem 0">

<div class="header">
  <h2>Unicity project &mdash; daily brief</h2>
  <p>{esc(report_date)}</p>
  <div class="header-meta">
    <span class="window-badge">Coverage: {esc(window_label)} &middot; GitHub API (author + involves sweep)</span>
    <span class="updated-badge">Updated: {esc(generated_at)}</span>
    {rel_str}
  </div>
</div>

{standup_html}

<div class="metric-grid">
  <div class="metric"><div class="metric-label">PRs merged</div><div class="metric-val hi">{total_merged}</div></div>
  <div class="metric"><div class="metric-label">Releases</div><div class="metric-val am">{len(releases)}</div></div>
  <div class="metric"><div class="metric-label">Open PRs &gt;7 days</div><div class="metric-val re">{len(long_prs)}</div></div>
  <div class="metric"><div class="metric-label">Contributors</div><div class="metric-val pu">{len(contributors)}</div></div>
  <div class="metric"><div class="metric-label">Astrid / Sphere / Network</div><div class="metric-val hi" style="font-size:16px">{n_astrid} / {n_sphere} / {n_network}</div></div>
</div>

{org_card('unicity-aos','badge-purple','#7F77DD','#7F77DD','astrid', n_astrid)}
{org_card('unicity-sphere','badge-teal',  '#1D9E75','#1D9E75','sphere', n_sphere)}
{org_card('unicitynetwork','badge-blue',  '#378ADD','#378ADD','network',n_network)}

<div class="card" style="border-color:#E24B4A">
  <div class="org-header">
    <span class="badge" style="background:#FCEBEB;color:#791F1F">Project board comparison</span>
    <span style="font-size:12px;color:#666">Stale statuses &middot; No Status &middot; open PRs not tracked{"" if boards_ok else " &mdash; board fetch failed"}</span>
  </div>
  {render_board_section()}
</div>

{"<div class='card' style='border-color:#E24B4A'><div class='org-header'><span class='badge' style='background:#FCEBEB;color:#791F1F'>&#x26D4; Blocked items</span><span style='font-size:12px;color:#666'>All items in Blocked column across all project boards</span></div>" + blocked_html + "</div>" if blocked_html else ""}

{"<div class='card' style='border-color:#EF9F27'><div class='org-header'><span class='badge' style='background:#FAEEDA;color:#633806'>Needs attention</span></div>" + needs_html + "</div>" if needs_html else ""}

<div class="card" style="border-color:#1D9E75">
  <div class="org-header"><span class="badge badge-teal">Team activity</span><span style="font-size:12px;color:#666">All members &mdash; author + involves sweep</span></div>
  {render_member_cards()}
</div>

<div class="card" style="border-color:#E24B4A">
  <div class="org-header"><span class="badge" style="background:#FCEBEB;color:#791F1F">Long-standing open PRs</span><span style="font-size:12px;color:#666">All open PRs older than 7 days &mdash; sorted oldest first</span></div>
  <div style="overflow-x:auto"><table class="pr-table">
    <thead><tr><th>Age</th><th>PR</th><th>Author</th></tr></thead>
    <tbody>{long_pr_rows(long_prs)}</tbody>
  </table></div>
</div>

{apr26_html}

<p class="footer-note">ristik/ndsmt-experiments commits require manual check</p>
</div></body></html>'''

print(f'HTML built: {len(HTML)} chars')

# ── 12. Push index.html ─────────────────────────────────────────────────────────────────────────────
# Refuse to publish a report we cannot stand behind. A real zero-activity day still ships:
# the gate needs either outright auth failures, or a total blackout across BOTH the PR
# sweep and every board — which no genuine quiet weekend produces.
blackout = (total_merged == 0 and not long_prs and not any(board_counts.values())
            and not apr26_total and not sif_items and not concierge_items)
if fetch_failures['auth'] or blackout:
    reason = (f"{fetch_failures['auth']} authentication failure(s) — check the GH_PAT secret"
              if fetch_failures['auth'] else
              'every PR search and every project board came back empty')
    print(f'ABORT: not publishing — {reason}.')
    print('The previously published page is left in place. Fix the credential and re-run.')
    raise SystemExit(1)

# Everything above reads with GH_TOKEN — a human's PAT, because the sweep needs cross-org
# and private-project access that the workflow's own token cannot have. The write below is
# deliberately a DIFFERENT credential: GH_PUSH_TOKEN is the workflow's built-in GITHUB_TOKEN,
# which is scoped to this repo and belongs to no person, so publishing cannot break when
# someone leaves the org (it did, 2026-08-17 to 2026-08-24: PUT returned 404 for ten days).
# Falls back to GH_TOKEN so local runs still work.
PUSH_TOKEN = os.environ.get('GH_PUSH_TOKEN', '').strip() or GH_TOKEN

sha_url = 'https://api.github.com/repos/unicitynetwork/briefing/contents/index.html'
req = urllib.request.Request(sha_url, headers={'Authorization': f'token {PUSH_TOKEN}',
    'Accept': 'application/vnd.github.v3+json', 'User-Agent': 'unicity-briefing'})
try:
    with urllib.request.urlopen(req) as r:
        current_sha = json.loads(r.read())['sha']
    print(f'Current SHA: {current_sha}')
except: current_sha = None

push_body = {'message': f'briefing: auto-report {report_date} ({window_label})',
             'content': base64.b64encode(HTML.encode()).decode(), 'branch': 'main'}
if current_sha: push_body['sha'] = current_sha

req = urllib.request.Request(sha_url, data=json.dumps(push_body).encode(),
    headers={'Authorization': f'token {PUSH_TOKEN}', 'Accept': 'application/vnd.github.v3+json',
             'Content-Type': 'application/json', 'User-Agent': 'unicity-briefing'}, method='PUT')
with urllib.request.urlopen(req) as r:
    result = json.loads(r.read())
    print(f'Pushed: {result["commit"]["sha"]}')

# Pages here is a legacy (branch-source) build, and a commit pushed with GITHUB_TOKEN does not
# reliably trigger one — the commit would land while the live page stayed stale. Ask for the
# build explicitly; a duplicate request is harmless if the implicit build already fired.
req = urllib.request.Request('https://api.github.com/repos/unicitynetwork/briefing/pages/builds',
    data=b'', headers={'Authorization': f'token {PUSH_TOKEN}',
    'Accept': 'application/vnd.github.v3+json', 'User-Agent': 'unicity-briefing'}, method='POST')
try:
    with urllib.request.urlopen(req) as r:
        print(f'Pages build requested: {json.loads(r.read()).get("status")}')
except Exception as e:
    print(f'WARNING: Pages build request failed ({e}) — commit is pushed, page may lag.')

print('Done. https://unicitynetwork.github.io/briefing/')
