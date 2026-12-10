# game-companion

A page for a handheld's small second screen. It works out which game is being played and
puts that game's guide pages and achievement progress one tap apart.

A small Node service polls Steam and RetroAchievements for the current game, indexes guide
documents in an Outline wiki by the `Steam App ID` or `RA Game ID` row in each guide, and
serves a read-only JSON API together with a static front end. The front end is a thin
sidebar that shows Outline guide pages (framed, or in its own guide reader when that is turned
on) and an achievements panel.

From an achievement, **Find in guide** searches the game's guide pages and opens the page at
that line. **Ask how** sends `How do I get "<name>"? <description>` to Ask at the depth set
under ⋯ › Display › **Ask answers**, hint by default (hidden achievements: only once revealed). Achievements the guide marks as missable can be shown on
their own, and a notice appears when an achievement unlocks while the page is open. While a
RetroAchievements game is being played, a row under the title shows the status line the game
reports (its rich presence); a tap on it shows a long line in full. When that line names a place
or chapter that is also a heading in the guide, a button beside it opens the guide at that
section (with several matching sections it lists them); **Guide jump from status** under
⋯ › Display turns this off. The page can be added to the home screen and then opens full
screen; it keeps the screen on and hides Outline's own sidebar and top bar inside the guide frames. Both can be
switched off under ⋯ › Display. **Guide text size** there draws the framed guide pages at 90,
80 or 70 per cent, for a small screen; it enlarges the frame and scales it down, so the guide
lays out in a wider window as it would under browser zoom.

**Reader mode** (⋯ › Display, on by default) lets you read a framed guide page and tick its
checkboxes on a touch screen without the on-screen keyboard coming up: the framed page's
editable areas are marked so the browser shows no keyboard for them. Pages meant for typing
are exempt by title, set with `EDITABLE_PAGES`.

Besides the guide's pages, each game can have **links of your own**: other web pages (a
planner, a map, a wiki) added under ⋯ › Pages › Your links and pinned to the sidebar like a
guide page. They are stored in the browser on that device, per game, and the server never sees
them. A link must be an `https` address; it is shown in a sandboxed frame that cannot take
over the page, and a site that refuses to be framed can be opened in a new tab from the same
row. Add only sites you trust: a framed site draws its page under this page's address.

Each pinned page's sidebar button shows how many of its checkboxes are ticked (`done/total`,
or a percentage when that is longer than six characters); the count follows a tick made in the
guide page within a few seconds. RetroAchievements achievements on the story path carry a
**Story** chip and the one for beating the game an **Ending** chip, and a **Story** switch
narrows the list to them. The page refreshes at once when it is shown again or the network
returns.

**Achievement groups.** When the platform says which achievements came with a DLC, the panel
lists them in sections: **Base game** first, then one per DLC (tagged **DLC**), each with its
own unlocked/total. Sort, the filters and Unlocked: hidden work inside each section, and a
section with nothing left to show is hidden. Steam's groups come from
`IPlayerService/GetGameAchievements`, asked once a day per game (most Steam games define none,
and then the list looks as before); Xbox groups follow the product each achievement was released
with, named from the public Microsoft Store catalog (`displaycatalog.mp.microsoft.com`, no
sign-in, at most 4 lookups at once; names are kept 7 days, a failed lookup is retried after an
hour and leaves `Add-on 1`, `Add-on 2`…). The list waits at most a second for new names; a slower
lookup carries on and its names appear on the next refresh. A game
with only one group, and every RetroAchievements game, is shown ungrouped. A failed group
lookup never fails the list.

## Upstream

- **Repository**: none. This directory is the source.
- **Version**: v0.23.0

## Usage

```bash
docker run --rm -p 8080:8080 \
  -e STEAM_API_KEY=... -e STEAM_ID=... \
  -e RA_API_KEY=... -e RA_USERNAME=... \
  -e OUTLINE_BASE_URL=https://outline.example.com \
  -e OUTLINE_API_KEY=... \
  -e OUTLINE_COLLECTION_ID=... -e OUTLINE_GUIDES_PARENT_ID=... \
  ghcr.io/sharkusmanch/containers/game-companion:v0.23.0
```

The page is served at `/companion/` and must be reached on the **same hostname as Outline**
(route `/companion` on Outline's hostname to this container). Outline only allows itself to
be framed by its own origin, so the guide frames stay blank on any other hostname.

The container has no sign-in of its own: put it behind the sign-in proxy of the ingress in
front of it, which redirects the page to sign in and answers an expired API request with 401.
When an API request gets a 401, the page shows **Signed out — tap to sign in** across the top
and stops polling; a tap reloads the page, which goes through the sign-in again. Every endpoint
is read-only except `POST /companion/api/ask`, which runs a question on the agent (see **Ask
assistant**), `POST /companion/api/xbox/<action>`, which starts or ends the Xbox sign-in (see
**Xbox**), `PUT /companion/api/labels/<docId>`, which names a page's sidebar button (see **Rail
labels**), and `POST /companion/mcp`, which only the agent may reach. Put it only where
everyone who can reach it may see what is being played, achievement progress, checklist counts
and the text of the guide pages: the guide search returns headings and matching lines from
them, although Outline itself requires a sign-in. The page's Content-Security-Policy allows
frames from itself and from any `https` address, so that links added on a device can be shown;
nothing but an address typed on that device is ever framed.

## Environment Variables

| Variable                   | Required | Description                                                                                                                                                                                        |
| -------------------------- | -------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `STEAM_API_KEY`            | Yes      | Steam Web API key                                                                                                                                                                                  |
| `STEAM_ID`                 | Yes      | SteamID64 of the account to watch                                                                                                                                                                  |
| `RA_API_KEY`               | Yes      | RetroAchievements Web API key                                                                                                                                                                      |
| `RA_ADDITIONAL_GAME_IDS`   | No       | Comma-separated positive integer RA game IDs allowed without a guide or detector history; empty by default. For Red: `724,16084,11632`. Uses the general fetch budget.                             |
| `RA_USERNAME`              | Yes      | RetroAchievements user to watch                                                                                                                                                                    |
| `OUTLINE_BASE_URL`         | Yes      | Base URL of the Outline instance, without a trailing slash                                                                                                                                         |
| `OUTLINE_COLLECTION_ID`    | Yes      | ID of the Outline collection that holds the guides                                                                                                                                                 |
| `OUTLINE_GUIDES_PARENT_ID` | Yes      | ID of the document whose children are the guide hubs                                                                                                                                               |
| `OUTLINE_API_KEY`          | No       | Read-only Outline API key. Without it the guide index is disabled                                                                                                                                  |
| `OUTLINE_SCHEDULE_DOC_ID`  | No       | ID of a document whose `## Now Playing` section lists games to show first                                                                                                                          |
| `DEFAULT_PINNED_PAGES`     | No       | Comma-separated guide page titles to pin the first time a game is opened                                                                                                                           |
| `EDITABLE_PAGES`           | No       | Comma-separated guide page titles that stay typeable in reader mode (for example a notes page)                                                                                                     |
| `AGENT_URL`                | No       | Base URL of the Claude Code agent service (for example `http://companion-agent:8080`). Ask is on only when this and `AGENT_TOKEN` are set; otherwise `/api/now` reports `assistant: false`         |
| `AGENT_TOKEN`              | No       | Bearer token the agent service requires                                                                                                                                                            |
| `ASSISTANT_PER_MINUTE`     | No       | Questions admitted per rolling minute, all callers together (default `10`)                                                                                                                         |
| `ASSISTANT_PER_DAY`        | No       | Questions admitted per calendar day in `TZ` (default `150`)                                                                                                                                        |
| `COMPANION_MCP_TOKEN`      | No       | Bearer token for `POST /companion/mcp`, the guide, status and Xbox tools it serves. Without it that endpoint answers 404                                                                           |
| `XBOX_CLIENT_ID`           | No       | Application (client) ID of your own Microsoft Entra app for Xbox Live (see **Xbox**). Without it Xbox is off                                                                                       |
| `XBOX_STATE_DIR`           | No       | Writable directory for the Xbox sign-in, each guide's last platform, the last Steam and Xbox games, the rail label cache and the Map Genie state (default `/data`); keep it on a persistent volume |
| `MAPGENIE_EMAIL`           | No       | Email of the Map Genie account whose finds are read (see **Map Genie progress**). Map Genie is on only when this and `MAPGENIE_PASSWORD` are set                                                   |
| `MAPGENIE_PASSWORD`        | No       | Password of that account, used exactly as given                                                                                                                                                    |
| `MAPGENIE_POLL_MS`         | No       | Least time between two reads of one game while it is played (default `300000`; values under `120000` are raised to it)                                                                             |
| `MAPGENIE_FINAL_DELAY_MS`  | No       | How long after play stops the one last read is made (default `180000`)                                                                                                                             |
| `MAPGENIE_DAILY_BUDGET`    | No       | Requests to Map Genie allowed per UTC day (default `400`)                                                                                                                                          |
| `MAPGENIE_CANARY_MS`       | No       | Time between two anonymous checks of Map Genie's sign-in page (default `21600000`, 6 h; `0` turns them off; other values under `600000` are raised to it)                                          |
| `PORT`                     | No       | Listening port (default `8080`)                                                                                                                                                                    |
| `STATIC_DIR`               | No       | Directory of the built front end (default `/app/dist/web`)                                                                                                                                         |

The Outline key needs only these scopes:
`/api/documents.list /api/documents.info /api/collections.documents`.

## Endpoints

| Path                                            | Returns                                                                        |
| ----------------------------------------------- | ------------------------------------------------------------------------------ |
| `GET /companion/`                               | The page                                                                       |
| `GET /companion/healthz`                        | `{"ok":true}`                                                                  |
| `GET /companion/metrics`                        | Prometheus text: the Xbox sign-in gauges, then the Map Genie metrics           |
| `GET /companion/api/now`                        | The current game, its matching guide and its live status line                  |
| `GET /companion/api/guides`                     | Every guide hub with its platform (`?refresh=1` asks for a re-index)           |
| `GET /companion/api/guides/<hubId>`             | One hub's page tree                                                            |
| `GET /companion/api/guides/<hubId>/find?q=…`    | Lines in the hub's pages that contain the text (2–100 characters)              |
| `GET /companion/api/guides/<hubId>/marks`       | Names the hub's pages mark as missable                                         |
| `GET /companion/api/guides/<hubId>/where`       | Guide headings that match the status line of the game being played             |
| `GET /companion/api/guides/<hubId>/progress`    | Ticked and total checkboxes per page (`?refresh=1` re-reads the wiki)          |
| `GET /companion/api/guides/<hubId>/mapgenie`    | The guide's Map Genie counts as last read, and its needs; never asks Map Genie |
| `GET /companion/api/achievements/<source>/<id>` | Achievements for a game that has a guide or is being played                    |
| `GET /companion/api/xbox`                       | The Xbox sign-in: state, and the code, gamertag or expiry that goes with it    |
| `POST /companion/api/xbox/<action>`             | `connect`, `cancel` or `disconnect` the Xbox sign-in; answers the new state    |
| `PUT /companion/api/labels/<docId>`             | Names a guide page's sidebar button, or resets it; answers the stored name     |
| `POST /companion/api/ask`                       | Streams an answer to a question about a game (newline-delimited JSON)          |
| `POST /companion/mcp`                           | MCP tools: game status, the player's guides and Xbox data (bearer token)       |

## Xbox

Xbox Live is a second source after Steam: games started from the Xbox app on a PC or handheld
(Game Pass included) and everything on an Xbox console. When Steam reports no game, the game
Xbox reports gets the same guide pages, achievements panel, Missable, Find in guide and Ask as
a Steam game. The detection order is Steam (a game with an app ID), then Xbox, then a fresh
RetroAchievements game, then a Steam non-Steam shortcut, then the last game seen. The last game
seen is the newest of three: the last Steam game and the last Xbox game, each the later of the
one seen being played here and the one the platform itself last recorded (Steam's
`IPlayerService/GetOwnedGames`, read every 30 minutes, and the Xbox title history), and the
RetroAchievements game of the last presence; a time in the future counts as now. The Steam and
Xbox ones are kept in `XBOX_STATE_DIR/last-played.json`, so a restart does not hand "last
played" to an older RetroAchievements game. Only genuine Xbox Live games count: a program the
Xbox app happens to report (a Steam game, an emulator, a launcher) or an app (titles Xbox lists
as anything but a game) never hides a RetroAchievements game.

**Setting up.** Register an app in Microsoft Entra under your own account ("Personal Microsoft
accounts only", public client flows allowed, no secret, no redirect URI) and set its client ID
as `XBOX_CLIENT_ID`. Then open ⋯ › Display › Xbox and tap **Connect**: the row shows a code to
enter at `microsoft.com/link` (the link opens in a new tab; the code lasts 15 minutes and
**Cancel** drops it). The row reads "Xbox: connected as <gamertag>" once you have signed in, and
**Disconnect** deletes the stored sign-in (if the file cannot be deleted the row stays connected
and the page says "Couldn't disconnect"). "Xbox: connect again" means Microsoft no longer
accepts it (revoked, expired or refused); **Connect** signs in again. Steam and
RetroAchievements keep working throughout. Starting, cancelling or ending a sign-in takes the
Ask route's checks (`Content-Type: application/json`, `Origin` of `OUTLINE_BASE_URL`, a JSON
object body); without `XBOX_CLIENT_ID` those routes answer 404 and `GET /api/xbox` reports
`off`.

**What is read.** Read only, for the signed-in account: its presence (the game being played,
on which device, and the game's status line when it sets one) every 30 seconds while connected;
its title history, once a day per game, to tell an Xbox Live game from a plain PC program; and
the achievements of the game on screen. Nothing is ever written to Xbox Live. The sign-in is a
refresh token in `XBOX_STATE_DIR/xbox-token.json` (mode 0600, replaced atomically each time
Microsoft rotates it); no token or device code ever reaches the page, a log line or the
assistant. The page sees only the sign-in state, the code and link to enter it, its expiry and
the gamertag. If `XBOX_STATE_DIR` cannot be written, start-up logs it once as
`xbox state directory is not writable`.

**Guides.** One guide serves a game on both Steam and Xbox. A guide is linked to an Xbox game by
an `Xbox Title ID` row (first ID or a "plays as" ID), or else by its title matching the game's name (case, punctuation and ™ ®
© ignored); a guide with only an `RA Game ID` row never matches by name, nor does a guide already
tied to another Xbox title (by its row or an earlier detection), and two guides with the same
name link to neither. The guide remembers which platform its game was last detected on (in
`XBOX_STATE_DIR/platforms.json`). When the game is not being played, the achievements panel
shows, in order: this device's own Steam / Xbox choice, else the platform the guide's
`Tracked on` row names (skipped when the guide has no ID for it), else the platform the game
was last detected on, else the guide's own row. A game being played always wins. When a guide
knows both a Steam and an Xbox ID, a **Steam / Xbox** switch above its achievements picks the
other one; the choice is kept per device. The game list labels each guide "Steam", "Xbox" or
"Steam + Xbox", and the device ("Series X", "PC") shows beside the title while an Xbox game is
being played. Above the list, a search box narrows it by title and a dropdown by platform (Steam,
Xbox, each RetroAchievements console, Other; a "Steam + Xbox" guide counts for both). Now playing
always stays; the platform is remembered per device and the search clears each time the menu
opens.

**Xbox tools on the MCP endpoint.** Besides the guide tools, `POST /companion/mcp` has two
read-only tools that expose the signed-in account's Xbox data to Claude Code skills (no second
sign-in): `xbox_titles({query?})` lists the games in the title history, newest played first (at
most 50), as `<titleId> | <name> | <devices> | last played <ISO> | <current>/<total> G`, with
`query` keeping the titles whose name contains it (case, punctuation and ™ ® © ignored) and a
last line `(showing 50 of N; pass a query to narrow)` when more match. The history is reloaded
when it is over 15 minutes old for a call with no query, and once for a query that matches
nothing when it is over 5 minutes old, so a game played minutes ago is found.
`xbox_achievements({titleId})` returns the title's name and Gamerscore, then one line per
achievement with its id, name, unlock time (or `locked`), rarity, Gamerscore, secret flag,
progress, description and locked description; a `|` inside a name or description becomes `/`.
A title with Gamerscore but no list answers `Xbox has no achievement list for this title (it may
be an Xbox 360 game).` Both answer the tool error `Xbox is not connected.` unless the sign-in is
connected, and `Xbox is busy; try again in N s.` when Xbox Live rate-limits them; neither output
carries a token, device code, XUID or gamertag. The Ask agent is not given them.

**The panel.** Xbox achievements show their Gamerscore, their rarity, and progress counters
(`3/10`) where the game has them; the header adds Gamerscore earned out of the total. Secret
achievements stay hidden until tapped, like Steam's. A game with Gamerscore but no list from
Xbox Live (Xbox 360 back-compat titles) shows "No Xbox achievements list for this game yet."

**Limits.** One Xbox account. A game shows up about a minute after it starts. Xbox 360 back-compat
achievement lists, friends and Xbox Cloud Gaming are not covered. A rate-limited or failing
Xbox Live backs off (honouring `Retry-After`) and leaves Steam and RetroAchievements detection as
it was.

## Map Genie progress

With a [Map Genie](https://mapgenie.io) account configured, the service reads how many of each
map's locations the account has marked found, and publishes the counts as Prometheus metrics on
`GET /companion/metrics`. It only reads: nothing on the account is ever marked, unmarked or
changed. The page shows the counts of the open guide in the 🗺 panel.

**The 🗺 panel.** A guide linked to a Map Genie game gets a 🗺 button in the sidebar, after 💬. It
opens a panel that lists, for each of the guide's Map Genie games, the filters under their groups
with found / total and a bar, complete ones dimmed, and above them when the game was last read
("Not read yet" before the first read) and the finds of the session in progress. A notice says so
when sign-in failed, Map Genie asked for a challenge or the day's budget is used. The Preset /
Tracked / All switch picks the filters listed: those in the newest Mythic or Achievements preset,
those tracked, or all of them; the choice is kept per device, and a game with none in the chosen
set shows the next set and says which. The panel scrolls on its own and opens over the stage like
Ask: a page or 🏆 closes it. With two panes it opens beside the page on the left, and a page
tapped then opens on the left while the panel stays; 🏆, a second tap on 🗺 or a long press on a
page (which sends that page to the right pane) closes it.

The page asks `GET /companion/api/guides/<hub>/mapgenie` once when the guide changes, to decide
whether to show the button, and again every 60 seconds and on wake while the panel is open;
nothing is asked while it is closed. The one exception: a guide whose first request failed or was
refused is asked about again on the next wake or sign-in, until the server has answered once.
The route answers the last values the service read, from memory: it never triggers a request to
Map Genie, so the panel is only as fresh as the reads described below. Just after a start, until
the guides are first loaded, it answers 503 with `Retry-After: 5` rather than 404; the page keeps
what it shows and asks again.

**Turning it on.** Set `MAPGENIE_EMAIL` and `MAPGENIE_PASSWORD`. With either one missing nothing
is constructed, no request is made, the log says `mapgenie disabled (no credentials)` and the
metrics carry `game_companion_mapgenie_configured 0` alone.

| Variable                  | Default  | Meaning                                                                            |
| ------------------------- | -------- | ---------------------------------------------------------------------------------- |
| `MAPGENIE_EMAIL`          | none     | Account email; surrounding spaces are dropped                                      |
| `MAPGENIE_PASSWORD`       | none     | Account password, used exactly as given                                            |
| `MAPGENIE_POLL_MS`        | `300000` | Least time between two reads of one game. Values under `120000` are raised to it   |
| `MAPGENIE_FINAL_DELAY_MS` | `180000` | How long after play stops the one last read is made                                |
| `MAPGENIE_DAILY_BUDGET`   | `400`    | Requests allowed per UTC day; `game_companion_mapgenie_budget_exhausted` is 1 at 0 |
| `MAPGENIE_CANARY_MS`      | 6 h      | Time between two canary checks (below); `0` turns them off, else at least 10 min   |

A value that is not a positive integer (a whole number, for `MAPGENIE_CANARY_MS`) stops the
service at start.

**Which games.** A guide is linked to a Map Genie game by a `| Collectibles On | Map Genie … |`
table row in the guide hub whose cell links to `https://mapgenie.io/<game>`. Map Genie is read
only while a game with such a guide is being played, and once more `MAPGENIE_FINAL_DELAY_MS`
after play stops. With no map-linked game running, no request is made at all. The same guide
played on Steam and then on Xbox is one session.

**Which maps.** The maps of a game are the `https://mapgenie.io/<game>/maps/<map>` links on the
lines of the guide's pages that start `Map:` or `Maps:` (bold or not). Lines such as `DLC maps:`
are not read, so list a map on a `Map:` line to have it counted. A game with no such line falls
back to the maps Map Genie's `sitemap.xml` lists for it.

**What is asked for.** Requests go to `https://mapgenie.io` only, and only these; anything else
is refused before it is sent:

- `GET /sitemap.xml`
- `GET /<game>/maps/<map>`
- `GET /api/v1/maps/<id>/data`
- `GET /api/v1/user/map-data/<id>`
- `GET /login` and `POST /login`

Every request says what it is: `User-Agent: game-companion/<version> (self-hosted; reads its
owner's Map Genie progress)`. It does not pose as a browser. Map Genie's CDN (Fastly) answers a
browser's user agent on a connection that is not a browser's with its "Client Challenge" page,
and since 2026-12-08 it does so for every such request; an honest user agent is let through.

**Canary.** One minute after start and then every `MAPGENIE_CANARY_MS`, played or not, the
service asks for `GET /login` with no cookie and looks at the answer: the sign-in form is `ok`,
a bot-check page is `challenge`, anything else (another page, an error, no reply) is `error`.
It takes its turn with the other requests, keeps the 2 s spacing, spends from the daily budget
and waits out a backoff, but it is made during a challenge block, so it shows when a bot check
has gone. It signs nothing in, counts in no `requests_total`, and starts or lifts no block. A
check the budget or a backoff holds back is skipped and the last result stands. The log says
`mapgenie canary` with the result whenever it changes.

**Budgets.**

- At least 2 s pass between any two requests.
- A game is read no more often than `MAPGENIE_POLL_MS`, and no more often than once per minute
  for each of its maps (a game with eight maps is read every eight minutes at most).
- `MAPGENIE_DAILY_BUDGET` caps the requests of a UTC day; reads stop until the next day once it
  is used up.
- Map pages, map data and the sitemap are kept for 24 hours, a failed lookup included, so a
  steady read costs one account request per map.
- A `429` or `5xx` reply backs off for 1 minute, doubling up to 30 minutes.
- A request times out after 25 s.

**Blocks.** Two conditions stop requests for 24 hours, and both survive a restart:

- _Sign-in block._ A sign-in that gets any reply other than success (a wrong password, a
  throttle, a server error) is not tried again for 24 hours, or until the credentials change. A
  sign-in that got no reply at all (a network failure or timeout) does not block.
  `game_companion_mapgenie_signin_blocked` is 1 meanwhile.
- _Challenge block._ A bot check in a reply stops every read for 24 hours.
  `game_companion_mapgenie_challenge_blocked` is 1 meanwhile.

**Achievement needs.** A map-tracked guide's Collectibles page (the child page with a
`## Filters for Achievements` heading) has a table `| Achievement | Needs | Map Genie filter |
On the map |`; its columns are found by name. The service reads it whenever the page cache loads
the guide's pages, for whatever asked for them (only a load of every page counts). It adds no
page load and asks nothing of Map Genie. A game whose session starts later takes the guide's last
loaded table. The rows are kept with the counts in the state file. Per row:

- A row whose `On the map` cell (or `Verdict`, when the table has one) starts `n/a` is skipped:
  the map can't count it.
- An Achievement cell starting `100%:` is scope `100%` (the prefix is dropped); any other is
  scope `achievement`.
- _Plain count._ Needs is a number only when the cell starts with a whole number (commas
  allowed), neither cell has `set`, `sets`, `different`, `each`, `every`, `one of`, `kind(s)` or
  `type(s)`, and the part before any `(`, `;` or `:` has no other number except after `of`.
  So `40 of the 50 chests` is one, and these are not: `2 complete card sets`,
  `12 different race wins`, `8 of the 10 sets`, `150 coins, 90 gems`. The number is also
  dropped when the row names no filter, or its filters' markers over the maps read are fewer
  than it (a count of things the map doesn't hold). When in doubt there is no number: the
  dashboard shows the row by its Needs text instead.
- _Sets._ A row that isn't a plain count, where Needs has `set` or `sets` (or the Achievement
  cell has `sets`) and Needs starts with a whole number of at least 2 (`15 of the 18 sets`,
  `3 complete card sets`), asks for that many sets, one filter per set. When the game has a chosen preset (any filter in it), the row keeps only its
  filters in the preset, so a preset that leaves out the sets to skip decides which sets count;
  without a preset it keeps every filter it names. When the kept filters number exactly the sets
  asked for, the row's number is all their markers and its filters are only those; otherwise it
  keeps every filter it names and has no number. A guide whose `15 of the 18 sets` row names all
  18 card filters, with a preset holding the 15 kept sets, needs every card of those 15.
- _Filters._ The `Map Genie filter` cell is prose. A group named with the word `filters` ("the
  nine Crew filters", "the card filters under Trading Cards") stands for every filter of the
  group; then the game's filter names are matched as exact whole phrases, longest first, each
  match masked so `Chest` is not found again inside `Big Chest`. Anything else in the cell is
  ignored; `None` names nothing. Names come from the game's last read, so before the first read
  no row has filters.
- A row counts each filter on every map read for the game: limiting a row to the map its count
  names is not done yet. In a guide that links several Map Genie games, a row belongs to the
  games whose filters it names.

A guide without the page or the table, or with a table that can't be read (no separator row, a
column missing), gives its games no rows, and the log says `mapgenie needs unavailable` once per
change. `GET /companion/api/guides/<hub>/mapgenie` lists the rows of each game as `needs`:
`{achievement, scope, needs, need, filters: [{map, group, filter}]}`, `need` null without a
plain count or a counted sets row.

**State.** The session, the blocks, the request count, the page cache and the last counts live
in `<XBOX_STATE_DIR>/mapgenie/` (directory mode `0700`, files `0600`); keep it on the persistent
volume. The email, the password and the session cookies are never written to the log or the
metrics.

**Metrics.** All are prefixed `game_companion_mapgenie_`. `game` and `map` are Map Genie slugs;
`group` and `filter` are the map's own titles; `achievement`, `scope` and `needs` are the guide's
table (`needs` cut to 120 characters). No label names the account.

| Metric                                | Labels                                                   | Meaning                                                          |
| ------------------------------------- | -------------------------------------------------------- | ---------------------------------------------------------------- |
| `configured`                          |                                                          | 1 when Map Genie progress is enabled                             |
| `game_info`                           | `game`, `title`, `guide`                                 | Always 1; names a game and the guide it belongs to               |
| `found`                               | `game`, `map`, `group`, `filter`                         | Locations marked found in a filter                               |
| `total`                               | `game`, `map`, `group`, `filter`                         | Locations in a filter                                            |
| `tracked`                             | `game`, `map`, `group`, `filter`                         | 1 when the filter is a tracked category                          |
| `in_preset`                           | `game`, `map`, `group`, `filter`                         | 1 when the filter is in the chosen preset                        |
| `withheld`                            | `game`, `map`, `group`, `filter`                         | Locations in a filter that the map does not publish              |
| `need`                                | `game`, `guide`, `achievement`, `scope`                  | The count a row needs: a plain count, or a sets row's markers    |
| `need_filter`                         | `game`, `achievement`, `scope`, `map`, `group`, `filter` | Always 1; a filter whose finds count toward a row                |
| `need_info`                           | `game`, `achievement`, `scope`, `needs`                  | Always 1 per row, with its Needs text                            |
| `last_read_timestamp_seconds`         | `game`                                                   | Unix time of the last successful read of a game                  |
| `session_active`                      | `game`                                                   | 1 while the game is being played                                 |
| `session_found`                       | `game`                                                   | Locations found since the current or latest session began        |
| `requests_total`                      | `kind`, `result`                                         | Requests made to Map Genie (`page`, `map_data`, `user`, `login`) |
| `signin_blocked`                      |                                                          | 1 while sign-in is blocked                                       |
| `challenge_blocked`                   |                                                          | 1 while reads are stopped after a bot check                      |
| `budget_exhausted`                    |                                                          | 1 when the daily request budget is used up                       |
| `canary_ok`                           |                                                          | 1 when the last canary check got the sign-in form                |
| `canary_challenged`                   |                                                          | 1 when the last canary check got a bot-check page                |
| `canary_last_check_timestamp_seconds` |                                                          | Unix time of the last canary check                               |

The three `canary_*` gauges have no sample until the first check is made.

The chosen preset for `in_preset` is the account's preset titled `Mythic` or `Achievements`,
optionally followed by ` (v<version>)`; the highest version wins and a tie goes to `Mythic`.
With no such preset `in_preset` is 0 everywhere.

Progress toward a row is its filters' finds summed, joined on `need_filter`:

```promql
sum by (game, achievement, scope) (
  game_companion_mapgenie_found
  * on (game, map, group, filter) group_right
  game_companion_mapgenie_need_filter
)
```

and divided by `game_companion_mapgenie_need` where the row has one.

## Ask assistant

`POST /companion/api/ask` takes `{hubId, game, history, question, depth}` (a JSON body of at
most 32 KiB; `hubId` or `game` may be `null`, not both; the question is 1-1,000 characters, up to
10 earlier turns) and streams one JSON event per line (`search`, `lookup`, `text`, `done`,
`error`, and `ping` to keep a quiet answer open) as `application/x-ndjson`.

The question is answered by a separate Claude Code agent service at `AGENT_URL`. The companion
posts it to `<AGENT_URL>/ask` with `authorization: Bearer <AGENT_TOKEN>` and the JSON body
`{instructions, statusBlock, history, question, depth, hub}`: the answering rules, a status
block (the game, the play state, the status line, achievement progress with the missables
still open and the next story achievements, and the guide section matching the status line),
the earlier turns, the question, the depth (`hint`, `researched` or `full`) and the id of the game's guide
(`null` for a game with no guide). No guide text is sent: the agent reads the guide through the
companion's MCP endpoint (`companion_status`, `list_guides`, `guide_outline`, `search_guide`,
`read_guide_page`), and also has read-only RetroAchievements, RomM, Syncthing and Outline
tools, web search and fetch, and a shell for its skills.

**Answer depth.** Typed questions, the starter questions and **Ask how** go at the depth chosen
under ⋯ › Display › **Ask answers**, saved per device with the other display settings. **Hints** (the
default, `hint`) gives the smallest useful nudge and keeps to the player's progress.
**Researched** (`researched`) gives a complete answer, still without spoilers past the player's
progress, and for questions about the game always checks the web (and Reddit when players'
experience matters) to confirm or fill in what the guide says, even when the guide covers it; it
is slower. After any answer
except the full answer itself, **Full answer** asks again at `full`: direct and complete,
spoilers allowed.

The agent's answer streams through as it comes. Only well-formed events of the known types
pass; anything else, and the agent's own pings, is dropped. A busy agent (its 429) gets the
browser a 429 with `limit: "minute"` and `Retry-After: 30`. An agent that cannot be reached,
answers any other error, sends no response headers within 20 seconds, or ends without `done`
or `error` gets one error event: "The assistant is unavailable right now. Try again in a
minute." When the browser goes away, the request to the agent is aborted.

Each lookup shows above the answer as one line, as the agent labels it (for example
`Searched your guide: <query>`, `Read guide: <page>`, `Searched the web: <query>` or
`Opened: <host>`). Lookup lines are not kept in the saved conversation.

Requests are checked in this order, each failing before any later work: `Content-Type` must be
`application/json` (415); `Origin` must be the origin of `OUTLINE_BASE_URL` (403); the body must
fit (413); the assistant must be configured (503); the body must validate and name a known
hub and a game that may be looked up (400); the rate limit must admit it (429, with
`Retry-After`). A question refused by any of these checks is not counted, but one the limit
admits is counted even if the agent then turns it away as busy (its 429): that refusal still
counts toward the per-minute and per-day limits. When a hub has a game of its own, a `game`
sent with it is ignored. This route reads only those three request headers.

Limits: `ASSISTANT_PER_MINUTE` and `ASSISTANT_PER_DAY` are counted in memory for the whole
service, not per caller, so a restart resets them; the agent also takes only a few questions
at once. Question and answer text is never logged: the one log line per question carries the
outcome (`done`, `error`, `busy`, `unavailable` or `aborted`), the agent's HTTP status or the
failure kind when there is one, and the duration.

RA responses include the configured `accountIdentity` and the last successful upstream
`fetchedAt` timestamp. Stale cache reads and failed retries preserve that timestamp;
`stale` describes the individual game feed. Each Red set is fetched and cached separately.
Malformed or impossible hardcore earned dates remain locked with no unlock timestamp.
These fields are additive; Steam responses keep their existing shape.

Achievement requests are limited to games the service knows about or explicitly allowlisted
RA IDs, and the number of
upstream fetches per minute is capped, because the API keys are usually shared with other
tools. Guide page text is read from Outline at most a few times a minute and kept in memory. Search
and missable marks use a copy up to ten minutes old; while a page is open, the guide being
shown is read again about once a minute, and a few seconds after a tap inside a guide page, so
the checkbox counts stay current.

## Layout

The page arranges itself for the window (⋯ › Display › **Layout**, per device): one page at a
time, a bottom tab bar on a tall narrow phone, or **two panes** on a wide screen, with a guide
page on the left and the achievements (or Ask) on the right. Drag the bar between the panes to
resize them; a double tap on it resets the split.

Since v0.20.0 the right pane can show a guide page too: **press and hold** a page's sidebar
button (half a second) to show it on the right, beside the page on the left. Its button gets an
accent on its right edge. 🏆 brings the achievements back, a tap on the page on the right moves
it to the left, and 💬 opens Ask over it. With two panes 💬 opens and closes Ask: a second tap
gives the right pane back to what it showed before (the page or the achievements). Holding the
page that is already on the left moves it right, and the left shows the page shown before it;
with no other page pinned, the page on the right fills the screen until 🏆 is tapped. Find in
guide and the guide jump look in whichever pane already shows the page, otherwise they open it
on the left, as does a link followed in either page. The choice is kept per guide on the device;
in the other layouts a long press is an ordinary tap and the choice waits for two panes again.

### Rail labels

Each pinned page's sidebar button shows a short name. The guides' standard pages have fixed
ones (Achievement Checklist → Checklist, Blind Playthrough Essentials → Blind, Notes → Notes,
Collectibles → Collect). Since v0.21.0 any other title gets a label written once by Claude
Haiku through the agent's `POST <AGENT_URL>/label` (a single readable word or common
abbreviation, at most 8 characters, never one of the fixed names) and cached by exact title in
`XBOX_STATE_DIR/labels.json`.

- **Your own names.** Since v0.22.0 ⋯ › Pages has a **Rename** button on each guide page: type
  a name (1–12 characters, any printable text with at least one visible character, emoji
  included) and **Save**, or **Reset** to go back to the automatic label; Escape or **Cancel**
  closes the editor, and saving the automatic label unchanged stores nothing. The rail shows the name at
  once and every device gets it with the guide's tree. It is kept by the page's document id
  (the part of its address that stays when the page is retitled), always wins, and is kept
  whether or not an agent is configured. `PUT /companion/api/labels/<docId>` with
  `{"label": "…"}` (or `null`, or a blank name, to reset) answers `{"label": <stored or null>}`;
  it takes the Ask route's checks (JSON, the wiki's own origin, a 1 KiB body), answers 400 for a
  name it cannot take, 404 for a page in no guide, 429 past 30 renames a minute, and 500 when the
  file cannot be written.
- **Tree.** The hub tree (`GET /companion/api/guides/<hubId>`) carries each page's `label`:
  its own name (marked `ownLabel: true`), else the mapping's, else the cached one. Within one
  guide a generated label is shown once: a later page with the same one falls back. A generated
  or mapping label equal to a name given to a page of the same guide is left off too, as is a
  second page with the same mapping name. Custom names and mapping names are set aside for the
  whole guide first, then generated labels and plain fallbacks in reading order; a page whose
  fallback would repeat one gets it cut to 6 characters with a number instead ("Boss 2",
  "Notes 2"). Names given by hand are shown as they are, even twice. While any of its titles is queued or being asked about, the tree also carries
  `labelsPending: true`, and the page fetches that tree once more 15 s later to pick the labels
  up (once only; otherwise labels show the next time the guide loads).
- **Asking.** Titles with no label are sent in the background, never holding up the tree:
  debounced 2 s, at most 40 per request, one request at a time; a busy agent is waited out per
  its `Retry-After`.
- **Generate once.** An answer without a usable label for a title (too long, a clash, junk)
  counts a try, kept in the file; a title gets a second try an hour later (or after a restart)
  and is never sent again after two. A failed request (unreachable, 5xx, 404, timeout) only
  waits an hour, in memory, and does not count.
- **File.** `{"labels": {title: label}, "unlabelled": {title: tries}, "custom": {docId: name}}`
  (`custom` only while a page has a name; a flat `{title: label}` from v0.21.0 development
  builds is read too), replaced atomically; stale `labels.json.*.tmp` files are removed at
  start. A missing or unparsable file starts empty; a file that exists but cannot be read is
  left alone and nothing is saved (a rename then answers 500). Shutdown waits up to 3 s for
  label work under way.
- **Fallback.** Until a label is known, after two tries, and whenever no agent is configured
  (`AGENT_URL` and `AGENT_TOKEN`; without them only the fixed names and your own are used, and
  the cached generated labels are kept in the file but not shown), the button shows the title's first word (after a colon subtitle and without a
  leading article), cut to 8 characters. Links keep that rule.

## Guide reader

The reader is on by default since v0.17.1 (it was opt-in in v0.17.0): turn **Guide reader**
off under ⋯ › Display, per device (it is saved with the other display settings). Off, guide
pages are framed in Outline as before; switching it either way changes the pages already open
at once. A device that saved its display settings under v0.17.0 keeps the value it saved.

With it on, guide pages open in the companion's own reader rather than in a framed Outline
editor. The browser reads the page from Outline directly (same origin, with your Outline
sign-in) and draws it itself: headings, lists, tables (a wide one scrolls sideways), notices,
code and links. A link to another page of the same guide opens it in the companion, at the
heading the link names (`#h-…`); a link to a heading on the same page scrolls there. Each page
keeps its reading position for the session, Find in guide and the guide jump highlight the line
in the reader, and **Guide text size** sets the reader's font size instead of scaling it.

A checkbox ticks with one tap on the box (a 44 px target down the item's left edge; the rest of
the row is not a toggle, so scrolling past links does not tick anything). The box shows the new
state dimmed until Outline has saved it and a fresh read of the page confirms it; the sidebar
count follows at once. The tick is written by the browser as the signed-in Outline user, so it
appears in the page's history under your name; there is no server-side writer key. Signed out
of Outline, the page stays readable and a **Sign in** link is shown instead of saving. If the
page changed elsewhere since it was shown, the tap is saved against the fresh page when the
only change was other boxes being ticked or unticked; any other edit (text, headings, items
added, moved or removed) refreshes the page and the tap has to be made again.

Since v0.19.1 a tick that does not save (refused, signed out, failed or changed elsewhere) also
says so in a note at the bottom of the reader for 5 seconds (tap to dismiss), since the status
line at the top of the page has usually scrolled away. Coming back to the app after a minute or
more in the background reads the open pages again and redraws any that changed, at the same
place; a page with a tap still saving is left alone. If iOS dropped Outline's CSRF cookie while
the app was suspended, the reader asks Outline for a new one before saving instead of asking you
to sign in.

A tick is saved as a small patch to the page's Markdown, and only when that item's line (with
its neighbours in the same block) occurs exactly once. Where it does not, about 0.4% of the
checklist items in the guides today (identical lines repeated in one list), the reader says
**Tick it in Outline** and changes nothing.

**Show in Outline**, at the top of the reader, frames that page in Outline itself for the rest
of the session, for anything the reader cannot show or to edit the page. Choosing the page again
from ⋯ › Pages brings the reader back. Pages meant for typing in (`EDITABLE_PAGES`, such as
Notes) always stay framed in Outline, with Reader mode as before, and so do your own links.

## Guide format

The service finds a game's guide by reading the guide documents themselves. It expects:

- The guides to be the direct children of one parent document (`OUTLINE_GUIDES_PARENT_ID`),
  each with its own sub-pages.
- A table row in each guide naming the game: `| Steam App ID | 1234 |` or
  `| RA Game ID | 5678 |` (the label may be bold; the number may be a link to the store or
  RetroAchievements page). A guide with neither row can still be opened by hand. A guide may
  also carry `| Xbox Title ID | 1234567890 |` to link it to the Xbox game explicitly (see
  **Xbox**), and `| Tracked on | Xbox |` (or `Steam`; the label and value may be bold) to say which
  platform's achievements the guide follows. Without the row the panel falls back to the platform
  last detected, then the guide's own row; a guide with only an `RA Game ID` row ignores it.
  Some Xbox games play under one title ID and keep their achievements under another (the
  KOTOR ports, for one). Write the achievements ID first and each other title as
  `plays as <id>`: `| Xbox Title ID | 92932164 (plays as 1112934452) |`. The first number is the
  guide's Xbox Title ID (achievements, status, remembered platform); each `plays as` number
  (any case, several allowed) is a play ID, so the guide is found, and counts as being played,
  when the game plays under it. Other numbers in the cell (a link, a year, a version) are not IDs.
  A cell with one ID works as before.
- Checkbox lines (`- [ ]` / `- [x]`) are what the sidebar counts. Headings are what the status
  line is matched against, so sections named for places or chapters work best.
- Optionally, a `⚠` on a checklist line (`- [ ] **Name** ⚠ …`) to mark that achievement as
  missable. RetroAchievements' own missable flag is used as well.
- Optionally, a title ending in `(<console> — RetroAchievements)`, which becomes the
  platform label shown next to the guide.
- Optionally, in the schedule document, a `## Now Playing` section whose bold titles are
  listed first in the game picker.

## Development

```bash
npm ci
npm test          # vitest
npm run typecheck && npm run lint && npm run format:check
npm run build     # compiles to dist/ and copies the static front end
```

`.ci-test` runs the same checks in CI before the image is built. Bump
`GAME_COMPANION_VERSION` in the `Dockerfile` for every change that should ship.

## Modifications from Upstream

- None. Original code.
