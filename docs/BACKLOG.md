# Railmetry / railmetry Backlog

Vetted next-wave analyses and data enrichments parked here so the core site ships cleanly first.
Every item uses official public APIs or bulk downloads only.

## Near-term

1. **Budget-constrained crossing safety capital allocator (HiGHS / OR-Tools MIP)**
   - *Inputs:* Persisted leak-free Stage 4 crossing scores (`mart.crossing_model_scores`), Form 71
     existing protection and nearby-signal fields (`wd_code`, `highwaynear`, `highwaytrafficsignal`,
     `hwytrafficsgnlinterconn`, `highwaytrafficpresignals`), and published **FHWA CMF Clearinghouse**
     Crash Modification Factors + unit cost ranges (flashing lights, standard gates, 4-quad gates,
     traffic-signal preemption/pre-signals).
   - *Formulation:* Multiple-choice knapsack maximizing expected collisions prevented under a total
     budget (and optional state/corridor caps), with CMF/cost sensitivity curves—cleanly separating
     predictive risk from causal treatment effects.

2. **Wayside hot-bearing trend case study (public NTSB East Palestine docket)**
   - *Data:* Public NTSB investigation detector sequence along the route.
   - *Analysis:* Compare fixed single-detector alarm thresholds against within-train relative
     bearing-temperature trending, explicitly analyzing the lead-time vs. false-alarm tradeoff in a
     neutral, operational framing.

3. **Phase 4 — Track failures & physics-based rail temperature (`T_rail`, ΔT)**
   - *Source:* Daily gridded or station weather (PRISM, gridMET, or NOAA GHCN-Daily) for historical
     denominators, plus `api.weather.gov` `skyCover`/`windSpeed` + solar elevation for 1–3 day peak
     rail temperature forecasts by subdivision (disclosing regional target RNT as a proxy).
   - *Hypothesis:* Track-geometry buckles (`T1*`) respond to sharp departures above recent 30-day
     ambient temperatures (rail neutral-temperature mismatch), not just fixed `>= 90°F` thresholds;
     rail breaks (`T2*`) respond to rapid cold drops.
   - *Scope notes:* Solve the subdivision-day denominator with zero-tolerant count models; place
     un-geocoded Form 54 rows by subdivision/milepost where available; guard against multiple-testing
     across weather metrics.

4. **Smartphone track-quality measurement (Amtrak passenger demo)**
   - *Method:* Log 50–100 Hz phone accelerometer + GPS on both directions of a single Amtrak route,
     band-pass filter bogie/geometry frequencies, speed-normalize, snap to `clean.narn_lines`, and
     highlight mileposts with repeatable peaks across outbound and return trips overlaid against
     FRA Form 54 track-geometry history.

5. **Mississippi River levels × grain rail congestion (case study)**
   - *Sources:* USGS Water Services river stage gauges (St. Louis / Memphis / Cairo), USDA AMS
     weekly Grain Transportation Report (carloads + secondary shuttle-car auction spreads), and
     STB EP 724 Midwest terminal dwell.
   - *Framing:* Present as an empirical case study controlling for harvest seasonality—not a
     predictive model, given the modest number of severe low-water seasons.

6. **Sun glare at grade crossings**
   - *Sources:* Existing Form 57 `visibility` (dawn/dusk/day/dark) + `viewobstruction` +
     `weathercondition`, paired with Census TIGER or OSM road azimuths and solar-position geometry.
   - *Control:* Account for rush-hour traffic volume coinciding with sunrise/sunset before
     recommending east-west anti-glare upgrades.

7. **Amtrak host-railroad delays (corridor canary)**
   - *Sources:* Official FRA / BTS quarterly Amtrak Host Railroad Delay Reports + Amtrak GTFS.
   - *Framing:* Label strictly as "Amtrak-attributed delays" and note longstanding Class I/Amtrak
     attribution disputes on the Methods page; quarterly route granularity, not subdivision-level.

8. **Phase 7 — "Ask the Rail Network" investigative RAG**
   - *Sources:* eCFR Title 49 (FRA parts) + **NTSB CAROL** public rail investigation reports and
     probable causes, backed by `pgvector`.
   - *Evaluation:* Build a modest, curated evaluation Q&A set cross-referencing 49 CFR rules with
     NTSB probable-cause findings.

## Cheap enrichments (later)

- **EIA Open Data API v2 (coal / crude-by-rail / ethanol):** Monthly regional context to explain
  structural `"new normal"` shifts in [congestion.qmd](../site/pages/congestion.qmd).
- **NIFC wildfire perimeters:** Visual context layer for Western corridors on the map (not a
  statistical model).
- **Port throughput → inland intermodal dwell:** Simpler monthly BTS/USACE port throughput rather
  than heavy AIS vessel-tracking files.

## Explicitly deferred / out of scope for portfolio

- **Curvature, grade & soils from NARN + DEM + SSURGO:** NARN vertex spacing produces fake curves,
  bare-earth DEMs produce false grades over bridges/tunnels, and washouts are rare. Pilot on a
  single mountain corridor only if needed.
- **Hazmat corridors × water supplies × vulnerable communities:** Drinking-water intake locations
  are largely non-public for security reasons, and community exposure rankings are easily misread.
- **Workforce / train length vs. derailments:** Only 6–7 Class I railroads and no non-accident
  train-length denominator in public FRA data.
- **"Rail islands" (blocked crossings × emergency routing):** Self-reported blocked-crossing
  duplicates, HIFLD availability changes, and adversarial framing.
