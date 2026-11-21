const bilbao = [43.2627, -2.9253];
const worldBounds = [[-59, -180], [83, 180]];
let initialization;
let currentArtists;

function node(tag, className, text) {
  const el = document.createElement(tag);
  el.className = className;
  if (text) el.textContent = text;
  return el;
}

function loadScript(name) {
  return new Promise((resolve, reject) => {
    const script = document.createElement('script');
    script.src = new URL(`./map/${name}`, import.meta.url);
    script.onload = resolve;
    script.onerror = reject;
    document.head.append(script);
  });
}

function mapIcon(count, cluster = false) {
  const badge = node('span', '', String(count));
  return window.L.divIcon({
    className: cluster ? 'tour-map-cluster' : 'tour-map-pin',
    iconSize: cluster ? [40, 40] : [30, 30],
    html: badge,
  });
}

async function showBaseMap() {
  const world = fetch('./map/world.json').then((response) => {
    if (!response.ok) throw new Error('World map unavailable');
    return response.json();
  });
  const [countries] = await Promise.all([world, loadScript('leaflet.js')]);
  await loadScript('leaflet.markercluster.js');
  const L = window.L;
  const container = document.getElementById('tour-map');
  const map = L.map(container, {
    center: bilbao, zoom: 5, minZoom: 0, maxZoom: 11, zoomSnap: 0.25, preferCanvas: true, scrollWheelZoom: false,
    maxBounds: [[-85, -180], [85, 180]], maxBoundsViscosity: 0.9,
  });
  container.addEventListener('focus', () => map.scrollWheelZoom.enable());
  container.addEventListener('blur', () => map.scrollWheelZoom.disable());
  L.geoJSON(countries, {
    interactive: false,
    style: { fillColor: '#f4ebd5', fillOpacity: 1, color: '#849284', weight: 0.7 },
  }).addTo(map);
  L.circleMarker(bilbao, { radius: 4, color: '#8b6540', weight: 1.5, fillOpacity: 0, interactive: false }).addTo(map);
  map.attributionControl.setPrefix(false);
  map.attributionControl.addAttribution('<a href="https://www.naturalearthdata.com/">Natural Earth</a> · <a href="https://www.geonames.org/">GeoNames</a>');
  const clusters = L.markerClusterGroup({
    maxClusterRadius: 42,
    showCoverageOnHover: false,
    animate: false,
    iconCreateFunction: (cluster) => mapIcon(
      cluster.getAllChildMarkers().reduce((sum, marker) => sum + marker.options.dateCount, 0),
      true,
    ),
  }).addTo(map);
  const worldButton = document.getElementById('map-world');
  const bilbaoButton = document.getElementById('map-bilbao');
  worldButton.addEventListener('click', () => map.fitBounds(worldBounds, { padding: [12, 12], animate: false }));
  bilbaoButton.addEventListener('click', () => map.setView(bilbao, 5, { animate: false }));
  worldButton.disabled = bilbaoButton.disabled = false;
  return { map, clusters };
}

function datePopup(label, events, format) {
  const box = node('div', 'tour-map-popup');
  box.append(node('h3', '', label));
  if (events.every(({ event }) => event.location_precision === 'city')) {
    box.append(node('p', 'map-precision', 'Approximate location · city centre'));
  }
  const list = node('ul', 'map-date-list');
  for (const { artist, event } of events) {
    const item = node('li', '');
    item.append(format.externalLink(event.url, artist) ?? node('span', '', artist));
    const date = format.dateRange(event.date, event.ends_on);
    item.append(node('span', 'map-date-details', [date, event.venue].filter(Boolean).join(' · ')));
    list.append(item);
  }
  box.append(list);
  return box;
}

function showDates({ map, clusters }, artists, format) {
  map.invalidateSize({ pan: false });
  let missing = 0;
  let mapped = 0;
  const locations = new Map();
  for (const { artist, dates } of artists) {
    for (const event of dates) {
      const point = event.coordinates;
      if (!Array.isArray(point) || point.length !== 2 || !point.every(Number.isFinite)) {
        missing += 1;
        continue;
      }
      mapped += 1;
      const key = point.join(',');
      if (!locations.has(key)) locations.set(key, { point, events: [] });
      locations.get(key).events.push({ artist, event });
    }
  }
  const markers = [];
  for (const { point, events } of locations.values()) {
    events.sort((a, b) => a.event.date.localeCompare(b.event.date) || a.artist.localeCompare(b.artist));
    const sample = events[0].event;
    const label = [sample.city || sample.venue, format.countryName(sample.country)].filter(Boolean).join(', ') || 'Tour dates';
    const title = `${label} · ${events.length} ${events.length === 1 ? 'date' : 'dates'}`;
    const marker = window.L.marker(point, { icon: mapIcon(events.length), title, dateCount: events.length });
    marker.on('add', () => marker.getElement()?.setAttribute('aria-label', title));
    marker.bindPopup(() => datePopup(label, events, format), { maxWidth: 300, maxHeight: 245 });
    markers.push(marker);
  }
  clusters.clearLayers();
  clusters.addLayers(markers);
  const status = mapped || missing ? `${mapped} ${mapped === 1 ? 'date' : 'dates'} on map` : 'No tour dates match the filters.';
  document.getElementById('map-status').textContent = missing ? `${status} · ${missing} without a location` : status;
}

export function renderTourMap(artists, format) {
  const section = document.getElementById('tour-map-section');
  currentArtists = artists;
  section.hidden = !artists;
  if (!artists) return;
  initialization ??= showBaseMap().catch(() => {
    document.getElementById('map-status').textContent = 'Map unavailable. Tour dates are listed below.';
    document.getElementById('tour-map').hidden = true;
    return null;
  });
  initialization.then((view) => {
    if (view && currentArtists === artists) showDates(view, artists, format);
  });
}
