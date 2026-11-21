'use strict';

import { renderTourMap } from './tour-map.js';

const byId = (id) => document.getElementById(id);
const views = {
  upcoming: {
    icon: 'calendar', label: 'Concert calendar', title: 'On the calendar',
    documentTitle: 'Concerts',
    description: 'Upcoming shows in Spain from the artists you follow on Ampache.',
    heading: 'Upcoming concerts', search: 'Find artist, venue or city',
    artwork: {
      src: './hero.webp', height: 1083,
      alt: 'A woman listening to songbirds as her hair and dress curve through an ornate frame.',
    },
  },
  tours: {
    icon: 'world', label: 'Worldwide tours', title: 'World tour dates',
    documentTitle: 'Worldwide tours',
    description: 'See where your artists are playing next, wherever the tour takes them.',
    heading: 'Artists with live dates', search: 'Find an artist',
    artwork: {
      src: './hero-tours.webp', height: 1050,
      alt: 'A dancer in a flowing pink dress with auburn hair and scattered leaves, framed by a blue and gold circle.',
    },
  },
};
const refreshViews = {
  upcoming: {
    kind: 'scan',
    label: 'Scan concert sources now',
    running: 'Scanning concert sources…',
    disabled: 'Enable a source in Source health to start a scan.',
    completed: 'Concert scan complete.',
    partial: 'Concert scan finished. Some sources or artists could not be checked.',
    failed: 'The concert scan could not finish. Try again shortly.',
  },
  tours: {
    kind: 'tour',
    label: 'Refresh worldwide tour dates now',
    running: 'Checking worldwide tour dates… This can take several minutes.',
    completed: 'Worldwide tour dates updated.',
    partial: 'Tour refresh finished. Some artists could not be checked.',
    failed: 'The tour refresh could not finish. Try again shortly.',
  },
  artists: {
    kind: 'artists',
    label: 'Refresh the Ampache artist catalog',
    running: 'Reading the Ampache artist catalog…',
    completed: 'Artist catalog updated.',
    partial: 'Artist catalog updated. Some information may be unavailable.',
    failed: 'Could not refresh the artist catalog. Try again shortly.',
  },
};
const dateFormatter = new Intl.DateTimeFormat('en-GB', { dateStyle: 'medium', timeZone: 'UTC' });
const monthFormatter = new Intl.DateTimeFormat('en-GB', { month: 'short', timeZone: 'UTC' });
const updatedFormatter = new Intl.DateTimeFormat('en-GB', { dateStyle: 'medium', timeStyle: 'short', timeZone: 'Europe/Madrid' });
const countryNames = typeof Intl.DisplayNames === 'function' ? new Intl.DisplayNames('en', { type: 'region' }) : null;
const state = {
  view: 'upcoming', data: null, error: false, loading: true, refresh: {},
  sourcesOpen: false, sourcePending: new Set(), sourceError: '',
  concertPending: new Set(), concertErrors: new Set(),
};
let loadVersion = 0;

function element(tag, className = '', content) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== undefined) node.textContent = content;
  return node;
}

function icon(name) {
  const namespace = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(namespace, 'svg');
  const use = document.createElementNS(namespace, 'use');
  svg.setAttribute('class', 'icon');
  svg.setAttribute('aria-hidden', 'true');
  use.setAttribute('href', `#icon-${name}`);
  svg.append(use);
  return svg;
}

function externalLink(url, label, className = '') {
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    return null;
  }
  if (!['https:', 'http:'].includes(parsed.protocol) || parsed.username || parsed.password) return null;
  const link = element('a', className, label);
  link.href = parsed.href;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  return link;
}

function day(value) {
  return /^\d{4}-\d{2}-\d{2}$/.test(value) ? new Date(`${value}T12:00:00Z`) : null;
}

function formatDate(value) {
  const parsed = day(value);
  return parsed && !Number.isNaN(+parsed) ? dateFormatter.format(parsed) : 'Date unavailable';
}

function dateRange(start, end) {
  return end && end !== start ? `${formatDate(start)} – ${formatDate(end)}` : formatDate(start);
}

function dateBlock(value) {
  const date = day(value);
  const box = element('time', 'date-block');
  if (!date || Number.isNaN(+date)) {
    box.textContent = 'TBA';
    return box;
  }
  box.dateTime = value;
  box.setAttribute('aria-label', formatDate(value));
  box.append(
    element('span', 'date-month', monthFormatter.format(date)),
    element('span', 'date-day', String(date.getUTCDate()).padStart(2, '0')),
    element('span', 'date-year', date.getUTCFullYear()),
  );
  return box;
}

function countryName(value) {
  if (!value) return '';
  const text = value.trim();
  if (text === 'UK') return 'United Kingdom';
  if (/^[A-Z]{2}$/.test(text)) return countryNames?.of(text) || text;
  return text;
}

function eventLocation(event) {
  return [...new Set([event.venue, event.city, countryName(event.country)].filter(Boolean))].join(', ');
}

function normalized(text) {
  return String(text ?? '').normalize('NFD').replace(/\p{Diacritic}/gu, '').toLowerCase().trim();
}

function concertRow(concert) {
  const row = element('li', 'concert');
  row.classList.toggle('is-ignored', concert.ignored);
  const info = element('div', 'event-content');
  const heading = element('h3', 'event-title', concert.artist || concert.title);
  const place = element('p', 'event-place');
  const cityVenue = [...new Set([concert.venue, concert.city].filter(Boolean))].join(', ');
  place.append(icon('pin'), element('span', '', cityVenue || 'Venue to be announced'));
  info.append(heading, place);
  if (concert.ends_on && concert.ends_on !== concert.date) {
    info.append(element('span', 'event-range', `Through ${formatDate(concert.ends_on)}`));
  }
  const links = element('div', 'event-links');
  for (const [url, label] of Object.entries(concert.links ?? {})) {
    const link = externalLink(url, label || 'Event details');
    if (link) links.append(link);
  }
  const actions = element('div', 'concert-actions');
  if (links.childElementCount) actions.append(links);
  const button = element('button', 'concert-ignore', concert.ignored ? 'Undo ignore' : 'Ignore');
  button.type = 'button';
  button.id = `concert-ignore-${concert.id}`;
  button.disabled = state.concertPending.has(concert.id);
  button.setAttribute('aria-label', `${concert.ignored ? 'Undo ignore for' : 'Ignore'} ${heading.textContent}, ${formatDate(concert.date)}`);
  button.addEventListener('click', () => toggleConcertIgnore(concert, button));
  actions.append(button);
  if (state.concertErrors.has(concert.id)) {
    const feedback = element('p', 'concert-action-error', 'Could not save. Try again.');
    feedback.setAttribute('role', 'status');
    actions.append(feedback);
  }
  row.append(dateBlock(concert.date), info, actions);
  return row;
}

async function toggleConcertIgnore(concert, button) {
  const { id, ignored } = concert;
  if (state.concertPending.has(id)) return;
  const hadFocus = document.activeElement === button;
  state.concertPending.add(id);
  state.concertErrors.delete(id);
  button.disabled = true;
  try {
    const saved = await requestJSON(`./api/concerts/${id}/ignore`, {
      method: 'POST', headers: { 'X-Apollo-Concert-Ignored': String(!ignored) },
    });
    const current = state.data.concerts.find((item) => item.id === id);
    if (current) current.ignored = saved.ignored;
    if (state.loading) await load();
  } catch {
    state.concertErrors.add(id);
  } finally {
    state.concertPending.delete(id);
    if (state.view === 'upcoming') {
      const restoreFocus = hadFocus && (document.activeElement === document.body || document.activeElement === button);
      renderResults();
      if (restoreFocus) byId(button.id)?.focus();
    }
  }
}

function tourRow(artist) {
  const item = element('li', 'tour-item');
  const details = element('details');
  const summary = element('summary');
  const next = artist.dates[0];
  const info = element('span', 'event-content');
  const place = element('span', 'event-place');
  place.append(icon('pin'), element('span', '', eventLocation(next) || 'Venue to be announced'));
  info.append(element('span', 'event-title', artist.artist), place);
  const count = element('span', 'expand');
  const countLabel = `${artist.dates.length} ${artist.dates.length === 1 ? 'date' : 'dates'}`;
  count.append(element('span', 'date-count', countLabel), icon('chevron'));
  summary.append(dateBlock(next.date), info, count);
  details.append(summary);
  const dates = element('ul', 'tour-dates');
  for (const event of artist.dates) {
    const li = element('li', 'tour-date');
    const time = element('time', '', dateRange(event.date, event.ends_on));
    time.dateTime = event.date;
    li.append(time, element('p', '', eventLocation(event) || 'Venue to be announced'));
    const link = externalLink(event.url, 'Event details');
    if (link) li.append(link);
    dates.append(li);
  }
  details.append(dates);
  const profile = externalLink(artist.profile_url, 'Full Songkick calendar', 'profile-link');
  if (profile) details.append(profile);
  item.append(details);
  return item;
}

function metric(list, name, value) {
  const group = element('div');
  group.append(element('dt', '', name), element('dd', '', value));
  list.append(group);
}

function insightTitle(symbol, title) {
  const heading = element('div', 'insights-heading');
  heading.append(icon(symbol), element('h2', '', title));
  return heading;
}

function scanInsight(scan, sources) {
  const heading = insightTitle('layers', 'Source health');
  const active = sources.filter((source) => source.enabled);
  const done = active.filter((source) => source.listings !== null && !source.error).length;
  const failed = active.filter((source) => source.error).length;
  const parts = [heading];
  if (active.length) {
    parts.push(element('p', 'snapshot', `${done} / ${active.length}`), element('p', 'snapshot-description', 'enabled sources responded'));
  } else {
    parts.push(element('p', 'snapshot-description', 'All sources are disabled.'));
  }
  const stats = element('dl', 'source-meta');
  const checked = scan?.checked_at ? checkTime(scan.checked_at) : (scan?.day ? formatDate(scan.day) : 'Not yet scanned');
  metric(stats, 'Last scan', checked);
  metric(stats, 'Unavailable sources', failed);
  parts.push(stats);
  const details = element('details', 'source-details');
  details.open = state.sourcesOpen;
  const summary = element('summary', '', 'Manage sources');
  summary.append(icon('chevron'));
  const list = element('ul', 'source-list');
  for (const source of sources) {
    const item = element('li', source.enabled && source.error ? 'source-error' : '');
    const label = element('label', 'source-toggle');
    const checkbox = element('input');
    checkbox.type = 'checkbox';
    checkbox.id = `source-${source.key}`;
    checkbox.checked = source.enabled;
    checkbox.disabled = state.sourcePending.has(source.key);
    checkbox.addEventListener('change', () => updateSource(source, checkbox));
    label.append(checkbox, element('span', '', source.name));
    let status = 'Disabled';
    if (source.enabled) status = source.error || (source.listings === null ? 'Not scanned' : `${source.listings} listings`);
    item.append(label, element('span', 'source-result', status));
    list.append(item);
  }
  const feedback = element('p', 'source-feedback', state.sourceError || 'Changes apply to the next scan.');
  feedback.setAttribute('role', 'status');
  details.append(summary, feedback, list);
  parts.push(details);
  return parts;
}

function rememberSourcesOpen() {
  const details = byId('insights').querySelector('.source-details');
  if (details) state.sourcesOpen = details.open;
}

function renderSourceHealth() {
  rememberSourcesOpen();
  const { scan, sources } = state.data;
  byId('insights').replaceChildren(...scanInsight(scan, sources));
}

async function updateSource(source, checkbox) {
  const enabled = checkbox.checked;
  const hadFocus = document.activeElement === checkbox;
  state.sourcePending.add(source.key);
  checkbox.disabled = true;
  state.sourceError = '';
  renderRefresh();
  try {
    const saved = await requestJSON(`./api/sources/${encodeURIComponent(source.key)}`, {
      method: 'POST', headers: { 'X-Apollo-Source-Enabled': String(enabled) },
    });
    const current = state.data.sources.find((row) => row.key === source.key);
    if (current) current.enabled = saved.enabled;
    if (saved.enabled && state.refresh.upcoming === 'disabled') delete state.refresh.upcoming;
    await load();
  } catch {
    state.sourceError = `Could not save the setting for ${source.name}. Try again.`;
  } finally {
    state.sourcePending.delete(source.key);
    if (state.view === 'upcoming') renderSourceHealth();
    renderRefresh();
    if (hadFocus && document.activeElement === document.body) byId(checkbox.id)?.focus();
  }
}

function checkTime(value) {
  const parsed = new Date(value);
  return value && !Number.isNaN(+parsed) ? `${updatedFormatter.format(parsed)} (Madrid)` : 'Not yet checked';
}

function tourInsight(tours) {
  const heading = insightTitle('world', 'Tour snapshot');
  const stats = element('dl', 'source-meta');
  metric(stats, 'Provider', 'Songkick');
  metric(stats, 'Last checked', checkTime(tours.checked_at));
  if (!tours.available) {
    return [heading, element('p', 'snapshot-description', 'A tour lookup is needed to show international dates.'), stats];
  }
  const count = tours.artists.filter((artist) => artist.dates.length).length;
  return [heading, element('p', 'snapshot', count), element('p', 'snapshot-description', count === 1 ? 'artist with dates' : 'artists with dates'), stats];
}

function showPlaceholder(title, description, retry = false) {
  const box = element('div', 'placeholder');
  box.append(element('h3', '', title));
  if (description) box.append(element('p', '', description));
  if (retry) {
    const button = element('button', 'action', 'Try again');
    button.type = 'button';
    button.addEventListener('click', load);
    box.append(button);
  }
  byId('results').replaceChildren(box);
}

function fillCountries(tours) {
  const select = byId('country');
  const value = select.value;
  const countries = [...new Set(tours.artists.flatMap((artist) => artist.dates.map((date) => countryName(date.country))).filter(Boolean))];
  select.replaceChildren(new Option('All countries', ''));
  for (const country of countries.sort((a, b) => a.localeCompare(b))) select.add(new Option(country, country));
  select.value = countries.includes(value) ? value : '';
  byId('country-filter').hidden = state.view !== 'tours' || !countries.length;
}

function renderResults() {
  const resultStatus = byId('result-status');
  const total = byId('total');
  const filters = byId('filters');
  const toursView = state.view === 'tours';
  if (!state.data) {
    renderTourMap(null);
    total.hidden = filters.hidden = true;
    const subject = toursView ? 'tour dates' : 'concerts';
    if (state.loading) {
      byId('results').replaceChildren(element('div', 'placeholder', `Loading your ${subject}…`));
      resultStatus.textContent = `Loading ${subject}`;
    } else {
      showPlaceholder('Calendar unavailable', 'Apollo could not load the calendar. Try reloading the data.', true);
      resultStatus.textContent = 'Calendar unavailable';
    }
    return;
  }
  const { concerts, tours } = state.data;
  const query = normalized(byId('query').value);
  const country = toursView && byId('country').value;
  const artistMatches = (artist) => normalized(artist.artist).includes(query);
  let rows;
  if (toursView) {
    rows = tours.artists.filter(artistMatches).map((artist) => ({
      ...artist,
      dates: artist.dates.filter((date) => !country || countryName(date.country) === country),
    })).filter((artist) => artist.dates.length).sort((a, b) => (
      a.dates[0].date.localeCompare(b.dates[0].date) || a.artist.localeCompare(b.artist)
    ));
  } else {
    rows = concerts.filter((concert) => normalized([concert.artist, concert.title, concert.city, concert.venue].join(' ')).includes(query));
  }
  renderTourMap(toursView && tours.available ? rows : null, { dateRange, countryName, externalLink });
  const available = toursView ? tours.available : true;
  const hasRows = toursView ? tours.artists.some((artist) => artist.dates.length) : concerts.length > 0;
  total.hidden = !available;
  total.textContent = rows.length;
  filters.hidden = !available || !hasRows;
  resultStatus.textContent = `${rows.length} ${toursView ? 'artists' : 'concerts'} shown`;
  if (rows.length) {
    const list = element('ul', 'event-list');
    list.append(...rows.map(toursView ? tourRow : concertRow));
    byId('results').replaceChildren(list);
  } else if (query || country) {
    showPlaceholder('Nothing matches', 'Try another search or clear your filters.');
  } else if (toursView && !available) {
    showPlaceholder('Tour dates are not ready yet', 'Use the refresh button to check worldwide tour dates.');
  } else if (toursView) {
    showPlaceholder('No upcoming tour dates', 'The latest Songkick snapshot has no upcoming dates for your artists.');
  } else {
    showPlaceholder('No upcoming concerts', 'Your matching concerts will appear here after Apollo finds dates in Spain.');
  }
}

function renderArtistCatalog() {
  const catalog = state.data?.catalog;
  const available = Boolean(catalog?.checked_at);
  const allArtists = (catalog?.artists ?? []).filter((artist) => !artist.name.startsWith('#'));
  const query = normalized(byId('artist-query').value);
  const rows = allArtists.filter((artist) => normalized(artist.name).includes(query))
    .sort((a, b) => a.name.localeCompare(b.name));
  byId('artist-search').hidden = !allArtists.length;
  byId('artist-legend').hidden = !allArtists.length;
  byId('artist-count').hidden = !available;
  byId('artist-count').textContent = rows.length;
  byId('artist-table').hidden = !rows.length;
  const notice = byId('artist-notice');
  let message = '';
  if (!available) {
    message = state.loading ? 'Loading artist catalog…' : 'Use the refresh button to load the Ampache catalog.';
  } else if (state.error) {
    message = 'Could not reload. Showing the last available catalog.';
  } else if (!rows.length) {
    message = query ? 'No artists match the search.' : 'No artists to display.';
  }
  notice.textContent = message;
  notice.hidden = !message;
  byId('artist-rows').replaceChildren(...rows.map(artistRow));
}

function artistRow(artist) {
  const row = element('tr');
  const name = element('td', 'catalog-artist-name', artist.name);
  const country = element('td');
  const label = artist.country ? countryName(artist.country) : 'No country assigned';
  const edit = element('button', artist.country ? 'artist-country' : 'artist-country artist-country-empty');
  edit.type = 'button';
  edit.id = `artist-origin-${artist.id}`;
  edit.setAttribute('aria-label', `Edit country for ${artist.name}. ${label}`);
  if (/^[A-Z]{2}$/.test(artist.country)) {
    const flag = element('span', 'artist-flag');
    flag.setAttribute('aria-hidden', 'true');
    // The letters of the country code select a column and a row in the flag sheet.
    const column = artist.country.charCodeAt(0) - 65;
    const line = artist.country.charCodeAt(1) - 65;
    flag.style.backgroundPosition = `${4 * column}% ${4 * line}%`;
    edit.append(flag);
  }
  edit.append(element('span', '', label), icon('chevron'));
  edit.addEventListener('click', () => editArtistCountry(artist));
  country.append(edit);
  const tour = element('td');
  const active = artist.tour === 'dates';
  const status = { dates: 'Upcoming dates', no_dates: 'No upcoming dates found', unconfirmed: 'Tour not confirmed' }[artist.tour];
  const dot = element('span', active ? 'tour-dot tour-dot-active' : 'tour-dot');
  dot.setAttribute('role', 'img');
  dot.setAttribute('aria-label', status);
  dot.title = artist.tour_checked_at ? `${status} · ${checkTime(artist.tour_checked_at)}` : status;
  tour.append(dot);
  row.append(name, country, tour);
  return row;
}

function editArtistCountry(artist) {
  const dialog = byId('country-dialog');
  const picker = byId('artist-country-select');
  const countries = state.data.catalog.countries.map((code) => [code, countryName(code)]);
  countries.sort((a, b) => a[1].localeCompare(b[1]));
  const original = artist.catalog_country ? countryName(artist.catalog_country) : 'No country assigned';
  picker.replaceChildren(
    new Option(`Use catalog country (${original})`, 'auto'),
    new Option('No country assigned', 'none'),
    ...countries.map(([code, label]) => new Option(label, code)),
  );
  picker.value = artist.country_corrected ? artist.country ?? 'none' : 'auto';
  dialog.dataset.artistId = artist.id;
  byId('country-dialog-artist').textContent = artist.name;
  byId('country-dialog-error').hidden = true;
  dialog.showModal();
  picker.focus();
}

async function saveArtistCountry(event) {
  event.preventDefault();
  const dialog = byId('country-dialog');
  const save = byId('country-save');
  const cancel = byId('country-cancel');
  const picker = byId('artist-country-select');
  const error = byId('country-dialog-error');
  if (save.disabled) return;
  const id = dialog.dataset.artistId;
  save.disabled = cancel.disabled = picker.disabled = true;
  error.hidden = true;
  try {
    await requestJSON(`./api/artists/${encodeURIComponent(id)}/country`, {
      method: 'POST', headers: { 'X-Apollo-Artist-Country': picker.value },
    });
    dialog.close();
    await load();
    byId(`artist-origin-${id}`)?.focus();
  } catch {
    error.textContent = 'Could not save the country. Try again.';
    error.hidden = false;
  } finally {
    save.disabled = cancel.disabled = picker.disabled = false;
  }
}

function render() {
  const catalogView = state.view === 'artists';
  byId('artist-catalog').hidden = !catalogView;
  byId('calendar-hero').hidden = byId('calendar-dashboard').hidden = catalogView;
  for (const link of document.querySelectorAll('[data-view]')) {
    if (link.dataset.view === state.view) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  if (catalogView) {
    document.title = 'Apollo · Artists';
    const stamp = state.data?.catalog.checked_at;
    byId('masthead-data').textContent = stamp ? `Synced ${checkTime(stamp)}` : 'Ampache artist catalog';
    renderTourMap(null);
    renderArtistCatalog();
    renderRefresh();
    return;
  }
  const view = views[state.view];
  byId('hero-label').textContent = view.label;
  byId('hero-icon').setAttribute('href', `#icon-${view.icon}`);
  byId('page-title').textContent = view.title;
  byId('hero-description').textContent = view.description;
  const artwork = byId('hero-artwork');
  if (artwork.getAttribute('src') !== view.artwork.src) {
    artwork.alt = view.artwork.alt;
    artwork.height = view.artwork.height;
    artwork.src = view.artwork.src;
  }
  byId('listing-title').textContent = view.heading;
  byId('search-label').textContent = view.search;
  byId('query').placeholder = view.search;
  document.title = `Apollo · ${view.documentTitle}`;
  const notice = byId('notice');
  const status = byId('masthead-data');
  let message = '';
  if (state.data) {
    const { tours, scan } = state.data;
    fillCountries(tours);
    if (state.view === 'tours') {
      rememberSourcesOpen();
      status.textContent = tours.checked_at ? `Checked ${checkTime(tours.checked_at)}` : 'No tour snapshot';
      byId('insights').replaceChildren(...tourInsight(tours));
      if (tours.available && tours.stale) {
        message = 'This tour snapshot is out of date. Use the refresh button to check for new dates.';
      }
    } else {
      const lastScan = scan?.checked_at ? checkTime(scan.checked_at) : scan?.day && formatDate(scan.day);
      status.textContent = lastScan ? `Scanned ${lastScan}` : 'No scan recorded';
      renderSourceHealth();
    }
  } else {
    status.textContent = state.loading ? 'Loading calendar' : 'Calendar unavailable';
    byId('insights').replaceChildren();
  }
  if (state.error && state.data) {
    message = 'Could not reload. Showing the last available data.';
  }
  notice.textContent = message;
  notice.hidden = !message;
  renderRefresh();
  renderResults();
}

function renderRefresh() {
  const copy = refreshViews[state.view];
  const status = state.refresh[state.view];
  const button = byId('reload');
  button.disabled = state.loading || status === 'running' || (state.view === 'upcoming' && state.sourcePending.size > 0);
  button.title = copy.label;
  button.setAttribute('aria-label', copy.label);
  const notice = byId('refresh-status');
  const message = status === 'unconfirmed' ? 'Could not confirm the refresh status. Try again shortly.' : copy[status] ?? '';
  notice.hidden = !message;
  if (notice.textContent !== message) notice.textContent = message;
}

function readView() {
  if (window.location.hash === '#content') return;
  const next = locationHashView();
  if (next !== state.view) {
    state.view = next;
    byId('query').value = '';
    byId('country').value = '';
    render();
  }
}

function locationHashView() {
  const view = window.location.hash.slice(1);
  return Object.hasOwn(refreshViews, view) ? view : 'upcoming';
}

async function requestJSON(url, options = {}) {
  const response = await fetch(url, {
    ...options, cache: 'no-store', headers: { Accept: 'application/json', ...options.headers },
  });
  if (!response.ok) throw new Error('Apollo request failed');
  return response.json();
}

async function load() {
  const version = ++loadVersion;
  state.loading = true;
  state.error = false;
  render();
  try {
    const data = await requestJSON('./api/dashboard');
    if (!Array.isArray(data.concerts) || !Array.isArray(data.tours?.artists)
        || !Array.isArray(data.sources) || !Array.isArray(data.catalog?.artists)
        || !Array.isArray(data.catalog?.countries)) {
      throw new Error('Invalid calendar data');
    }
    if (version === loadVersion) state.data = data;
  } catch {
    if (version === loadVersion) state.error = true;
  } finally {
    if (version === loadVersion) {
      state.loading = false;
      render();
    }
  }
}

async function watchRefresh(view, url) {
  try {
    let status;
    do {
      await new Promise((resolve) => setTimeout(resolve, 2500));
      ({ status } = await requestJSON(url));
    } while (status === 'running');
    if (status === 'completed' || status === 'partial') await load();
    state.refresh[view] = status === 'idle' ? 'failed' : status;
  } catch {
    state.refresh[view] = 'unconfirmed';
  }
  renderRefresh();
}

async function startRefresh() {
  const view = state.view;
  if (state.refresh[view] === 'running') return;
  if (view === 'upcoming' && state.data?.sources.length && state.data.sources.every((source) => !source.enabled)) {
    state.refresh[view] = 'disabled';
    renderRefresh();
    return;
  }
  const url = `./api/refresh/${refreshViews[view].kind}`;
  state.refresh[view] = 'running';
  renderRefresh();
  try {
    await requestJSON(url, { method: 'POST', headers: { 'X-Apollo-Refresh': '1' } });
  } catch {
    state.refresh[view] = 'unconfirmed';
    renderRefresh();
    return;
  }
  await watchRefresh(view, url);
}

async function restoreRefresh(view) {
  const url = `./api/refresh/${refreshViews[view].kind}`;
  try {
    const { status } = await requestJSON(url);
    if (status === 'running' && !state.refresh[view]) {
      state.refresh[view] = 'running';
      renderRefresh();
      await watchRefresh(view, url);
    }
  } catch {
    // The calendar can still load when refresh status is unavailable.
  }
}

byId('query').addEventListener('input', renderResults);
byId('artist-query').addEventListener('input', renderArtistCatalog);
byId('artist-country-form').addEventListener('submit', saveArtistCountry);
byId('country-cancel').addEventListener('click', () => byId('country-dialog').close());
byId('country-dialog').addEventListener('cancel', (event) => {
  if (byId('country-save').disabled) event.preventDefault();
});
byId('country').addEventListener('change', renderResults);
byId('reload').addEventListener('click', startRefresh);
window.addEventListener('hashchange', readView);
state.view = locationHashView();
load();
for (const view of Object.keys(refreshViews)) restoreRefresh(view);
