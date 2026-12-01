# Apollo

Apollo finds concerts by artists in your Ampache library. See what's coming up in your own dashboard and get an email when Apollo finds new shows.

Alerts cover gigs in Bizkaia for artists from Spain and gigs anywhere in Spain for artists from elsewhere.

![The Upcoming dashboard showing concert dates, venues, and source links](docs/screenshots/upcoming.png)

## Worldwide tours

See where your artists are playing next. Browse announced dates on the map or filter by artist and country.

[![Worldwide tours with the map, filters, and an artist's next date](docs/screenshots/worldwide-tours-preview.png)](docs/screenshots/worldwide-tours.png)

## Artists

Search your Ampache library, see who has upcoming dates, and correct an artist's country if needed.

[![The Artists tab showing country flags and upcoming tour status](docs/screenshots/artists-preview.png)](docs/screenshots/artists.png)

## Try it locally

You'll need an Ampache library and Linux with Python 3.11 or newer and `tzdata`. The default setup uses the Ampache API and requires Ampache 7.7.1 or newer.

1. From the project directory, create your local settings.

   ```sh
   test -f config.toml || cp config.example.toml config.toml
   test -f .env || cp .env.example .env
   chmod 600 .env
   ```

2. In `.env`, set `AMPACHE_URL`, `AMPACHE_API_KEY`, and `MUSICBRAINZ_CONTACT` (an email address or URL for artist lookups). See the [Ampache setup guide](docs/user-guide.md#read-the-ampache-catalog) for API permissions and Docker setup.

3. Start the dashboard.

   ```sh
   ./bin/apollo web
   ```

   Open [localhost:8787](http://127.0.0.1:8787) and click refresh on **Upcoming** to check for shows. The first scan can take a few minutes.

## More help

- [Set up email delivery](docs/user-guide.md#set-up-email-delivery) and [schedule daily checks](docs/user-guide.md#schedule-daily-checks).
- [Browse concert sources](docs/user-guide.md#concert-sources) or [read the full user guide](docs/user-guide.md).
