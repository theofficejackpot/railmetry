from railkit.sources.base import Loader, LoadResult
from railkit.sources.socrata import SocrataLoader
from railkit.sources.fars import FarsLoader
from railkit.sources.fema import FemaLoader
from railkit.sources.narn import NarnLinesLoader
from railkit.sources.nws import NwsForecastLoader
from railkit.sources.stb import StbEp724Loader
from railkit.sources.stb_filings import StbFilingsLoader

REGISTRY: dict[str, Loader] = {
    l.name: l
    for l in (
        SocrataLoader(
            name="fra_accidents", dataset_id="85tf-25kj",
            raw_table="raw.fra_accidents", clean_view="clean.fra_accidents",
            required_fields={"reportkey", "date", "reportingrailroadcode"},
            page_size=50_000,
        ),
        SocrataLoader(
            name="fra_crossing_incidents", dataset_id="7wn6-i5b9",
            raw_table="raw.fra_crossing_incidents", clean_view="clean.fra_crossing_incidents",
            required_fields={"reportkey", "gradecrossingid", "date"},
            page_size=50_000,
        ),
        SocrataLoader(
            name="fra_crossing_inventory", dataset_id="m2f8-22s6",
            raw_table="raw.fra_crossing_inventory", clean_view="clean.fra_crossing_inventory",
            required_fields={"crossingid", "crossingclosed"},
            page_size=50_000,
            select=["crossingid", "crossingclosed", "railroadcode", "statename", "countyname",
                    "latitude", "longitude", "totaldaylightthrutrains", "totalnighttimethrutrains",
                    "totalswitchingtrains", "movementsperday", "annualaveragedailytrafficcount",
                    "annualaveragedailytrafficyear", "signsorsignals", "gateconfiguration",
                    "revisiondate"],
        ),
        StbEp724Loader(),
        StbFilingsLoader(),
        FemaLoader(),
        FarsLoader(),
        NarnLinesLoader(),
        NwsForecastLoader(),
    )
}

# Sources refreshed by `railkit refresh` with no --source flag.
# The forecast needs the subdivisions built from other sources, so `refresh` runs it afterwards.
DEFAULT = [n for n in REGISTRY if n != "nws_forecast"]
