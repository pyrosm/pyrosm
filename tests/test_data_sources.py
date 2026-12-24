"""Offline coverage of the Geofabrik / BBBike data-source accessors (#272).

These walk the static source tables shipped with the package (no network I/O)
and assert every region/city resolves to a real ``*.osm.pbf`` URL, exercising the
per-region ``__getattr__`` / ``__call__`` accessors on every source class.
"""

import pytest
from pyrosm.data import sources, available, search_source

CONTINENTS = [
    "africa",
    "antarctica",
    "asia",
    "australia_oceania",
    "europe",
    "north_america",
    "south_america",
    "central_america",
]


def test_available_top_level_keys():
    assert set(available.keys()) >= {"test_data", "regions", "subregions", "cities"}


def _walk_source(node):
    """Resolve a source node recursively: a leaf dict must carry a ``*.osm.pbf``
    URL; a group object (with ``.available``) is walked member by member. Returns
    the number of leaf records seen. Exercises every ``__getattr__`` / ``__call__``."""
    if isinstance(node, dict):
        assert node["url"].endswith(".osm.pbf")
        return 1
    avail = getattr(node, "available", None)
    if callable(node):  # exercise __call__ where defined
        node()
    count = 0
    members = avail if isinstance(avail, (list, dict)) else []
    for name in members:
        count += _walk_source(getattr(node, name))  # __getattr__
    return count


@pytest.mark.parametrize("continent", CONTINENTS)
def test_continent_region_sources_resolve(continent):
    group = getattr(sources, continent)
    assert isinstance(group.available, list) and len(group.available) > 0
    assert _walk_source(group) > 0


def test_subregion_sources_resolve():
    groups = sources.subregions.available
    assert isinstance(groups, dict) and len(groups) > 0
    assert _walk_source(sources.subregions) > 0


def test_catalogue_matches_geofabrik_index():
    """Every extract in the vendored Geofabrik index can be downloaded by name, and
    the catalogue lists no Geofabrik URL that the index lacks."""
    from pyrosm.data import _find_sources
    from pyrosm.data.geofabrik_index import _load_index

    def path(url):
        return url.split("download.geofabrik.de/")[-1]

    named = [
        record for name in sources._all_sources for _, record in _find_sources(name)
    ]
    countries = [
        getattr(sources.subregions, name).country
        for name in sources.subregions.available
    ]
    index = {path(url) for url in _load_index()["pbf"]}
    assert sorted(index - {path(record["url"]) for record in named}) == []
    listed = {
        path(record["url"])
        for record in named + countries
        if "download.geofabrik.de/" in record["url"]
    }
    assert sorted(listed - index) == []


def test_city_sources_resolve():
    cities = sources.cities.available
    assert isinstance(cities, list) and len(cities) > 0
    if callable(sources.cities):
        assert sources.cities() == cities
    for city in cities:
        rec = getattr(sources.cities, city)
        assert rec["url"].endswith(".osm.pbf")


@pytest.mark.parametrize(
    "name,fragment",
    [
        ("helsinki", "Helsinki"),
        ("algeria", "algeria-latest.osm.pbf"),
        ("alsace", "france/alsace/alsace-latest.osm.pbf"),
        ("new_york", "us/new-york/new-york-latest.osm.pbf"),
        ("anhui", "asia/china/anhui/anhui-latest.osm.pbf"),
        ("kivalliq", "canada/nunavut/kivalliq/kivalliq-latest.osm.pbf"),
        ("china/beijing", "asia/china/beijing/beijing-latest.osm.pbf"),
        ("cities/beijing", "bbbike/Beijing/Beijing.osm.pbf"),
    ],
)
def test_search_source_resolves_known_names(name, fragment):
    rec = search_source(name)
    assert isinstance(rec, dict)
    assert rec["url"].endswith(".osm.pbf")
    assert fragment.lower() in rec["url"].lower()


def test_available_names_have_no_hyphens():
    names = [name for group in available["regions"].values() for name in group]
    for group in available["subregions"].values():
        names += group
    assert [name for name in names if "-" in name] == []


@pytest.mark.parametrize(
    "region,name",
    [
        ("asia", "east_timor"),
        ("australia_oceania", "ile_de_clipperton"),
        ("australia_oceania", "pitcairn_islands"),
        ("australia_oceania", "polynesie_francaise"),
        ("australia_oceania", "wallis_et_futuna"),
        ("central_america", "costa_rica"),
        ("central_america", "el_salvador"),
    ],
)
def test_names_that_had_hyphens_resolve_in_every_spelling(region, name):
    # These names were listed with hyphens, so the old names keep working.
    from pyrosm.data import _resolve_dataset

    old = name.replace("_", "-")
    record = getattr(sources, region).__dict__[name]
    assert record["name"] == old + "-latest.osm.pbf"
    assert record["url"].endswith(f"/{old}/{old}-latest.osm.pbf")
    for spelling in (name, old, name.replace("_", " ")):
        assert _resolve_dataset(spelling) == ("source", record)
        assert search_source(f"{region}/{spelling}") == record
    for spelling in (name, old):
        assert search_source(spelling) == record
        assert getattr(getattr(sources, region), spelling) == record


def test_spain_region_attribute_access_uses_ascii_names():
    rec = sources.europe.spain.pais_vasco
    assert rec["url"].endswith("pais-vasco-latest.osm.pbf")


def test_search_source_unknown_name_raises():
    with pytest.raises((ValueError, KeyError)):
        search_source("not_a_real_place_xyz")


@pytest.mark.parametrize("continent", CONTINENTS)
def test_continent_whole_extract_resolves(continent):
    # The continent name itself resolves to the whole-continent Geofabrik extract
    # (e.g. 'south_america' -> south-america-latest.osm.pbf), so get_data(continent)
    # downloads the entire continent rather than raising. The name is also reachable
    # through get_data's resolution (present in the source index).
    from pyrosm.data import sources as _sources

    rec = search_source(continent)
    assert isinstance(rec, dict)
    assert rec["url"].endswith(continent.replace("_", "-") + "-latest.osm.pbf")
    assert continent in _sources._all_sources
