// Interactive map on the home page.
// Global data contracts emitted by site/index.qmd into site/map-data.js:
/**
 * @typedef {{o:string, s:string, lo:number, hi:number, t:(number|null), m:number, n:number, c:number, h:number, g:number[][][]}} WatchSubdivision
 *   o=owner, s=subdivision, lo/hi=7-day min/max °F, t=typical trains/day, m=miles, n/c/h=track accidents (all/cold/hot), g=polylines [[[lon,lat],...],...]
 * @typedef {{r:string, n:string, lat:number, lon:number, h:number, b:number, p:number}} TerminalYard
 *   r=railroad, n=name, h=current dwell hrs, b=52-wk median hrs, p=percent above normal
 * @typedef {{lat:number, lon:number, n:number}} CrossingCluster
 */
(function () {
  const renderer = L.canvas({padding: 0.5});
  const map = L.map("watch-map", {preferCanvas: true, renderer, zoomSnap: 0.25});
  map.fitBounds([[25, -124], [49, -67]]);   // the lower 48 states at any screen width
  // State outlines are drawn from the page itself, so the map works without a tile service.
  STATES.forEach(p => L.polyline(p.map(c => [c[1], c[0]]), {color: "#999", weight: 0.7, interactive: false, renderer}).addTo(map));

  // Precompute subdivision bounding boxes + polyline layers once at load time.
  const bboxes = new Array(WATCH.length);
  const layers = WATCH.map((f, idx) => {
    let minLon = Infinity, maxLon = -Infinity, minLat = Infinity, maxLat = -Infinity;
    const latlngs = f.g.map(part => part.map(c => {
      if (c[0] < minLon) minLon = c[0];
      if (c[0] > maxLon) maxLon = c[0];
      if (c[1] < minLat) minLat = c[1];
      if (c[1] > maxLat) maxLat = c[1];
      return [c[1], c[0]];
    }));
    bboxes[idx] = [minLon, maxLon, minLat, maxLat];
    const line = L.polyline(latlngs, {renderer});
    line.bindPopup(`<b>${f.o} ${f.s}</b><br>Forecast ${f.lo}°F to ${f.hi}°F<br>` +
      `${f.t === null ? "Train count unknown" : "About " + Math.round(f.t) + " trains a day"}; ${f.m} route miles<br>` +
      `Track-caused accidents since 2012: ${f.n} (${f.c} below 20°F, ${f.h} at 90°F+)`);
    return line;
  });

  const group = L.layerGroup().addTo(map);
  const termGroup = L.layerGroup().addTo(map);
  const crossGroup = L.layerGroup().addTo(map);
  CROSS.forEach(x => L.circleMarker([x.lat, x.lon], {
      radius: Math.max(4, Math.min(16, 2.2 * Math.sqrt(x.n))),
      color: "#6a3d9a", weight: 1, fillOpacity: 0.45, renderer
    })
    .bindPopup(`<b>Modeled top-1% crossing density</b><br>${x.n} ${x.n === 1 ? "crossing" : "crossings"} in this 1.5° region<br>` +
               `Aggregate regional count only; no individual crossings named.`)
    .addTo(crossGroup));

  const $ = id => document.getElementById(id);

  // Precompute static terminal-to-subdivision adjacency within 50 miles ONCE at load time
  // (eliminates millions of Math.hypot calls on every slider tick).
  const LIMIT_MI = 50;
  const LIMIT_SQ = LIMIT_MI * LIMIT_MI;
  const near = (t, f, kx) => f.g.some(part => part.some(c => {
    const dx = (c[0] - t.lon) * kx;
    const dy = (c[1] - t.lat) * 69;
    return dx * dx + dy * dy <= LIMIT_SQ;
  }));
  const termNearby = TERMS.map(t => {
    const kx = 69.17 * Math.cos(t.lat * Math.PI / 180);
    const dLon = LIMIT_MI / Math.max(kx, 1);
    const dLat = LIMIT_MI / 69;
    const out = [];
    for (let i = 0; i < WATCH.length; i++) {
      const b = bboxes[i];
      if (t.lon + dLon < b[0] || t.lon - dLon > b[1] || t.lat + dLat < b[2] || t.lat - dLat > b[3]) continue;
      if (near(t, WATCH[i], kx)) out.push(i);
    }
    return out;
  });
  const termMarkers = TERMS.map(t => L.circleMarker([t.lat, t.lon], {renderer}).bindPopup(""));
  const isFlagged = new Uint8Array(WATCH.length);
  const layerShown = new Uint8Array(WATCH.length);
  const termShown = new Uint8Array(TERMS.length);

  function draw() {
    const cold = +$("cold").value, heat = +$("heat").value, min = +$("trains").value, rr = $("rr").value;
    const showWx = $("show-wx").checked;
    const showTerms = $("show-terms").checked;
    const showCross = $("show-cross").checked;
    $("vcold").textContent = cold; $("vheat").textContent = heat; $("vtrains").textContent = min;

    isFlagged.fill(0);
    const flagged = [], plain = [];
    for (let i = 0; i < WATCH.length; i++) {
      const f = WATCH[i];
      const keep = (!rr || f.o === rr) && !(min > 0 && !(f.t >= min));
      if (!keep) {
        if (layerShown[i]) { group.removeLayer(layers[i]); layerShown[i] = 0; }
        continue;
      }
      const isCold = f.lo !== null && f.lo < cold, isHeat = f.hi !== null && f.hi >= heat;
      const onWatch = isHeat || isCold;
      if (onWatch) {
        isFlagged[i] = 1;
        flagged.push(i);
      } else {
        plain.push(i);
      }
      if (showWx) {
        const color = isHeat ? "#b2182b" : isCold ? "#2166ac" : "#bbb";
        layers[i].setStyle({color, weight: 1 + Math.min(5, (f.t || 0) / 10), opacity: onWatch ? 0.9 : 0.6});
        if (!layerShown[i]) { group.addLayer(layers[i]); layerShown[i] = 1; }
      } else if (layerShown[i]) {
        group.removeLayer(layers[i]);
        layerShown[i] = 0;
      }
    }
    if (showWx) {
      for (let k = 0; k < flagged.length; k++) layers[flagged[k]].bringToFront();
    }
    if (showCross) { crossGroup.addTo(map); crossGroup.eachLayer(l => l.bringToFront()); }
    else crossGroup.remove();

    const over = +$("over").value;
    $("vover").textContent = over;
    const congested = [];
    for (let ti = 0; ti < TERMS.length; ti++) {
      const t = TERMS[ti];
      if (rr && t.r !== rr) {
        if (termShown[ti]) { termGroup.removeLayer(termMarkers[ti]); termShown[ti] = 0; }
        continue;
      }
      const bad = t.p >= over;
      const nearby = termNearby[ti];
      let watch = 0;
      for (let k = 0; k < nearby.length; k++) watch += isFlagged[nearby[k]];
      if (bad) congested.push({...t, watch});
      if (!showTerms) {
        if (termShown[ti]) { termGroup.removeLayer(termMarkers[ti]); termShown[ti] = 0; }
        continue;
      }
      const mk = termMarkers[ti];
      mk.setStyle(bad
        ? {radius: 6 + Math.min(14, t.p / 5), color: "#a35200", weight: 2, fillColor: "#e08214", fillOpacity: 0.8}
        : {radius: 4, color: "#777", weight: 1, fillColor: "#fff", fillOpacity: 0.9});
      mk.setRadius(bad ? 6 + Math.min(14, t.p / 5) : 4);
      mk.setPopupContent(`<b>${t.r} ${t.n}</b><br>Average wait ${t.h} h, normally ${t.b} h (${t.p >= 0 ? "+" : ""}${t.p}%)<br>` +
                         `${watch} rail lines on weather watch within 50 miles`);
      if (!termShown[ti]) { termGroup.addLayer(mk); termShown[ti] = 1; }
    }
    if (showTerms) termGroup.eachLayer(l => l.bringToFront());
    congested.sort((a, b) => b.p - a.p);
    $("term-table").innerHTML = congested.length === 0 ? "<tr><td>No yard is that far above normal.</td></tr>" :
      "<tr><th>Railroad</th><th>Yard</th><th>Wait (hours)</th><th>Normal</th><th>Above normal</th><th>Rail lines on watch within 50 miles</th></tr>" +
      congested.map(t => `<tr><td>${t.r}</td><td>${t.n}</td><td>${t.h}</td><td>${t.b}</td><td>${t.p}%</td><td>${t.watch}</td></tr>`).join("");
    const rows = flagged.map(i => WATCH[i]).sort((a, b) => (b.t || 0) - (a.t || 0));
    const miles = rows.reduce((s, f) => s + f.m, 0);
    $("watch-summary").textContent = `${rows.length} rail lines on watch (${miles.toLocaleString()} route miles) out of ${flagged.length + plain.length} shown.`;
    $("watch-table").innerHTML = "<tr><th>Railroad</th><th>Rail line</th><th>Forecast low / high</th><th>Trains a day</th><th>Past track-caused accidents</th></tr>" +
      rows.slice(0, 15).map(f => `<tr><td>${f.o}</td><td>${f.s}</td><td>${f.lo}° / ${f.hi}°</td><td>${f.t === null ? "?" : Math.round(f.t)}</td><td>${f.n}</td></tr>`).join("");
  }

  let rafPending = false;
  const scheduleDraw = () => {
    if (rafPending) return;
    rafPending = true;
    requestAnimationFrame(() => { rafPending = false; draw(); });
  };
  ["cold", "heat", "trains", "rr", "over", "show-wx", "show-terms", "show-cross"].forEach(id => $(id).addEventListener("input", scheduleDraw));
  draw();
})();
