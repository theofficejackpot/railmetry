// Interactive map on the home page. WATCH, TERMS, STATES and CROSS come from map-data.js.
(function () {
  const map = L.map("watch-map", {preferCanvas: true, zoomSnap: 0.25});
  map.fitBounds([[25, -124], [49, -67]]);   // the lower 48 states at any screen width
  // State outlines are drawn from the page itself, so the map works without a tile service.
  STATES.forEach(p => L.polyline(p.map(c => [c[1], c[0]]), {color: "#999", weight: 0.7, interactive: false}).addTo(map));
  const layers = WATCH.map(f => {
    const line = L.polyline(f.g.map(part => part.map(c => [c[1], c[0]])));
    line.bindPopup(`<b>${f.o} ${f.s}</b><br>Forecast ${f.lo}°F to ${f.hi}°F<br>` +
      `${f.t === null ? "Train count unknown" : "About " + Math.round(f.t) + " trains a day"}; ${f.m} route miles<br>` +
      `Track-caused accidents since 2012: ${f.n} (${f.c} below 20°F, ${f.h} at 90°F+)`);
    return line;
  });
  const group = L.layerGroup().addTo(map);
  const termGroup = L.layerGroup().addTo(map);
  const crossGroup = L.layerGroup().addTo(map);
  CROSS.forEach(x => L.circleMarker([x.lat, x.lon], {radius: Math.max(4, Math.min(16, 2.2 * Math.sqrt(x.n))), color: "#6a3d9a", weight: 1, fillOpacity: 0.45})
    .bindPopup(`<b>Modeled top-1% crossing density</b><br>${x.n} ${x.n === 1 ? "crossing" : "crossings"} in this 1.5° region<br>` +
               `Aggregate regional count only; no individual crossings named.`)
    .addTo(crossGroup));
  const $ = id => document.getElementById(id);
  // Miles from a terminal to the nearest drawn point of a subdivision (flat-earth, adequate at 50 miles).
  const near = (t, f, limit) => f.g.some(part => part.some(c =>
    Math.hypot((c[0] - t.lon) * 69.17 * Math.cos(t.lat * Math.PI / 180), (c[1] - t.lat) * 69) <= limit));
  function draw() {
    const cold = +$("cold").value, heat = +$("heat").value, min = +$("trains").value, rr = $("rr").value;
    $("vcold").textContent = cold; $("vheat").textContent = heat; $("vtrains").textContent = min;
    group.clearLayers();
    const flagged = [], plain = [];
    WATCH.forEach((f, i) => {
      if (rr && f.o !== rr) return;
      if (min > 0 && !(f.t >= min)) return;
      const isCold = f.lo < cold, isHeat = f.hi >= heat;
      const color = isHeat ? "#b2182b" : isCold ? "#2166ac" : "#bbb";
      layers[i].setStyle({color, weight: 1 + Math.min(5, (f.t || 0) / 10), opacity: isHeat || isCold ? 0.9 : 0.6});
      (isHeat || isCold ? flagged : plain).push(i);
    });
    if ($("show-wx").checked) plain.concat(flagged).forEach(i => group.addLayer(layers[i]));
    if ($("show-cross").checked) { crossGroup.addTo(map); crossGroup.eachLayer(l => l.bringToFront()); }
    else crossGroup.remove();
    const over = +$("over").value;
    $("vover").textContent = over;
    termGroup.clearLayers();
    const congested = [];
    TERMS.filter(t => !rr || t.r === rr).forEach(t => {
      const bad = t.p >= over;
      const watch = flagged.filter(i => near(t, WATCH[i], 50)).length;
      if (bad) congested.push({...t, watch});
      if (!$("show-terms").checked) return;
      L.circleMarker([t.lat, t.lon], bad
          ? {radius: 6 + Math.min(14, t.p / 5), color: "#a35200", weight: 2, fillColor: "#e08214", fillOpacity: 0.8}
          : {radius: 4, color: "#777", weight: 1, fillColor: "#fff", fillOpacity: 0.9})
        .bindPopup(`<b>${t.r} ${t.n}</b><br>Average wait ${t.h} h, normally ${t.b} h (${t.p >= 0 ? "+" : ""}${t.p}%)<br>` +
                   `${watch} rail lines on weather watch within 50 miles`)
        .addTo(termGroup);
    });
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
  ["cold", "heat", "trains", "rr", "over", "show-wx", "show-terms", "show-cross"].forEach(id => $(id).addEventListener("input", draw));
  draw();
})();
