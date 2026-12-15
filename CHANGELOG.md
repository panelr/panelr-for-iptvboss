# Changelog

## 1.4.7

### Fixed
- **A space before or after a login no longer stops a customer from watching.** Phone keyboards often
  add a space after the username, and the app then says it cannot load channels. The middleware now
  trims spaces from the username and password at sign-in, in lists and in channel and movie links.
- **A server address typed with a trailing slash now works.** Some apps (APTV) then ask for
  `//player_api.php`, which IPTV Boss does not know. The middleware now merges the doubled slash.

### Added
- **Pacing, so one account can never jam IPTV Boss.** A home media server importing the whole library
  could fire hundreds of requests at once and slow the server for everyone. Nobody is refused: extra
  requests wait their turn.
  - Whole channel, movie and series lists: each account gets 6 at once, then one a second
    (`MW_LIST_PACE_SECONDS`).
  - Movie and show details: each account asks one at a time, and no more than 4 run at once across the
    server (`MW_DETAIL_AT_ONCE`).
  - Media-server importers (Emby, Jellyfin, Plex tools and similar) share one slow lane for lists and
    details, one request every 5 seconds (`MW_IMPORTER_PACE_SECONDS`). Player apps never enter it.

## 1.4.6

### Fixed
- **A customer who bought during an IPTV Boss server sync could not watch until the sync ended.** While IPTV
  Boss runs its own built-in server sync (after every desktop close and on its schedule, 20 to 30 minutes each) it
  queues a new user instead of making it. The middleware now notices a queued user as the panel
  creates it and lets that login play at once through an existing user on the same layout, with the
  customer's own login shown everywhere and the customer's own category picks applied. As soon as
  IPTV Boss has made the user, the middleware steps aside. Panelr hands out the login at checkout
  from the release that includes this change.
- **Players could not load anything while a sync jammed IPTV Boss's database.** During some syncs
  IPTV Boss is not busy but slow: every answer takes 30 seconds or fails, for minutes at a time.
  The middleware only stepped in when IPTV Boss said it was busy. It now also steps in when IPTV Boss
  is slow: a player that has opened a list, logged in or started a channel before gets that last good
  answer after 6 seconds, and IPTV Boss's own answer, when it comes, is kept for next time. Anything
  never answered before still waits as before.
- **The last good answers were lost on every restart.** They are now also kept on disk (in
  `last-good/` inside the data folder), so a restart or an update starts with them.

## 1.4.5

### Fixed
- **Players waited up to 40 seconds for their channel list right after every sync.** When a sync
  finishes, IPTV Boss stops answering for half a minute or more while it reloads its guide data, and
  the middleware held each player's request until it answered again. The middleware now keeps the
  last good answer to every channel, movie and series list (and their categories) and hands it
  straight back while IPTV Boss is busy, so lists open at once. A list it has never seen still waits
  as before. Memory for these answers is set with `MW_LAST_GOOD_MB` (default `128`, `0` turns it off).

## 1.4.4

Works with IPTV Boss 3.12.21 (stable) and 3.12.22 (beta) alike. **Install it before moving IPTV Boss
to 3.12.22**, so it has seen your current ids first.

### Fixed
- **IPTV Boss 3.12.22 gives movies and series new numbers, so players would lose favorites and
  watch history.** 3.12.22 replaces every id over 2,147,483,647 with a new, small number and asks
  customers to refresh their playlists. The middleware now remembers every oversized id it passes on,
  with the movie, series or channel it belongs to; when IPTV Boss renumbers, it matches the new
  number back to that item and keeps sending players the id they already have. Ids players send back
  are the old ones, which 3.12.22 still accepts. Nothing changes for customers, and nobody has to
  refresh a playlist. New items keep IPTV Boss's own number.
- **Category picks would stop working on items added under 3.12.22.** IPTV Boss used to end every
  id in its layout number, and the middleware read the layout from it. 3.12.22 gives new items
  plain numbers, so a customer's layout is now taken from their whole list (or from the layout the
  panel names), never from a single id.

## 1.4.3

Includes the 1.4.2 fix below.

### Changed
- **Categories IPTV Boss no longer has are removed after a day.** `MW_CATEGORY_GRACE_DAYS` now
  defaults to `1` (it was `0`, which kept every category forever). Set it to `0` to keep the old
  behaviour.

### Fixed
- **Movies and series vanished from TiviMate and IPTVEditor for a layout numbered 0.** IPTV Boss
  ids are item × 10000 + layout, and once a layout 0 catalog passed about 214,000 items its ids went
  over 2,147,483,647; apps then dropped the whole movie or series list. Oversized ids were already
  compacted for layouts 1–9; layout 0 now gets its own compacted form (item × 1000 + 107), which can
  never be mistaken for a real id or a layout 1–9 one, and is turned back into the real id whenever
  an app sends it.
- **Category picks went empty when IPTV Boss renumbered or removed categories.** The middleware kept
  every category it had ever seen, so pickers showed dead categories next to the live ones and a
  customer's picks could point only at categories that no longer exist, leaving them nothing.
  Categories missing from IPTV Boss for a day (`MW_CATEGORY_GRACE_DAYS`, now 1 by default) are
  removed; picks that match no current category show everything; picks sent for categories that are
  gone are dropped, and if none are left the customer gets every category. New categories still
  show for everyone (`MW_NEW_CATEGORIES=show`).
- **A layout numbered 0 never claimed its categories**, so ones whose ids it shares with another layout
  were missing from its picker. Layout 0 is now treated as a real layout everywhere.

## 1.4.2 (not released on its own; included in 1.4.3)

### Fixed
- **A new guide could take up to half an hour to reach apps after a sync.** Right after a sync
  IPTV Boss refuses requests for a minute or so while it installs the new revision, so the
  refresh asked for by `POST /middleware/v1/guides/refresh` was turned away and the new guide only
  arrived with the next background check that an app request set off. The refresh now keeps
  asking every 30 seconds (for up to 10 minutes) until IPTV Boss hands over the new guide.

## 1.4.1

### Fixed
- **Apps showed old or no listings for a channel while the full guide was fine.**
  IPTV Boss answers per-channel guide requests (`get_short_epg`, `get_simple_data_table`)
  from a separate programmes database that it only rebuilds while **Universal EPG** output
  is switched on. With Universal EPG off, those answers froze at the last rebuild and ran
  out within days on every channel. Apps that download the whole guide were unaffected.

  The middleware now answers these requests from the current guide, which it already keeps
  split per channel. The format matches IPTV Boss exactly: UTC times, base64 title and
  description, 4 listings by default, and `now_playing` in the table. Listings are as current
  as the guide, sports event channels included, and customers' picks still apply.

  Once the guide is loaded it is the only source: a channel the guide doesn't carry, or
  with nothing current, gets an empty listing, exactly as an app reading the whole guide
  shows it. IPTV Boss's own (frozen) answer is only used in the first moments after a start,
  before the guide has loaded. App requests never wait for a guide download. Every listing
  carries `epg_id` `"0"`, so a panel can tell these answers from IPTV Boss's.
- **Layout 0 ignored customers' category picks for the guide and for starting channels.**
  IPTV Boss numbers layouts from 0, but ids on layout 0 (ending in `0000`) were read as
  "no layout". Channel and category lists were already filtered correctly, but a customer
  with picks on layout 0 downloaded the whole guide, and a channel outside their picks still
  started if their player asked for it. Layout 0 is now handled like every other layout.
  Customers without picks are unaffected.

### Added
- **`POST /middleware/v1/guides/refresh`** (panel key required): load the new guides now.
  Call it when a sync finishes so listings switch to the new guide immediately; the
  background check (`MW_EPG_RECHECK_SECONDS`) is the fallback.

### Improved
- **Lighter guide checks.** The middleware fingerprints the compressed guide as it arrives
  and only unpacks and re-splits it when it has changed, so an unchanged guide (even a large
  one) costs almost nothing to check.

### New settings
| Setting | Default | Purpose |
|---|---|---|
| `MW_EPG_FROM_GUIDE` | `true` | Answer per-channel guide requests from the current guide. `false` leaves them to IPTV Boss. |
| `MW_EPG_RECHECK_SECONDS` | `300` | How often the guide behind those answers is checked for a newer one (in the background). |

## 1.3.0

- **Fix: every desktop close cut customers off for about 80 seconds.** IPTV Boss refuses every
  request with 503 while it installs a revision, which happens each time the desktop app closes
  (and on a restore). Players showed an error or failed to start a channel. A player's request now
  waits for IPTV Boss instead, for up to `MW_BUSY_WAIT_SECONDS` (default 100), and only then is
  the refusal passed on. Stream starts do not even wait: the redirect IPTV Boss last gave for that
  channel or movie is remembered (`MW_REDIRECT_CACHE` entries, default 20000) and served at once,
  so a channel opens during the install exactly as it did before. A panel's own API calls
  (`/api/v1/...`) never wait; a panel already retries those.

## 1.2.0

- **Fix: a customer created between syncs could not watch.** IPTV Boss writes each customer a
  playlist file during a sync and answers `get.php` with 403 until that file exists, so anyone
  added by API in between was refused, often for hours. The channels themselves are in IPTV Boss's
  database the moment the customer is created, so when IPTV Boss refuses the playlist is built
  from `get_live_categories` and `get_live_streams` and served straight away, in the same
  m3u_plus layout IPTV Boss writes, in IPTV Boss's channel order, with the customer's picks
  applied as usual. `output=m3u8` is honoured. If the channel list cannot be read, IPTV Boss's
  own refusal is passed on unchanged, so nothing is hidden.

## 1.1.0

Fixes found in production by NemosTV (thank you) and brought into the product in a
form that works for every install.

- **Fix: ids past 32 bits broke players.** IPTV Boss builds ids as item × 10000 + layout,
  and a big layout crosses 2,147,483,647. TiviMate reads ids as a Java int and drops
  the whole list at the first oversized one, so movies and series vanished. Oversized ids
  are now sent to players compacted (item × 100 + layout × 10 + 7) and expanded back on
  every request that carries one: `player_api.php` parameters (query and form) and
  `/live/` and `/movie/` stream paths. Ids inside the limit are untouched, byte for byte.
  Series episode ids are never touched.
- **Fix: `get_vod_info` and `get_series_info` lost their redirect.** IPTV Boss answers
  them with a 302 to the provider; the middleware now passes any non-JSON answer through
  with all of its headers.
- **Fix: an empty or cut guide could replace a good one.** IPTV Boss answers `xmltv.php`
  with an empty body while it rewrites a guide. A download that is not a whole XMLTV file
  is thrown away and the current guide stays; while one request rebuilds a guide, the
  others keep using the current one instead of waiting or rebuilding themselves.
- **Fix: category ids repeat across layouts.** The catalogue was keyed by (type, id), so
  two layouts with a group 12 overwrote each other and every service downloaded a mixed
  list. It is now keyed by (type, layout, id); a 1.0 database is migrated on start. Send
  `layout` on `categories/refresh` and on picks so the middleware never has to guess.
  Layout 0 is a real layout, not "unknown".
- **Change: a category that disappears is no longer marked removed.** Sports groups
  empty out between games and seasons, and a removal made panels delete the bouquet and
  the customer's link. New setting `MW_CATEGORY_GRACE_DAYS`: 0 (default) never marks a
  category removed; N marks it removed once it has been missing for N days. A category
  that comes back clears its own removal.
- **Faster: customers without picks no longer cost a JSON parse.** A full list is sent as
  IPTV Boss's own bytes (ids compacted), prepared once per distinct answer and kept in a
  cache bounded by `MW_LIST_CACHE_MB` (default 64, 0 = off); gzip only when the player
  asks for it, with `Vary: Accept-Encoding`.
- **Faster: category lists are written to the catalogue once per distinct answer**, not on
  every request.
- Picks saved for a line whose layout is not known yet hide the rest instead of excluding
  another layout's ids. `GET .../picks` now reports the customer's `layout`.
- Tests for all of it (19 new).

## 1.0.0

- **Fix: gzip sent to clients that didn't ask for it.** When a request had no
  `Accept-Encoding`, aiohttp added `Accept-Encoding: gzip` on the way to IPTV Boss, and
  the gzipped answer was streamed back undecoded. IPTV Boss's own desktop app (Java
  HttpClient) sends no `Accept-Encoding` and can't read gzip, so its XC cloud sync read
  the server revision as 0 and failed with "XC Server does not have an authoritative
  database backup" / "The local XC backup is ahead of the server backup". IPTV Boss is
  now asked for `identity` unless the client itself accepts compression. Players that
  send `Accept-Encoding: gzip` still get gzip.
- **Fix: request bodies lost their `Content-Length`.** Bodies were streamed to IPTV Boss
  chunked. IPTV Boss rejects cloud database uploads without a length, so the desktop's
  Push Now failed with "Backup size is missing or exceeds 1 GB". The client's
  `Content-Length` is now kept.
- **New setting `MW_FORWARDED_PROTO`.** IPTV Boss running with `BEHIND_HTTPS_PROXY=true`
  answers plain-HTTP requests without `X-Forwarded-Proto: https` with 426, which broke
  the middleware's own calls (health, category refresh, guide). Set it to `https` in that
  case. A player proxy's own `X-Forwarded-Proto` still wins. Default is unchanged.
- Tests for all three.

## 0.1.0

- First release.
