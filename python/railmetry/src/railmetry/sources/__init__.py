"""Registry of official federal rail data loaders."""
from railmetry.sources.base import Loader, LoadResult
from railmetry.sources.socrata import SocrataLoader
from railmetry.sources.fars import FarsLoader
from railmetry.sources.fema import FemaLoader
from railmetry.sources.narn import NarnLinesLoader
from railmetry.sources.nws import NwsForecastLoader
from railmetry.sources.stb import StbEp724Loader
from railmetry.sources.stb_filings import StbFilingsLoader

# Slim column lists matching clean.* views (logged to refresh_log.detail for provenance).
ACCIDENTS_SELECT = [
    "reportkey", "incidentkey", "date", "year",
    "reportingrailroadcode", "reportingrailroadname", "maintenancerailroadcode", "subdivision",
    "stateabbr", "countycode", "countyname", "latitude", "longitude",
    "accidenttype", "accident_type_code", "primaryaccidentcausecode", "primaryaccidentcause",
    "weathercondition", "temperature", "trainspeed", "totaldamagecost",
    "hazmatcars", "hazmatcarsdamaged", "hazmatreleasedcars",
    "totalkilledform54", "totalinjuredform54", "gxid",
]

CROSSING_INCIDENTS_SELECT = [
    "reportkey", "gradecrossingid", "date", "time",
    "statecode", "countycode", "cityname", "highwayuser",
    "trainspeed", "crossinguserskilled", "crossingusersinjured",
]

# Slim Form 71 column list shared by current (m2f8-22s6) and historical (vhwz-raag) inventory.
# Exact list is logged to public.refresh_log.detail on each load for provenance.
CROSSING_SELECT = [
    "crossingid", "revisiondate", "reportstatus", "reasoncode", "reasondescription",
    "reporttype", "reportingagencytype",
    "crossingclosed", "crossingtype", "crossingposition",
    "railroadcode", "statename", "countyname", "latitude", "longitude",
    "totaldaylightthrutrains", "totalnighttimethrutrains", "totalswitchingtrains",
    "movementsperday", "trainsperyear",
    "annualaveragedailytrafficcount", "annualaveragedailytrafficyear",
    "wdcode", "signsorsignals", "gateconfiguration", "installationdateactivewa",
    "whistleban", "crossingilluminated", "channeldevicemedian",
    "maximumtimetablespeed", "numberofmaintracks", "smallestcrossingangle",
    "trafficlane", "highwaynear", "highwayspeedlimit", "developmenttype", "highwaypaved",
]

# Partition vhwz-raag (5M+ rows) by crossingid prefix so Socrata uses its index and never hits
# slow deep-$offset scans. Every revision of a given crossingid lands in one shard in :id order.
_CROSSING_SHARDS = (
    ["crossingid IS NULL OR crossingid < '00'"]
    + [f"crossingid >= '{i:02d}' AND crossingid < '{i + 5:02d}'" for i in range(0, 95, 5)]
    + ["crossingid >= '95'"]
)

REGISTRY: dict[str, Loader] = {
    l.name: l
    for l in (
        SocrataLoader(
            name="fra_accidents", dataset_id="85tf-25kj",
            raw_table="raw.fra_accidents", clean_view="clean.fra_accidents",
            required_fields={"reportkey", "date", "reportingrailroadcode"},
            page_size=50_000,
            select=ACCIDENTS_SELECT,
        ),
        SocrataLoader(
            name="fra_crossing_incidents", dataset_id="7wn6-i5b9",
            raw_table="raw.fra_crossing_incidents", clean_view="clean.fra_crossing_incidents",
            required_fields={"reportkey", "gradecrossingid", "date"},
            page_size=50_000,
            select=CROSSING_INCIDENTS_SELECT,
        ),
        SocrataLoader(
            name="fra_crossing_inventory", dataset_id="m2f8-22s6",
            raw_table="raw.fra_crossing_inventory", clean_view="clean.fra_crossing_inventory",
            required_fields={"crossingid", "crossingclosed"},
            page_size=50_000,
            select=CROSSING_SELECT,
        ),
        SocrataLoader(
            name="fra_crossing_history", dataset_id="vhwz-raag",
            raw_table="raw.fra_crossing_history", clean_view="clean.fra_crossing_history",
            required_fields={"crossingid", "revisiondate"},
            page_size=50_000,
            select=CROSSING_SELECT,
            shards=_CROSSING_SHARDS,
        ),
        StbEp724Loader(),
        StbFilingsLoader(),
        FemaLoader(),
        FarsLoader(),
        NarnLinesLoader(),
        NwsForecastLoader(),
    )
}

# Sources refreshed by `railmetry refresh` with no --source flag.
# nws_forecast needs subdivisions built first; fra_crossing_history is 5M+ historical rows and
# refreshed on demand via `--source fra_crossing_history`.
DEFAULT = [n for n in REGISTRY if n not in {"nws_forecast", "fra_crossing_history"}]
