# Apollo

Apollo reads the artist catalog from Ampache and checks upcoming concerts in Spain. It tracks dates in **Bizkaia** for artists from Spain and dates **anywhere in Spain** for artists from elsewhere. It queues qualifying announcements for a 09:00 email in `Europe/Madrid` and sends a short status email after more than 30 days without a new match.

## Setup

Use Python 3.11 or newer on Linux, with system time zone data (`tzdata`). The Python standard library provides everything the script needs. Docker mode also requires Docker access, or SSH access to the machine running Docker.

```sh
test -f config.toml || cp config.example.toml config.toml
test -f .env || cp .env.example .env
chmod 600 .env
```

Set a contact email or URL in `MUSICBRAINZ_CONTACT` to enable automatic artist verification. MusicBrainz receives this value in the request's User-Agent. Set your SMTP host in `config.toml` and a single sender and recipient in `.env`. Use port 587 with `security = "starttls"` or port 465 with `security = "ssl"`, according to your provider. For SMTP authentication, set both `SMTP_USERNAME` and `SMTP_PASSWORD`. Leave both empty for an unauthenticated relay that supports TLS. The launcher loads `.env` as a shell file, so use shell quoting for values.

### Read the Ampache catalog

**API mode** uses the existing Ampache installation URL and is the default. Set `AMPACHE_URL` to its final HTTP(S) installation URL. In Ampache, ask an administrator to manage the user API key under Admin → Browse Users, then set `AMPACHE_API_KEY` to that key. Grant the user access to the intended catalogs and allow the script host in Ampache's API/RPC access control. This mode uses JSON API requests over POST, supported from Ampache 7.7.1. See the [Ampache API guide](https://ampache.org/api/) and [access control documentation](https://ampache.org/docs/configuration/acl/).

**Docker mode** reads the artist and genre tables through a read-only transaction inside an Ampache container. Set `mode = "docker"` and `container` to the running container name under `[ampache]`. The bundled reader uses the official image's Ampache configuration and PHP MySQL support. Set `AMPACHE_URL` to build artist-page links. If Docker lives on another machine, also set `ssh_target` to an existing SSH alias or `user@host` whose account can run Docker. SSH uses a known host and noninteractive authentication. Ampache database credentials are read inside the container.

## Run and inspect

```sh
apollo
apollo --tour
apollo --tour --refresh
apollo --tour --json
apollo list --refresh
apollo list --json
bin/apollo --config config.toml artists
bin/apollo --config config.toml artists --review
bin/apollo --config config.toml artists --inventory
bin/apollo --config config.toml scan
bin/apollo --config config.toml send --dry-run
```

- Running `apollo` without arguments lists all stored upcoming matches in date order, including concerts already emailed. It shows dates, artists, venues, cities, source links, and the last scan's date and failure counts. This local query works without contacting Ampache or concert providers and does not change delivery state. `list --refresh` scans before listing; `list --json` exports the same concerts as JSON. A refresh returns a nonzero status if any source fails, while still listing the available matches.
- `artists` writes the imported catalog as JSON to standard output. Each record includes the Ampache artist ID and page, resolution status, country code, and `is_spanish` flag. The `origin_source` field distinguishes MusicBrainz results from manual overrides.
- `artists --review` writes entries needing review, such as ambiguous identities and performers whose country is unknown. Explicit exclusions are omitted.
- `artists --inventory` reads Ampache, existing lookups and manual overrides without making MusicBrainz requests. Use it with `--review` to inspect unresolved entries in the current inventory.
- `scan` fetches the configured sources, reports errors per source, and stores matching upcoming concerts in SQLite for later delivery. It looks ahead 365 days by default.
- `send --dry-run` prints the pending email preview and preserves its delivery state. Run `send` without `--dry-run` to deliver after 09:00 Madrid time.

### Web dashboard

Run `apollo web` and open [the dashboard](http://127.0.0.1:8787) in a browser on the same machine. Use `apollo web --port 8790` if 8787 is already in use. The dashboard opens with the saved concert list and worldwide tour dates.

Click the refresh button on **Upcoming** to scan concert sources and queue any new matches for the scheduled email. On **Worldwide tours**, the same button checks artist calendars around the world. The dashboard shows progress and loads the results when the lookup finishes. A tour refresh can take several minutes.

The **Worldwide tours** map opens centred on Bilbao. Use the zoom controls, drag the map, or choose **World** for the full view. Markers open the dates and venues at that location and follow the artist and country filters. When the publisher gives no venue coordinates, the map uses the city centre when it can resolve the city. Dates without a location stay in the list.

Use **Ignore** to dim a concert in **Upcoming**. Apollo saves the choice for that concert and keeps it in the list. **Undo ignore** restores the original appearance.

**Artists** lists the Ampache inventory, including entries without a country. Names beginning with `#` are hidden from the list. Select an artist’s country to correct it, clear it, or restore the catalog value. Apollo saves country corrections locally and uses them in future scans. The green dot means Apollo found an upcoming date. The grey dot means there are no confirmed dates, with a tooltip that distinguishes a checked calendar from an unconfirmed tour. Use the refresh button on this tab to sync the Ampache inventory.

Open **Source health → Manage sources** to enable or disable individual calendar connectors. Choices are saved in the local database and take priority over the corresponding defaults in `[sources]`. They apply to the next scheduled, command-line, or web scan. Turning off a source keeps concerts already found through it.

On the server, install the bundled user unit with `install -m 644 deploy/systemd/apollo-web.service ~/.config/systemd/user/`, then run `systemctl --user daemon-reload` and `systemctl --user enable --now apollo-web.service`. The dashboard listens on loopback. From another device, open a tunnel using the same SSH destination you use to administer the server:

```sh
ssh -N -L 8787:127.0.0.1:8787 tendo@urtzi.es
```

Keep that session open and visit [the dashboard](http://127.0.0.1:8787) on your device. The web process reads the SQLite database and the private tour snapshot, and launches the Apollo CLI for requested refreshes. These files stay in the existing state directory.

Both header illustrations are from Alphonse Mucha’s *The Arts* series (1898). **Upcoming** uses [Music](https://commons.wikimedia.org/wiki/File:Alfons_Mucha_-_The_Arts_Music,_1898.jpg) and **Worldwide tours** uses [Dance](https://commons.wikimedia.org/wiki/File:Alfons_Mucha_-_The_Arts_Dance,_1898.jpg).

The map is served locally using [Leaflet 1.9.4](https://leafletjs.com/) and [Leaflet.markercluster 1.5.3](https://github.com/Leaflet/Leaflet.markercluster). The [Natural Earth 1:50m boundaries](https://github.com/nvkelso/natural-earth-vector/blob/v5.1.2/geojson/ne_50m_admin_0_countries.geojson) are bundled as GeoJSON with coordinates rounded to four decimal places. The city index uses [GeoNames](https://www.geonames.org/export/) data under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). To rebuild it, run `python3 -m scripts.build_city_catalog /path/to/geonamescache.whl` with the [geonamescache 3.0.2 wheel](https://pypi.org/project/geonamescache/3.0.2/).

Country flags in **Artists** are bundled from [Flagpedia](https://flagpedia.net/download/icons).

### Worldwide tour status

`apollo --tour` (also `apollo tour`) lists followed artists with upcoming physical live dates **in any country**, including Spanish performers playing outside Bizkaia. It reads the current Ampache inventory and existing identity verification, then consults public Songkick artist calendars. When available, MusicBrainz's external links identify the correct Songkick profile; otherwise a unique exact name or verified alias is required. No new API credential is needed. Artist profile requests are spaced at least one second apart; the first lookup of a large library can take several minutes and reports progress to standard error.

The output groups artists with dates and shows up to three published dates per artist, with city, country, venue, event links, and the full artist calendar. It reports **dates announced**, which can be well in the future; this is not proof of a named tour or continuous touring today. Counts describe the dates found in the public page, not a guaranteed complete itinerary. Dates keep the venue's published calendar day and festival date range. Cancelled, postponed, online-only, past, tribute, and unrelated artists' dates are excluded. A deceased-person flag from MusicBrainz also excludes the performer from live-tour results, even when a ticket calendar attributes future tribute dates to that profile. Ended groups are not automatically excluded, as they may reunite.

Tour lookups have their own private SQLite cache, valid for 24 hours by default, and a separate execution lock. `apollo --tour --refresh` refreshes the calendars; `apollo --tour --json` exports the full report with all dates found and status for every checked artist. Failures retry after 15 minutes unless forced. The lookup window defaults to 730 days; adjust `cache_hours`, `lookahead_days`, and `request_interval_seconds` under `[tour]` if needed. Repeated Ampache records with the same verified identity appear once.

An inaccessible calendar, missing profile, ambiguous identity, or unverified catalog entry is reported separately from a confirmed calendar with no dates. Old cached dates are retained when a refresh fails, but are marked stale and excluded from the confirmed-date group. No dates found does not establish that a performer is inactive. If Songkick returns HTTP 403/429, or three requests fail consecutively, further Songkick requests stop for that run. Unknown-country performers can be included when their identity is verified; genre buckets and explicit exclusions remain excluded.

To select an artist profile explicitly, add the numeric Ampache ID and Songkick ID under `[tour.songkick_ids]`:

```toml
[tour.songkick_ids]
"42" = 123456
```

Worldwide lookups do not queue international emails, change concert delivery state, or alter the 04:00 scan and 09:00 mail schedule. Regular concert alerts continue to use the Bizkaia/Spain rules.

Keep exports in the ignored `private/` directory. The state database and local settings, including `.env`, are also ignored by Git.

```sh
mkdir -p -m 700 private
(umask 077; bin/apollo --config config.toml artists > private/artists.json)
(umask 077; bin/apollo --config config.toml artists --review > private/artists-review.json)
```

### Review artist identities

Ampache can produce artist pages for genre names that were stored in artist tags. Apollo flags name-only entries that collide with Ampache genres and holds ambiguous or unverified entries for review. Identification by name requires an exact normalized artist name or performer alias and a single MusicBrainz identity. When the library provides a MusicBrainz artist ID, the script uses that ID directly. Only verified performers with a known country are eligible for alerts.

The `country` field uses ISO 3166-1 alpha-2 codes. MusicBrainz's associated country usually reflects an artist's origin and can reflect their main country of activity. The script queries MusicBrainz at most once per second. It caches verified lookups for 90 days by default and refreshes unresolved lookups after at most seven days. The first catalog run can take several minutes. An unresolved country leaves `is_spanish` unknown and prevents automated alerts until the entry is resolved. See [MusicBrainz artist guidelines](https://musicbrainz.org/doc/Style/Artist) and [API rate limits](https://musicbrainz.org/doc/MusicBrainz_API/Rate_Limiting).

Add overrides by numeric Ampache artist ID in `config.toml`. A `country` override confirms that the entry represents a performer and sets that performer's origin directly. A MusicBrainz `mbid` selects a specific profile. Add `aliases` for alternate spellings used on concert listings, or use `exclude = true` to leave a catalog entry out of alerting.

```toml
[artists."42"]
country = "ES"
aliases = ["Example Artist", "Example Artist & Friends"]

[artists."105"]
exclude = true
```

If your library uses a distinctive prefix for genre or collection labels, add it to `exclude_name_prefixes` under `[ampache]`. Explicit artist overrides take priority over this filter.

## Concert sources

The example configuration enables these public listings. Coverage combines local Euskadi and Bizkaia venues with dates across Spain from Last Tour.

| Source | Coverage |
| --- | --- |
| [Kulturklik](https://opendata.euskadi.eus/catalogo/-/kulturklik-agenda-cultural/) | Open cultural calendar with concerts and festivals |
| [Kultura Live](https://kulturalive.com/es/salas/santana-27-fever) | Santana 27 / Fever, Bilbao. Uses the venue filter on Kultura Live's public agenda if the dedicated page fails. |
| [Euskal Herriko Teknoa](https://www.euskalherrikoteknoa.eu/recintos/sala-sonora/) | Sala Sonora, Erandio |
| [Futura Tickets](https://app.futuratickets.com/es/agenda/recinto/sala-mytho-bilbao-bilbao) | Sala Mytho, Bilbao |
| [Crystal](https://elcrystalbilbao.com/) | Crystal, Bilbao |
| [Bilbao BBK Live](https://bilbaobbklive.com/en/lineup/) | Festival lineup and the published festival date range |
| [Last Tour](https://lasttour.org/es/agenda/) | Promoter concert and festival dates across Spain |
| [Bizkaia Now / Euskadi Now](https://bizkaianow.com/?modo=fiesta&when=finde) | Public API; Bizkaia concerts and nightlife in the requested upcoming weekend |
| [JacksOnLive](https://www.jacksonlive.es/vizcaya) | Bizkaia inventory with named performers, requesting up to 500 concerts |
| [Wegow](https://www.wegow.com/es-es/conciertos/geo/espana/vizcaya/bilbao/?type=concert&page=1) | Bilbao concerts through the public API used by its website, with pagination |
| [Bandsintown Bilbao](https://www.bandsintown.com/c/bilbao-spain) | City-page schema.org adapter; currently returns HTTP 403 from this server |
| [FanMusicFest](https://fanmusicfest.com/calendario-festivales) | Spain festival dates and published artist lineups from the current edition's detail page |
| [Fever official website](http://fever.es/) | Santana 27 / Fever's own agenda, in addition to Kultura Live |
| [Resident Advisor Bilbao](https://ra.co/events/es/bilbao) | City-page schema.org adapter; currently returns HTTP 403 from this server |
| [Fourvenues / Sala Sonora](https://site.fourvenues.com/es/sala-sonora) | Venue-page schema.org adapter; currently returns HTTP 403 from this server |

The `[sources]` flags set the initial choices for the dashboard, including the `national_agendas` and `local_agendas` groups. The dashboard can override each connector individually. Credentialed providers and custom JSON-LD calendars appear after they have been configured. Bizkaia Now redirects to Euskadi Now. Its adapter makes one bounded weekend music query and retains links to the publisher.

The example starts with Bandsintown Bilbao, Resident Advisor Bilbao and Fourvenues / Sala Sonora disabled because their calendars return HTTP 403 from this server. The dashboard can enable each of them again. HTTP errors and missing metadata are reported as source failures while the other agendas continue. `apollo` and the scan log show unavailable sources. A scan exits with status 1 if an enabled source fails.

FanMusicFest follows same-host next-page links and reads up to 50 festival detail pages in a scan. Announced festivals without a published performer list are counted in the source results but cannot produce an artist match. The festival's published date range is retained rather than guessing an individual artist's performance day. Fever's text agenda sometimes omits the year: a dated ticket link or an unambiguous weekday/date within 180 days is required. Lineups that exist only inside poster images are not guessed. Each provider's explicit location takes priority over venue defaults, which protects the Spanish-artist Bizkaia filter on calendars containing nearby cities. Common JacksOnLive venue spellings for Bilbao Arena and Santana 27 are normalized so another source link does not create a duplicate alert.

To add Ticketmaster's Spain catalog, set a Discovery API key in `TICKETMASTER_API_KEY` and uncomment `ticketmaster_api_key_env` under `[sources]`. The source uses named event performers for matching. [Ticketmaster Discovery API](https://developer.ticketmaster.com/products-and-docs/apis/discovery-api/v2/)

For Bandsintown, add one `[[sources.bandsintown]]` table per confirmed Ampache artist ID with an authorized Bandsintown artist name or ID. Put the corresponding key in the environment variable specified by `app_id_env`. Access depends on an artist-authorized key or a Bandsintown agreement. [Bandsintown API access](https://help.artists.bandsintown.com/en/articles/7053475-what-is-the-bandsintown-api)

Add more venue, festival, or publisher pages with `[[sources.jsonld]]`. Use a page that publishes schema.org event metadata, or set `listing = true` for a schema.org `ItemList` whose entries link to event pages on the same host. The script follows up to 25 detail links from each listing page. Use the optional location fields when the calendar serves a known venue and its event metadata omits the location.

Coverage depends on the calendars a promoter uses and when they publish confirmed dates. If a festival lists its performers without daily set times, the alert can show the festival's announced date range. Ambiguous names and events without enough location information may require manual review or go unmatched.

## Schedule daily checks

### Installed server

The installation in `/opt/apollo` uses user systemd timers. The bundled units explicitly schedule `scan` at **04:00 Europe/Madrid** and `send` at **09:00 Europe/Madrid**, including daylight saving changes. User lingering must be enabled so the timers run after logout; it is already enabled for `tendo` on this server. `Persistent=true` catches missed activations when the user manager restarts. The send command still enforces its 09:00 delivery gate. A catch-up before 09:00 waits for that day's normal send activation.

```sh
mkdir -p ~/.config/systemd/user ~/.local/bin
cp deploy/systemd/apollo-* ~/.config/systemd/user/
install -m 755 bin/apollo-global ~/.local/bin/apollo
systemctl --user daemon-reload
systemctl --user enable --now apollo-scan.timer apollo-send.timer
systemctl --user list-timers 'apollo-*'
journalctl --user -u apollo-scan.service -u apollo-send.service -n 80
```

The installed `apollo` command lives in `/home/tendo/.local/bin`, which is already on the user's `PATH`, and works from any directory. The launcher loads `/opt/apollo/.env`. SMTP uses the same local Postfix relay as Grafana (`tendo-server.urtzi.es:25`, verified STARTTLS); the sender and recipient are copied from Quiniela into Apollo's private `.env`. Postfix keeps and uses the existing upstream authentication, so Apollo needs no duplicate SMTP password.

To change the hours, edit the `OnCalendar` entries in `~/.config/systemd/user/apollo-{scan,send}.timer`, then run `systemctl --user daemon-reload` and restart both timers. Do not also enable cron entries for the same installation.

### Alternative: cron

These are example crontab entries for installations without systemd timers. Replace the project path with your local checkout path. Set the scheduler to `Europe/Madrid`. Cron implementations that support `CRON_TZ` can use the directive shown here.

```cron
CRON_TZ=Europe/Madrid
0 4 * * * /absolute/path/to/apollo/bin/apollo --config config.toml scan
0 9 * * * /absolute/path/to/apollo/bin/apollo --config config.toml send
```

Cron jobs use the same state database as manual runs and the launcher's `.env`. If your cron daemon sends mail for command output, route that output to a local log or set `MAILTO=""` for these jobs. Keep the state database between runs so the script remembers which concerts it has already sent. An empty digest becomes a heartbeat only after more than `heartbeat_days` without a new matching concert or a recent heartbeat, and only when that day's scan reached a concert source successfully. A heartbeat identifies any partial source or artist lookup failures.

## Tests

```sh
python3 -m unittest discover -s tests -v
```
