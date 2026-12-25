import contextlib
import importlib.util
import logging
import math
import warnings
from pathlib import Path

import pandas as pd
from pyrosm._log import log_event, logged, timed
from pyrosm.config import Conf
from pyrosm.config.osm_filters import (
    CUSTOM_NETWORK_TYPE,
    filter_for_read,
    get_osm_filter,
    network_type_of_read,
    with_shared_paths,
)
from pyrosm.filter_compiler import CompiledFilter, compile_custom_filter
from pyrosm.pbfreader import parse_osm_data
from pyrosm.frames import create_nodes_gdf
from pyrosm.utils import (
    custom_read_columns,
    feature_columns,
    keys_as_filter,
    read_tag_columns,
    validate_custom_filter,
    validate_osm_keys,
    validate_tags_as_columns,
    validate_bool,
    validate_booleans,
    validate_boundary_type,
    validate_bounding_box,
    validate_input_file,
    validate_graph_type,
    validate_engine,
    validate_workers,
    records_read,
    get_bounding_box,
    get_unix_time,
    warn_about_timestamp_not_set,
    warn_empty_result,
    _stacklevel_outside_pyrosm,
)
from pyrosm.utils.download import get_file_size
from pyrosm.utils.progress import (
    BUILDING_EDGES,
    BUILDING_RELATIONS,
    BUILDING_WAYS,
    COLLECTING,
    COMPLETING_RELATIONS,
    COMPLETING_WAYS,
    DECODING,
    SELECTING_VERSIONS,
    WALKING_AREAS,
    Steps,
    read_steps,
    start_step,
    stepping,
    validate_progress,
)
from shapely.geometry import (
    Polygon,
    MultiPolygon,
    LineString,
    LinearRing,
    MultiLineString,
)
from pyrosm.boundary import get_boundary_data
from pyrosm.layers import get_layer_data, without_building_parts
from pyrosm.indoor import (
    ENTRANCE_FILTER,
    INDOOR_AREA_FILTER,
    INDOOR_ELEMENT_FILTER,
    INDOOR_ELEMENT_TAGS,
    LIFT_AREA_FILTER,
    PLATFORM_FILTER,
    WALL_FILTER,
    border_entrances,
    without_clashing_copies,
    without_member_nodes,
    check_escalator_slope,
    check_indoor_read,
    concat_with_tag_columns,
    indoor_areas,
    is_indoor_element,
    join_lift_areas,
    split_lifts,
    stair_areas_with_ways,
    with_area_climb_verticals,
    with_indoor_crossings,
    with_indoor_columns,
    with_climb_lengths,
    with_platform_filter,
    with_platforms,
    without_levelless_lines,
    without_lift_area_ways,
    without_lines_between_levels,
)
from pyrosm.networks import get_network_data
from pyrosm.pois import get_poi_data
from pyrosm.user_defined import get_user_defined_data
from pyrosm.graphs import (
    add_empty_direction_column,
    follows_drawn_direction,
    graph_tags,
    record_network_type,
    step_shares,
    to_networkx,
    to_igraph,
    to_pandana,
    to_pandarm,
)

# Aliased so the module does not collide with the ``engine`` constructor
# parameter / ``self.engine`` attribute of the same name.
from pyrosm import engine as engine_backend
from pyrosm.engine.pool import GRAPH_SHARES, NETWORK_NODES_SHARES
from pyrosm.engine.readers import (
    _boundary_filter,
    _boundary_keys,
    _network_filter_type,
    _network_spec,
    _poi_filter,
    _require_layer_key,
    graph_network,
)

logger = logging.getLogger(__name__)

# The shares of the steps of an in-memory read, relative to decoding the file, from the
# times of reads of Paris (242 MB) and of the Helsinki history sample.
_PARSE_SHARES = {
    DECODING: 1.0,
    SELECTING_VERSIONS: 0.1,
    COMPLETING_RELATIONS: 1.0,
    COMPLETING_WAYS: 1.0,
}
_LAYER_SHARES = {COLLECTING: 1.0, BUILDING_WAYS: 1.4, BUILDING_RELATIONS: 0.8}
_NETWORK_SHARES = {COLLECTING: 0.35, BUILDING_EDGES: 0.12}
_NETWORK_NODES_SHARES = {COLLECTING: 0.35, BUILDING_EDGES: 0.3}
# The seconds of the reads of Paris that the shares of an out-of-core graph read and of
# an out-of-core network read with nodes stand for, and of decoding Paris in memory (the
# unit of the in-memory shares): get_graph weighs its read against the graph steps,
# whose shares are in seconds too.
_GRAPH_READ_SECONDS = 2.25
_NETWORK_NODES_READ_SECONDS = 4.2
_DECODING_SECONDS = 3.5


def _network_read_filter(args):
    """The filter a ``get_network`` call selects its ways by (see
    :func:`pyrosm.utils.records_read`): its ``custom_filter`` when that keeps, otherwise
    the ways with a ``highway`` tag; with ``indoor_elements``, also the platforms."""
    custom_filter, filter_type = _network_filter_type(
        args["custom_filter"], args["filter_type"]
    )
    read_filter = custom_filter if filter_type == "keep" else {"highway": [True]}
    if args.get("indoor_elements") and isinstance(read_filter, dict):
        read_filter = with_platform_filter(read_filter)
    return read_filter


def _warn_no_edges(custom_filter):
    """Warn that a network read found no edges, naming the filter when ``custom_filter``
    was given."""
    warn_empty_result("network" if custom_filter is None else "custom_network")


def _indoor_elements_read_filter(args):
    """The filter a ``get_indoor_elements`` call selects its elements by (see
    :func:`pyrosm.utils.records_read`): the tags of
    :data:`pyrosm.indoor.INDOOR_ELEMENT_TAGS` and, with ``walking_areas``, the
    ``highway`` tag of the walking areas."""
    selected_by = list(INDOOR_ELEMENT_TAGS)
    if args["walking_areas"]:
        selected_by.append('["highway"]')
    return compile_custom_filter(selected_by)


def _custom_read_filter(args):
    """The filter a ``get_data_by_custom_criteria`` call selects its elements by (see
    :func:`pyrosm.utils.records_read`): its ``custom_filter`` with ``filter_type="keep"``,
    or the keys of ``osm_keys_to_keep`` alone (see :func:`pyrosm.utils.keys_as_filter`);
    ``None`` for an exclude filter or a read of every element."""
    custom_filter, filter_type = keys_as_filter(
        args["custom_filter"], args["osm_keys_to_keep"], args["filter_type"]
    )
    if custom_filter is None or filter_type.lower() != "keep":
        return None
    return validate_custom_filter(custom_filter)


class OSM:
    """
    OpenStreetMap PBF reader object.

    Parameters
    ----------

    filepath : str
        Filepath to input OSM dataset (``*.osm.pbf``)

    bounding_box : list | tuple | numpy.ndarray | shapely geometry | GeoDataFrame | GeoSeries
        Filtering OSM data spatially is allowed by passing a bounding box in lon/lat:
        four numbers `[minx, miny, maxx, maxy]` (a list, tuple or array, such as a
        GeoDataFrame's `total_bounds`), a Shapely Polygon/MultiPolygon or closed
        LineString/LinearRing, or a GeoDataFrame/GeoSeries (its geometries together,
        reprojected to lon/lat). Every function that takes a bounding box takes these.

    keep_metadata : bool (default: True)
        Whether to keep the OSM element metadata columns (`timestamp`,
        `version`, `changeset`) in the returned GeoDataFrames. Set to `False`
        to drop them and reduce memory use when the metadata is not needed;
        the per-node metadata is then also skipped while parsing, which lowers
        peak memory on node-heavy files. History (`.osh.pbf`) parsing keeps the
        metadata it requires regardless of this flag.

    complete_relations : bool (default: False)
        When reading with a `bounding_box`, a relation (e.g. a multipolygon or
        boundary) is normally assembled from only the member ways that fall
        inside the box, so a relation straddling the edge of the box comes out
        with a partial geometry. Set this to `True` to fetch each such relation's
        full member set (member ways and their nodes, even outside the box) so
        the geometry is complete. This adds two extra streaming passes over the
        file (only when a relation actually has missing members), so it is
        opt-in. It has no effect on a whole-file read (no `bounding_box`), which
        already holds every member. Only member ways are completed; relations
        whose members are themselves relations (super-relations) are not.

    engine : str (default: 'out_of_core')
        Which reader backend to use. `'out_of_core'` (the default) decodes the file
        in a single streaming pass with bounded peak memory, spilling intermediate
        data to disk, and caches each read's result in the temporary folder, so an
        identical read returns it without decoding the file again
        (`OSM.clear_cache()` removes the cached results). `'in_memory'` parses the
        whole file into memory once and serves every read of the `OSM` object from
        it.

        The out-of-core backend chooses by the file's size how many threads decode
        it (`workers="auto"`, the default; see below). A parallel read runs on
        threads and needs no `if __name__ == "__main__":` guard. With the
        environment variable `PYROSM_DECODE_BACKEND=processes` (deprecated: it warns,
        and it will be removed in a future release) it runs on one core by default
        and in worker processes for `workers="auto"` or `workers=N`; those start with
        `spawn` on macOS and Windows, which re-imports the program's entry point, so
        a parallel read then must run under the guard::

            if __name__ == "__main__":
                osm = OSM(fp, engine="out_of_core", workers="auto")
                buildings = osm.get_buildings()

        Without the guard such a read still completes -- it falls back to a single
        process and warns -- but it is not parallel.

        History reads -- an `.osh.pbf` file, or any feature call with a
        `timestamp` -- choose the latest version of each element at/before the
        timestamp from all its versions, with either engine; the out-of-core engine
        caches them as its other reads, by that time. `write_pbf` reads the file in
        memory with either engine.

    keep_node_info : bool (default: False)
        Whether to keep the `nodes` column -- the ordered member node ids of each
        way -- in the returned GeoDataFrames. It is dropped by default because a
        list-valued column cannot be written to most file formats. Set to `True`
        to reshape ways with `write_pbf(..., apply_geometry=True)`, which takes a
        way's topology from this column.

    workers : int | str (default: None)
        Number of threads the `'out_of_core'` engine uses to decode the file, and
        to work out the lines across areas of `get_network(..., walking_areas=True)`
        and `indoor_elements=True`. By
        default (`None`, as `"auto"`) pyrosm chooses the count: a single core for
        files below about 20 MB; for larger files the CPU cores this process may use
        less two, at most 4 below about 70 MB and at most one per data blob. Pass
        `workers=N` for an explicit count, e.g. `workers=1` for one core (a count
        above the cores this process may use is reduced to that count, with a
        warning). With `PYROSM_DECODE_BACKEND=processes` they are worker processes,
        one by default and at most eight with `"auto"`, and a parallel read needs the
        `if __name__ == "__main__":` guard on macOS/Windows. Has no effect on the
        `'in_memory'` engine.

    progress : bool | callable | None (default: None)
        `None` follows `pyrosm.enable_logging(progress=...)`, which is `True`
        unless set. `True` shows a bar on stderr while the file is read, once the read
        has run 2 seconds, from 0 to 100 % over the whole read with its current step in
        the label (e.g. "Reading Paris.osm.pbf: building the geometries"), and clears it
        when the read finishes; in Jupyter it is a widget when ipywidgets is installed
        (`pip install "pyrosm[notebook]"`). Without a terminal, a read that took 2
        seconds or more prints one line with the time it took instead. `False` shows
        nothing. A callable is called as `progress(done, 100)` with the percentage of
        the read done, from 0 to 100 and never back.
    """

    allowed_bbox_types = [
        Polygon,
        MultiPolygon,
        MultiLineString,
        LineString,
        LinearRing,
    ]

    def __init__(
        self,
        filepath,
        bounding_box=None,
        keep_metadata=True,
        complete_relations=False,
        keep_node_info=False,
        engine="out_of_core",
        workers=None,
        progress=None,
    ):
        # Check input file
        self.filepath = validate_input_file(filepath)

        if not isinstance(keep_metadata, bool):
            raise ValueError("'keep_metadata' should be a boolean.")
        self.keep_metadata = keep_metadata

        if not isinstance(complete_relations, bool):
            raise ValueError("'complete_relations' should be a boolean.")
        self.complete_relations = complete_relations

        if not isinstance(keep_node_info, bool):
            raise ValueError("'keep_node_info' should be a boolean.")

        self.engine = validate_engine(engine)
        self.workers = validate_workers(workers)
        validate_progress(progress)
        self.progress = progress

        # Check if file contains history
        self._osh_file = False
        if "osh.pbf" in self.filepath.lower():
            self._osh_file = True

        self.bounding_box = (
            None if bounding_box is None else validate_bounding_box(bounding_box)
        )

        self.conf = Conf
        self.keep_node_info = keep_node_info

        # Update file size
        self.file_size = get_file_size(self.filepath)

        # Get bounding box
        self._data_bounding_box = get_bounding_box(self.filepath)

        # TODO: Add logging as a parameter?
        self._verbose = False
        self._nodes = None
        self._nodes_gdf = None
        self._node_coordinates = None
        self._way_records = None
        self._relations = None
        self._relation_member_ways = None
        self._way_changesets = None
        # The lowest (node, way) ids add_elements has given out
        self._new_element_ids = (0, 0)

        # Timestamp
        self._current_timestamp = None
        self._timestamp_changed = False
        # The current time a history read without a timestamp uses, chosen once
        self._implicit_now = None

        bbox = self.bounding_box
        if isinstance(bbox, list):
            bbox = ",".join(str(v) for v in bbox)
        elif bbox is not None:
            bbox = bbox.geom_type
        log_event(
            logger,
            logging.INFO,
            "OSM",
            file=Path(self.filepath).name,
            engine=self.engine,
            workers=self.workers,
            bounding_box=bbox,
            keep_metadata=self.keep_metadata,
            complete_relations=self.complete_relations,
            progress="callable" if callable(progress) else progress,
        )

    def _use_engine(self):
        """Whether the out-of-core engine reads the file, history reads included (see
        :meth:`_read_engine`), rather than the in-memory reader."""
        return self.engine == "out_of_core"

    def _history_time(self, timestamp):
        """The UNIX time (seconds) at which an out-of-core read with ``timestamp`` chooses
        each element's version: the ``timestamp``, or for a history file read without one
        ``math.inf``. That gives each element's latest version in the file, as the current
        time :meth:`_set_current_time` chooses does for the in-memory reader, under one
        result-cache key for every such read. None for a file without history.
        """
        self._set_current_time(timestamp)
        if timestamp is None and self._osh_file:
            return math.inf
        return self._current_timestamp

    def _read_engine(self, reader, timestamp, with_relations=True, **kwargs):
        """Route a feature read to the given out-of-core engine reader, threading the
        constructor-level ``bounding_box`` / ``keep_metadata`` / ``keep_node_info`` /
        ``workers`` (and ``complete_relations`` for the layer readers), and the time of a
        history read with ``timestamp`` as ``unix_time`` (see :meth:`_history_time`)."""
        kwargs["unix_time"] = self._history_time(timestamp)
        kwargs["bounding_box"] = self.bounding_box
        kwargs["keep_metadata"] = self.keep_metadata
        kwargs["workers"] = self.workers
        kwargs["progress"] = self.progress
        kwargs["keep_node_info"] = self.keep_node_info
        if with_relations:
            kwargs["complete_relations"] = self.complete_relations
        return reader(self.filepath, **kwargs)

    def _get_pbf_elements(self, bounding_box, steps):
        """Parse the file within ``bounding_box`` in memory, in the steps of ``steps``
        (see :func:`~pyrosm.pbfreader.parse_osm_data`), and keep its elements."""
        name = Path(self.filepath).name
        size = Path(self.filepath).stat().st_size
        with timed(logger, "read_pbf", file=name, bytes=size):
            (
                nodes,
                ways,
                relations,
                node_coordinates,
                relation_member_ways,
                way_changesets,
            ) = parse_osm_data(
                self.filepath,
                bounding_box,
                exclude_relations=False,
                unix_time_filter=self._current_timestamp,
                keep_metadata=self.keep_metadata,
                complete_relations=self.complete_relations,
                steps=steps,
            )

        self._nodes = nodes
        self._way_records = ways
        self._relations = relations
        self._node_coordinates = node_coordinates
        self._relation_member_ways = relation_member_ways
        self._way_changesets = way_changesets

    def _read_pbf(self, timestamp=None, steps=None):
        """Parse the file for ``timestamp`` unless it is parsed for it already, in the
        steps of ``steps``, or without them as a read of its own (see
        :meth:`_read_steps`)."""
        # PBF reading requires a list of bounding box coordinates
        if type(self.bounding_box) in self.allowed_bbox_types:
            bounding_box = self.bounding_box.bounds
        else:
            bounding_box = self.bounding_box

        # Update current timestamp
        self._set_current_time(timestamp)

        if self._parse_needed():
            if steps is None:
                with self._read_steps(timestamp, {}) as steps:
                    self._get_pbf_elements(bounding_box, steps)
            else:
                self._get_pbf_elements(bounding_box, steps)

        # Once the data has been read update the flag
        self._timestamp_changed = False

    def _parse_needed(self):
        """Whether the file is not parsed yet, or not for the current timestamp."""
        return (
            self._nodes is None or self._way_records is None or self._timestamp_changed
        )

    def _read_steps(self, timestamp, shares):
        """The :func:`~pyrosm.utils.progress.read_steps` of an in-memory read for
        ``timestamp`` whose own steps have the ``shares``, after the steps of parsing
        the file when it is not parsed yet: decoding it, selecting the versions of a
        history read, and the passes that complete the elements the bounding box cuts.
        """
        self._set_current_time(timestamp)
        planned = self._parse_shares() if self._parse_needed() else {}
        planned.update(shares)
        return read_steps(self.filepath, self.progress, planned)

    def _parse_shares(self):
        """The shares of the steps of parsing the file for the current timestamp:
        decoding it, selecting the versions of a history read, and the passes that
        complete the elements the bounding box cuts."""
        names = [DECODING]
        if self._current_timestamp is not None:
            names.append(SELECTING_VERSIONS)
        if self.bounding_box is not None:
            if self.complete_relations:
                names.append(COMPLETING_RELATIONS)
            names.append(COMPLETING_WAYS)
        return {name: _PARSE_SHARES[name] for name in names}

    def _drop_node_lists(self, gdf):
        """``gdf`` without its ``nodes`` column (each row's list of node ids, which file
        formats cannot store) unless ``keep_node_info`` is set."""
        if not self.keep_node_info and gdf is not None and "nodes" in gdf.columns:
            gdf = gdf.drop("nodes", axis=1)
        return gdf

    def _read_layer(
        self,
        layer,
        result_name,
        engine_reader,
        custom_filter,
        extra_attributes,
        tags_to_keep,
        timestamp,
        with_nodes=True,
    ):
        """The elements of the layer ``layer`` (an OSM key, such as ``"building"``) for
        :meth:`get_buildings`, :meth:`get_landuse` and :meth:`get_natural`: read by
        ``engine_reader`` with the out-of-core engine, else in memory, in both without
        nodes unless ``with_nodes``, with a warning naming ``result_name`` when nothing
        matches."""
        if self._use_engine():
            gdf = self._read_engine(
                engine_reader,
                timestamp,
                custom_filter=custom_filter,
                extra_attributes=extra_attributes,
                tags_to_keep=tags_to_keep,
                keep_nodes=with_nodes,
            )
            if gdf is None:
                warn_empty_result(result_name)
            return gdf

        read_filter = _require_layer_key(custom_filter, layer)
        tags_as_columns = read_tag_columns(
            getattr(self.conf.tags, layer),
            extra_attributes,
            tags_to_keep,
            read_filter.keys(),
        )
        with self._read_steps(timestamp, _LAYER_SHARES) as steps:
            self._read_pbf(timestamp, steps)
            gdf = get_layer_data(
                layer,
                result_name,
                self._nodes if with_nodes else None,
                self._node_coordinates,
                self._way_records,
                self._relations,
                tags_as_columns,
                custom_filter,
                self.bounding_box,
                keep_metadata=self.keep_metadata,
                relation_member_ways=self._relation_member_ways,
                complete_relations=self.complete_relations,
                steps=steps,
            )
        return self._drop_node_lists(gdf)

    def _get_network_filter(self, net_type, shared_paths="local"):
        """Resolve a predefined network type to its filter with ``shared_paths``, raising
        for an unknown one."""
        return get_osm_filter(net_type, shared_paths)

    def _set_current_time(self, timestamp):
        """Set the time a history read selects each element's version at: ``timestamp``,
        or, for a history file read without one, the current UTC time chosen at the first
        such read (with a warning). A changed time makes :meth:`_read_pbf` parse again.
        """
        unix_time = None
        if timestamp is not None:
            unix_time = get_unix_time(timestamp, self._osh_file)

        if unix_time is not None:
            # Keeps track if timestamp changed
            if self._current_timestamp != unix_time:
                self._current_timestamp = unix_time
                self._timestamp_changed = True

        # In case OSH file is used but no timestamp is provided, use the current UTC
        # time, chosen once for this object so that later reads reuse the parsed data
        elif self._osh_file:
            if self._implicit_now is None:
                self._implicit_now = get_unix_time(pd.Timestamp.now(tz="UTC"), True)
                warn_about_timestamp_not_set(self._implicit_now)
            self._set_current_time(self._implicit_now)

    @logged("network_type", "nodes")
    @records_read(_network_read_filter)
    def get_network(
        self,
        network_type=None,
        extra_attributes=None,
        nodes=False,
        timestamp=None,
        custom_filter=None,
        filter_type=None,
        tags_to_keep=None,
        shared_paths="local",
        walking_areas=False,
        indoor_elements=False,
        escalator_slope=30,
    ):
        """
        Parses street networks from OSM
        for walking, driving, and cycling.

        Parameters
        ----------

        network_type : str (optional)
            What kind of network to parse. By default `'walking'`, or `'custom'` with a
            `custom_filter`. Possible values are:

              - `'walking'` (OSMnx `'walk'`)
              - `'cycling'` (OSMnx `'bike'`)
              - `'driving'` (OSMnx `'drive'`)
              - `'driving+service'` (OSMnx `'drive_service'`)
              - `'all'`
              - `'all_public'`.

            The filters follow the way filters of OSMnx closely and in most cases
            select the same ways. Where the two differ, pyrosm follows OSM's
            access rules: a way tagged `access=no` is left out unless a tag of the
            network's mode of transport, such as `foot=yes`, allows the use. The
            OSMnx name of a network type is accepted as well.

            The network type is recorded on the frames (`edges.attrs["network_type"]`),
            and `OSM.to_graph` directs the edges by it. A network read with a
            `custom_filter` is a `'custom'` network: its graph follows the `oneway` column
            (see `OSM.to_graph`), unless the parameters of the graph export say otherwise.
            A `network_type` given together with a `custom_filter` does not select the
            ways; the graph's edges are then directed as for that network type, e.g.
            two-way for `'walking'`.

        extra_attributes : list (optional)
            Additional OSM tag keys that will be converted into columns in the resulting GeoDataFrame.

        tags_to_keep : list (optional)
            When given, only these OSM tag keys are kept as columns, replacing the
            default set of tag columns (reduces memory). Structural columns and
            filtering are unaffected; `extra_attributes` still apply.

        nodes : bool (default: False)
            If True, 1) the nodes associated with the network will be returned in addition to edges,
            and 2) every segment of a road constituting a way is parsed as a separate row
            (to enable full connectivity in the graph). Works together with
            `custom_filter` so that custom-filtered networks can also be exported
            to a graph.

        custom_filter : dict | str | list (optional)
            A custom filter for selecting which ways to keep. When given, it replaces the
            predefined `network_type` filter (the two are not combined), and the filter keys
            are added as columns to the result. Three forms are supported:

              - a dict like `{'highway': ['footway', 'residential'], 'bicycle': ['yes']}`
                (exact values, combined with OR);
              - a dict with compiled regex values, e.g. `{'ref': [re.compile(r'I[ -]?20')]}`;
              - an Overpass-style bracket string, or a list of them, e.g.
                `['["highway"~"cycleway"]', '["highway"~"path"]["bicycle"~"designated"]']`
                (each string is the AND of its brackets, a list is their OR).

            A filter that keeps ways selects them by the filter's own keys, so it also
            builds networks of other ways than streets, e.g. `{'waterway': ['river']}`
            or `'["railway"="tram"]'`. A filter with `filter_type='exclude'` removes the
            matching ways from the ways that have a `highway` tag.

        filter_type : str (optional)
            Whether `custom_filter` should `'keep'` or `'exclude'` the matching ways. Only
            consulted when `custom_filter` is given. When omitted it defaults to `'keep'`,
            as in every other reader and for every form of the filter (a plain dict, a
            regex or a bracket filter); the predefined `network_type` filters are always
            applied as `'exclude'`.

        timestamp: str | datetime | int
            If provided, the data from given moment of time will be returned. The time should be provided in UTC.
            Note: This functionality only works with OSH.PBF files that can be downloaded manually e.g. from Geofabrik
            (requires login with OSM account).

            The logic: the closest version of each element up to given timestamp will be selected to the result.
            This means that elements can be older than the given timestamp (the most up-to-date version is selected),
            but not newer (records having exactly the selected timestamp will be kept). In case only a date is given,
            the time will represent midnight of the given day, such as "2021-01-01 00:00:00".

        shared_paths : str (default: 'local')
            Which ways built for the other mode the `'walking'` and `'cycling'`
            networks keep when the way has no tag of the network's mode: a cycle way
            without a `foot` tag in the walking network, a foot way without a
            `bicycle` tag in the cycling network.

              - `'tagged'`: none of them, OSM's worldwide default.
              - `'local'`: those that the way's country lets the mode use (in
                Finland, pedestrians may use cycle ways; in Norway, cyclists may also
                use foot ways).
              - `'all'`: all of them, also where the country's rules do not allow
                the mode on them.

            A tag of the mode decides at every level as on any other way: `foot=no`
            leaves a cycle way out of the walking network and `bicycle=yes` keeps a
            foot way in the cycling network. `foot=use_sidepath`, which sends
            pedestrians to a sidewalk mapped beside the way, leaves the way out of
            the walking network with `'tagged'` and `'local'` and not with `'all'`;
            the cycling network keeps a way tagged `bicycle=use_sidepath`. `'tagged'`
            and `'all'` apply only to the walking and cycling networks without a
            `custom_filter`.

        walking_areas : bool (default: False)
            If True, the edges also cross the walking areas of the network, such as
            pedestrian squares and station halls: the closed ways tagged `area=yes` and
            the multipolygon relations whose tags the network's filter keeps (it keeps
            `highway=pedestrian` and `highway=footway` areas in the walking network),
            or that the `custom_filter` keeps. A filter that excludes `area=yes`, as
            those of the network types do and as a `custom_filter` dict can, leaves
            these areas out only as ways: they are still crossed, from the nodes where
            the network meets them. The network's nodes on the outline of an
            area, and its dead ends inside the area on the area's level, are joined in
            pairs by an edge along the shortest line inside the area, which bends only
            at the corners where the outline or a hole turns into the area. A dead end
            is on the area's level when their `level` tags share a level or, when
            either has no `level`, when both are below, at or above street level by
            `level`, `layer` and `tunnel` (without these tags, at street level). A node
            that would be joined to areas on two or more levels is joined only to those
            on its own levels: those of its walkways tagged with one level, else, at an
            end of stairs, an escalator or a moving walkway with a level range, the
            level of that end, else its own `level` tag, else the `level` tags of its
            other edges. Such an end inside areas on both of its levels, whose level the
            way does not give, takes the other end of the range from the level of the
            areas at the way's other end, else the low end at the start of the way (in
            its drawn direction) and the high end at its end, as do the two ends of
            stairs of one edge that both lie in areas of one level, an end of their
            range; a stair end whose level the stairs give joins only areas on its own
            level, also where it touches one area. A pair whose line passes another of
            these nodes gets no edge of its own, nor does a pair that the edges of
            shorter pairs already join along a route at most 5 % longer, so that an area
            with many entrances does not get an edge for every pair.
            These edges have the area's `id`, `osm_type` and tags, and `True` in the
            column `walking_area`, which is `False` for the other edges. Requires
            `nodes=True`.

        indoor_elements : bool (default: False)
            If True, the platforms (`railway=platform`, `public_transport=platform` and
            `highway=platform` ways) are edges of the network too, also where its type
            leaves them out. The platform areas and the indoor corridors and areas
            (`indoor=corridor|area`, rooms tagged `room=corridor`, `entrance`,
            `lobby`, `hall` or `waiting`, and stairs and escalators mapped as rooms,
            `indoor=room` with `stairs=yes` or `room=stairs`, entered through their
            doors as Simple Indoor Tagging maps staircases) are crossed as
            with `walking_areas`, each on its own level and, with `walking_areas=True`,
            together with the walking areas; the platform and indoor areas, not the
            walking areas, are entered also through the doors and entrances on their
            outlines, which join the nodes when an edge uses them; these edges are
            marked in the column `walking_area`. Corridors (`indoor=corridor`), indoor
            areas (`indoor=area`, also stairs mapped as one) and platform areas that
            share outline nodes on a common level join through those nodes, also
            when one is mapped as a multipolygon, as Simple Indoor Tagging maps them
            without walls, unless an `indoor=wall` way on their level runs along the
            side they share at a node (a wall that only ends at the node, beside an
            opening, keeps them joined). Where the spaces at a shared node have no
            level in common, such as stairs on levels 1 and 2 drawn with the nodes of
            both floors, the spaces of each level join through a copy of the node of
            their own, with a negative id derived from it; the lowest level keeps the
            node's id. The end of stairs or
            an escalator that joins nothing else, and whose level its way gives, also
            enters the nearest platform or indoor area on that level that it lies
            outside of within 2.5 metres: its edges run from the end to the closest
            point of the area's outline and on inside the area. An edge across an area
            between two nodes on different levels is left out, unless the area is stairs
            or an escalator mapped as an area (`stairs` or `conveying` other than `no`,
            `room=stairs` or `highway=steps`) whose steps are not also mapped as a way:
            stairs, an escalator or a moving walkway with the middle of an edge inside
            the area joins its levels instead, and the edges across the area run only on
            one level. Across other such areas, of the edges between two neighbouring
            levels only the longest stays, so that one edge runs from end to end, as
            stairs or an escalator would. An edge across an area tagged with a `level`
            whose two ends have no level is left out as well: nothing tells on which
            level it runs.
            The edges get the level at each of their two ends in
            the columns `u_level` and `v_level`, from the OSM `level` tags: an edge with
            one level has it at both ends; stairs, escalators and moving walkways run
            between the levels of the walkways at the two ends of their way (also those
            tagged with no level or one level) or, for a level range, the end node's own
            `level`, and where neither gives an end, the way's `incline` (`up` rises
            along its drawn direction); along a way of several edges the level changes
            in proportion to the distance; a line across an area tagged with several
            levels has at each end the level of the other edges there, among the area's
            levels, or the end node's own `level`, so a line across stairs or an
            escalator mapped as an area between entrances on two levels has these two
            levels; a platform without a `level` tag has the level that the other edges
            at its nodes have, when the platforms joined to it meet exactly one level,
            as an underground platform tagged only with `layer` does where its
            escalators arrive; a walkway tagged with several levels, such as
            `level=0;1`, and another edge without a `level` tag have no level (NaN). The
            column `vertical` is `escalator` for steps that move (`conveying`), `stairs`
            for other steps, `moving_walkway` for other ways that move and missing on
            other edges; an edge across stairs or an escalator mapped as an area between
            two levels has the `vertical` of such a way, from the area's tags, and runs
            both ways in a graph.
            A lift node (`highway=elevator`) where edges on several levels
            meet is split into one node per level: the lowest keeps the node's id, the
            others get negative ids derived from it, each edge ends at the copy of its
            level, and lift edges with the lift node's id, `osm_type` "node" and
            `vertical` "lift" join the copies of neighbouring levels. Where a lift
            node's own `level` tag names two or more levels and its edges with a level
            reach all of them but one, its edges without a level end on that one, unless
            their own `level` tag leaves it out: a footway without a `level` tag at a
            lift tagged `level=-1;0` whose other edges are on level -1 joins the lift on
            level 0. A lift node
            whose own `level` tag, such as `level=0;1`, names levels that its edges do
            not reach, also one on no edge, enters the platform and indoor areas of one
            level on those levels that it lies in, from inside, when it then reaches two
            or more levels, and is split on their levels too, unless it lies inside a
            lift area on one of its levels, which joins that lift's floors.
            A lift mapped as an area (a closed way or multipolygon tagged
            `highway=elevator`, as Simple Indoor Tagging maps lifts) is not a walkway
            around the lift: when the network enters it on two or more of the levels
            its `level` tag lists,
            through nodes at the corners of its outline such as its doors, each of
            those levels gets a node with a negative id in the middle of the area, an
            edge to it from each entrance there (marked in `walking_area`, tagged with
            that level), and lift edges with the area's id and `osm_type` and
            `vertical` "lift" join the nodes of neighbouring levels. Lift areas mapped
            one floor at a time, each with the middle of the other inside it, on floors
            at most two levels apart, make one lift. A door tagged `repeat_on`, such as
            the one door of a lift on all its floors, is a door on each of those levels:
            its own `level` keeps its id and the other levels get copies with negative
            ids, each entering the areas of its level; a door whose own `level` names
            several levels is such a door on each of them when it stands on the
            outlines of areas on two or more of those levels; in stairs mapped as an area or
            room, a line from the door to its copy on the next floor, from that place
            to itself, joins the two floors, with the `length` of a climb along stairs
            between them (else along stairs and escalators, else 4 metres for each level
            between them). Another line across stairs or an escalator mapped as an area
            between two levels gets that length too when its length on the map is
            shorter. A lift edge has the `length` of a climb between its two levels
            along escalators, plus 1 metre, so that a route by length takes the
            escalators: the nearest escalator in the read whose way runs between the two
            levels, else the shortest chain of escalators between levels in between,
            each the nearest one between its two levels; without escalators, the same
            with stairs too; else 4 metres for each level between them, a rough storey
            height, plus 1 metre. For the network types `walking`, `all` and
            `all_public` and with a `custom_filter`. Requires `nodes=True`.

        escalator_slope : float or None (default: 30)
            With `indoor_elements=True`, the angle in degrees at which escalators climb.
            The `length` of an escalator (`vertical` "escalator") is measured along its
            slope, so it includes the height the escalator climbs: pyrosm divides the
            length on the map by the cosine of this angle. At 30 degrees, the length is
            1.155 times the length on the map. 30 degrees is the most that the
            escalator standards EN 115-1 and ASME A17.1 allow; EN 115-1 allows 35
            degrees for small rises. `None` keeps the length on the map. The length of
            stairs is their length on the map; a lift edge takes the length of an
            escalator or stairs between its levels plus 1 metre, and an edge across
            stairs or an escalator mapped as an area the length of a climb (see
            `indoor_elements`).

        Returns
        -------

        gdf_edges or (gdf_nodes, gdf_edges)

        Return type
        -----------

        geopandas.GeoDataFrame or tuple

        See Also
        --------

        Take a look at the OSM documentation for further details about the data:
        `https://wiki.openstreetmap.org/wiki/Key:highway <https://wiki.openstreetmap.org/wiki/Key:highway>`__
        """
        # Resolve the custom filter, filter_type and network type once, so the engine and
        # in-memory paths agree.
        custom_filter, filter_type = _network_filter_type(custom_filter, filter_type)
        network_type = network_type_of_read(network_type, custom_filter)
        validate_bool(walking_areas, "walking_areas")
        validate_bool(indoor_elements, "indoor_elements")
        check_escalator_slope(escalator_slope)
        if walking_areas and not nodes:
            raise ValueError(
                "walking_areas=True needs nodes=True: the edges across an area join "
                "the network's nodes."
            )
        if indoor_elements:
            check_indoor_read(network_type, custom_filter, nodes)
        walking = None
        with self._indoor_reads_decode(
            indoor_elements,
            walking_areas,
            network_type,
            custom_filter,
            filter_type,
            shared_paths,
            timestamp,
        ):
            with self._walking_area_steps(walking_areas, timestamp):
                result = self._read_network(
                    network_type,
                    extra_attributes,
                    nodes,
                    timestamp,
                    custom_filter,
                    filter_type,
                    tags_to_keep,
                    shared_paths,
                    walking_areas and not indoor_elements,
                    warn_empty=not indoor_elements,
                )
                if walking_areas and indoor_elements:
                    advance = start_step(self.progress, WALKING_AREAS)
                    walking = self._walking_area_polygons(
                        result[1],
                        network_type,
                        custom_filter,
                        filter_type,
                        shared_paths,
                        timestamp,
                    )
                    advance(1, 1)
            if not indoor_elements:
                return result
            platform_nodes, platforms = self._read_network(
                network_type_of_read(None, PLATFORM_FILTER),
                extra_attributes,
                True,
                timestamp,
                PLATFORM_FILTER,
                "keep",
                tags_to_keep,
                shared_paths,
                False,
                warn_empty=False,
            )
            node_gdf, edges = with_platforms(
                *result, platform_nodes, platforms, walking_areas
            )
            if edges is None:
                _warn_no_edges(custom_filter)
                return node_gdf, edges
            node_gdf, edges, lifts, border_levels, stepped = self._with_indoor_areas(
                node_gdf, edges, timestamp, walking
            )
        edges = with_indoor_columns(edges, escalator_slope, node_gdf, border_levels)
        node_gdf, edges = without_lines_between_levels(node_gdf, edges, stepped)
        node_gdf, edges = without_levelless_lines(node_gdf, edges)
        node_gdf, edges = split_lifts(node_gdf, edges)
        node_gdf, edges = join_lift_areas(node_gdf, edges, lifts)
        return node_gdf, with_climb_lengths(with_area_climb_verticals(edges))

    def _indoor_reads_decode(
        self,
        indoor_elements,
        walking_areas,
        network_type,
        custom_filter,
        filter_type,
        shared_paths,
        timestamp,
    ):
        """For an out-of-core read with ``indoor_elements``, a block in which its other
        reads (its walking areas with ``walking_areas``, see
        :meth:`_walking_area_polygons`; its platforms; its indoor areas, lift areas,
        walls and doors, see :meth:`_with_indoor_areas`) decode the file once between
        them (see :func:`pyrosm.engine.readers.shared_decode`); a block that does
        nothing for any other read."""
        if not indoor_elements or not self._use_engine():
            return contextlib.nullcontext()
        from pyrosm.engine.readers import shared_decode
        from pyrosm.walking_areas import area_filter

        filters = [INDOOR_AREA_FILTER, LIFT_AREA_FILTER, WALL_FILTER, ENTRANCE_FILTER]
        if walking_areas:
            osm_keys = area_filter(
                network_type,
                custom_filter,
                filter_type,
                shared_paths,
                self.filepath,
                self.bounding_box,
            )[0]
            filters.append({key: True for key in osm_keys})
        return shared_decode(
            self.filepath, filters, self.bounding_box, self._history_time(timestamp)
        )

    @contextlib.contextmanager
    def _walking_area_steps(self, walking_areas, timestamp):
        """With ``walking_areas``, report the network read and the read of the walking
        areas as one progress, unless the read is part of an operation whose progress
        planned it (see :meth:`get_graph`)."""
        if not walking_areas or isinstance(self.progress, Steps):
            yield
            return
        shares = self._network_read_shares(False, timestamp, walking_areas)
        with read_steps(
            self.filepath, self.progress, shares
        ) as steps, self._progress_as(steps):
            yield

    def _read_network(
        self,
        network_type,
        extra_attributes,
        nodes,
        timestamp,
        custom_filter,
        filter_type,
        tags_to_keep,
        shared_paths,
        walking_areas,
        warn_empty=True,
    ):
        """The frames of :meth:`get_network`, with its ``custom_filter`` and
        ``filter_type`` resolved and its ``network_type`` that of the read; a read
        without edges warns unless not ``warn_empty``."""
        advanced_filter = isinstance(custom_filter, CompiledFilter)
        if self._use_engine():
            result = self._read_engine(
                engine_backend.get_network,
                timestamp,
                with_relations=False,
                network_type=network_type,
                extra_attributes=extra_attributes,
                nodes=nodes,
                custom_filter=custom_filter,
                filter_type=filter_type,
                tags_to_keep=tags_to_keep,
                shared_paths=shared_paths,
            )
            if (result[1] if nodes else result) is None:
                if warn_empty:
                    _warn_no_edges(custom_filter)
            elif walking_areas:
                node_gdf, edges = result
                result = node_gdf, self._with_walking_areas(
                    node_gdf,
                    edges,
                    network_type,
                    custom_filter,
                    filter_type,
                    shared_paths,
                    timestamp,
                )
            return result

        # Get filter (also validates a network_type given with a custom_filter, which sets
        # how its graph is directed)
        network_filter = None
        if network_type != CUSTOM_NETWORK_TYPE:
            network_filter = self._get_network_filter(network_type, shared_paths)
        # Predefined networks and filters that exclude ways select from the 'highway' ways;
        # a dict that keeps ways selects by its own keys and an advanced filter by its
        # positive keys (so railway/waterway networks work).
        network_osm_keys = "highway"
        column_keys = ["highway"]

        if custom_filter is not None:
            network_filter = with_shared_paths(custom_filter, shared_paths)
            # The filter keys are columns too (e.g. 'bicycle', 'service').
            column_keys = custom_filter.keys()
            if filter_type == "keep" and advanced_filter:
                network_osm_keys = list(custom_filter.positive_keys)
            elif filter_type == "keep" and custom_filter:
                network_osm_keys = list(custom_filter)

        tags_as_columns = read_tag_columns(
            self.conf.tags.highway, extra_attributes, tags_to_keep, column_keys
        )
        network_filter = filter_for_read(
            network_filter, filter_type, self.filepath, self.bounding_box
        )

        # Read pbf and filter network data with given filter
        shares = _NETWORK_NODES_SHARES if nodes else _NETWORK_SHARES
        with self._read_steps(timestamp, shares) as steps:
            self._read_pbf(timestamp, steps)
            edges, node_gdf = get_network_data(
                self._node_coordinates,
                self._way_records,
                tags_as_columns,
                network_filter,
                self.bounding_box,
                slice_to_segments=nodes,
                filter_type=filter_type,
                keep_metadata=self.keep_metadata,
                osm_keys=network_osm_keys,
                steps=steps,
            )

        edges = self._drop_node_lists(edges)
        if edges is None:
            if warn_empty:
                _warn_no_edges(custom_filter)
        elif walking_areas:
            edges = self._with_walking_areas(
                node_gdf,
                edges,
                network_type,
                custom_filter,
                filter_type,
                shared_paths,
                timestamp,
            )

        # In case both edges and nodes are requested
        if nodes:
            return record_network_type((node_gdf, edges), network_type)
        return record_network_type(edges, network_type)

    def _with_walking_areas(
        self,
        nodes,
        edges,
        network_type,
        custom_filter,
        filter_type,
        shared_paths,
        timestamp,
    ):
        """``edges`` of a network read with the edges across its walking areas and the
        column ``walking_area`` (see :func:`pyrosm.walking_areas.add_crossings`)."""
        from pyrosm.walking_areas import add_crossings

        advance = start_step(self.progress, WALKING_AREAS)
        areas = self._walking_area_polygons(
            edges, network_type, custom_filter, filter_type, shared_paths, timestamp
        )
        with self._step_threads():
            edges = add_crossings(nodes, edges, areas)
        advance(1, 1)
        return edges

    def _step_threads(self):
        """For the out-of-core engine, a block in which the steps after the reads use
        the threads of a read (see :func:`pyrosm.engine.pool.step_threads`); a block
        that does nothing for the in-memory engine."""
        if not self._use_engine():
            return contextlib.nullcontext()
        from pyrosm.engine.pool import step_threads

        return step_threads(self.filepath, self.workers)

    def _walking_area_polygons(
        self, edges, network_type, custom_filter, filter_type, shared_paths, timestamp
    ):
        """The walking areas of a network read (see
        :func:`pyrosm.walking_areas.select_areas`), with the tag columns of its
        ``edges`` (the default columns when the read has no edges); None where the
        area has no element with the network's keys."""
        from pyrosm.pbf_writer import _FIELD_COLS, _NETWORK_COLS
        from pyrosm.walking_areas import area_filter, select_areas

        osm_keys, keep, rule = area_filter(
            network_type,
            custom_filter,
            filter_type,
            shared_paths,
            self.filepath,
            self.bounding_box,
        )
        columns = None
        if edges is not None:
            columns = [
                col
                for col in edges.columns
                if col not in _FIELD_COLS and col not in _NETWORK_COLS
            ]
        with self._progress_as(False):
            candidates = self._read_custom_criteria(
                {key: True for key in osm_keys},
                None,
                "keep",
                None,
                False,
                True,
                True,
                ["area"],
                True,
                timestamp,
                columns,
                closed_only=True,
            )
        if candidates is None:
            return None
        return select_areas(candidates, keep, rule)

    def _with_indoor_areas(self, nodes, edges, timestamp, walking=None):
        """``(nodes, edges, lifts, levels, stepped)`` of an indoor network read:
        ``nodes`` and ``edges`` without the walkways around its lift areas (see
        :func:`pyrosm.indoor.without_lift_area_ways`), with the edges across its indoor
        areas and its ``walking`` areas (see :meth:`_walking_area_polygons`) and the doors
        they use (see :func:`pyrosm.indoor.with_indoor_crossings`); the lift areas (see
        :func:`pyrosm.indoor.indoor_areas`), None when there are none; the levels of
        the nodes where open indoor spaces meet and are entered (see
        :func:`pyrosm.indoor.border_entrances`), ``{id: (level,)}``; and the stair and
        escalator areas whose steps are also mapped as ways inside them (see
        :func:`pyrosm.indoor.stair_areas_with_ways`)."""
        from pyrosm.pbf_writer import _FIELD_COLS, _NETWORK_COLS

        columns = [
            col
            for col in edges.columns
            if col not in _FIELD_COLS and col not in _NETWORK_COLS
        ]
        with self._progress_as(False), self._with_attribute("keep_node_info", True):
            candidates, lifts = [
                self._read_custom_criteria(
                    read_filter,
                    None,
                    "keep",
                    None,
                    False,
                    True,
                    True,
                    ["area"],
                    True,
                    timestamp,
                    columns,
                    member_nodes=read_filter is INDOOR_AREA_FILTER,
                )
                for read_filter in (INDOOR_AREA_FILTER, LIFT_AREA_FILTER)
            ]
            walls = self._read_custom_criteria(
                WALL_FILTER,
                None,
                "keep",
                None,
                False,
                True,
                False,
                None,
                True,
                timestamp,
                None,
            )
            doors = self._read_custom_criteria(
                ENTRANCE_FILTER,
                None,
                "keep",
                None,
                True,
                False,
                False,
                None,
                True,
                timestamp,
                None,
            )
        candidates, corners = without_member_nodes(candidates)
        areas, lifts = indoor_areas(candidates, walking, lifts)
        borders = without_clashing_copies(
            border_entrances(areas, walls, (nodes, doors, corners)), nodes, doors
        )
        levels = {}
        if borders is not None:
            known = borders["level"].notna()
            levels = {
                int(node): (float(level),)
                for node, level in zip(borders["id"][known], borders["level"][known])
            }
        areas, lifts = self._drop_node_lists(areas), self._drop_node_lists(lifts)
        nodes, edges = without_lift_area_ways(nodes, edges, lifts)
        stepped = stair_areas_with_ways(areas, edges)
        with self._step_threads():
            nodes, edges = with_indoor_crossings(
                nodes, edges, areas, doors, borders, lifts
            )
        return nodes, edges, lifts, levels, stepped

    @logged()
    @records_read(lambda args: _require_layer_key(args["custom_filter"], "building"))
    def get_buildings(
        self,
        custom_filter=None,
        extra_attributes=None,
        timestamp=None,
        tags_to_keep=None,
        keep_nodes=False,
    ):
        """
        Parses buildings from OSM: the building ways and relations, and with ``keep_nodes``
        the buildings mapped as single nodes. A building mapped with its parts as a
        relation tagged ``type=building`` is returned as its outline way, which carries
        the building's tags, not as the relation.

        Parameters
        ----------

        custom_filter : dict
            What kind of buildings to parse,
            see details below.

            You can opt-in specific elements by using 'custom_filter'.
            To keep only specific buildings such as 'residential' and 'retail', you can apply
            a custom filter which is a Python dictionary with the following format::

                custom_filter={'building': ['residential', 'retail']}

        extra_attributes : list (optional)
            Additional OSM tag keys that will be converted into columns in the resulting GeoDataFrame.

        tags_to_keep : list (optional)
            When given, only these OSM tag keys are kept as columns, replacing the
            default set of tag columns (reduces memory). Structural columns and
            filtering are unaffected; `extra_attributes` still apply.

        timestamp: str | datetime | int
            If provided, the data from given moment of time will be returned. The time should be provided in UTC.
            Note: This functionality only works with OSH.PBF files that can be downloaded manually e.g. from Geofabrik
            (requires login with OSM account).

            The logic: the closest version of each element up to given timestamp will be selected to the result.
            This means that elements can be older than the given timestamp (the most up-to-date version is selected),
            but not newer (records having exactly the selected timestamp will be kept). In case only a date is given,
            the time will represent midnight of the given day, such as "2021-01-01 00:00:00".

        keep_nodes : bool (default: False)
            When True, the buildings mapped as single nodes are returned too, as Points.
            Nodes tagged ``building=entrance`` or ``building=window`` mark a part of a
            building and ``building=no`` says that a feature is not one, so they are left
            out: the result holds only features that represent buildings.
            ``get_data_by_custom_criteria({"building": True})`` returns every node tagged
            ``building``, these included.


        See Also
        --------

        Take a look at the OSM documentation for further details about the data:
        `https://wiki.openstreetmap.org/wiki/Key:building <https://wiki.openstreetmap.org/wiki/Key:building>`__

        """
        validate_bool(keep_nodes, "keep_nodes")
        gdf = self._read_layer(
            "building",
            "buildings",
            engine_backend.get_buildings,
            custom_filter,
            extra_attributes,
            tags_to_keep,
            timestamp,
            with_nodes=keep_nodes,
        )
        return without_building_parts(gdf) if keep_nodes else gdf

    @logged()
    @records_read(lambda args: _require_layer_key(args["custom_filter"], "landuse"))
    def get_landuse(
        self,
        custom_filter=None,
        extra_attributes=None,
        timestamp=None,
        tags_to_keep=None,
    ):
        """
        Parses landuse from OSM.

        Parameters
        ----------

        custom_filter : dict
            What kind of landuse to parse,
            see details below.

            You can opt-in specific elements by using 'custom_filter'.
            To keep only specific landuse such as 'construction' and 'industrial', you can apply
            a custom filter which is a Python dictionary with the following format::

                custom_filter={'landuse': ['construction', 'industrial']}

        extra_attributes : list (optional)
            Additional OSM tag keys that will be converted into columns in the resulting GeoDataFrame.

        tags_to_keep : list (optional)
            When given, only these OSM tag keys are kept as columns, replacing the
            default set of tag columns (reduces memory). Structural columns and
            filtering are unaffected; `extra_attributes` still apply.

        timestamp: str | datetime | int
            If provided, the data from given moment of time will be returned. The time should be provided in UTC.
            Note: This functionality only works with OSH.PBF files that can be downloaded manually e.g. from Geofabrik
            (requires login with OSM account).

            The logic: the closest version of each element up to given timestamp will be selected to the result.
            This means that elements can be older than the given timestamp (the most up-to-date version is selected),
            but not newer (records having exactly the selected timestamp will be kept). In case only a date is given,
            the time will represent midnight of the given day, such as "2021-01-01 00:00:00".

        See Also
        --------

        Take a look at OSM documentation for further details about the data:

        `https://wiki.openstreetmap.org/wiki/Key:landuse <https://wiki.openstreetmap.org/wiki/Key:landuse>`__

        """
        return self._read_layer(
            "landuse",
            "landuse",
            engine_backend.get_landuse,
            custom_filter,
            extra_attributes,
            tags_to_keep,
            timestamp,
        )

    @logged()
    @records_read(lambda args: _require_layer_key(args["custom_filter"], "natural"))
    def get_natural(
        self,
        custom_filter=None,
        extra_attributes=None,
        timestamp=None,
        tags_to_keep=None,
    ):
        """
        Parses natural from OSM.

        Parameters
        ----------

        custom_filter : dict
            What kind of natural to parse,
            see details below.

            You can opt-in specific elements by using 'custom_filter'.
            To keep only specific natural such as 'wood' and 'tree', you can apply
            a custom filter which is a Python dictionary with the following format::

                custom_filter={'natural': ['wood', 'tree']}

        extra_attributes : list (optional)
            Additional OSM tag keys that will be converted into columns in the resulting GeoDataFrame.

        tags_to_keep : list (optional)
            When given, only these OSM tag keys are kept as columns, replacing the
            default set of tag columns (reduces memory). Structural columns and
            filtering are unaffected; `extra_attributes` still apply.

        timestamp: str | datetime | int
            If provided, the data from given moment of time will be returned. The time should be provided in UTC.
            Note: This functionality only works with OSH.PBF files that can be downloaded manually e.g. from Geofabrik
            (requires login with OSM account).

            The logic: the closest version of each element up to given timestamp will be selected to the result.
            This means that elements can be older than the given timestamp (the most up-to-date version is selected),
            but not newer (records having exactly the selected timestamp will be kept). In case only a date is given,
            the time will represent midnight of the given day, such as "2021-01-01 00:00:00".

        See Also
        --------

        Take a look at OSM documentation for further details about the data:

        `https://wiki.openstreetmap.org/wiki/Key:natural <https://wiki.openstreetmap.org/wiki/Key:natural>`__

        """
        return self._read_layer(
            "natural",
            "natural",
            engine_backend.get_natural,
            custom_filter,
            extra_attributes,
            tags_to_keep,
            timestamp,
        )

    @logged()
    @records_read(
        lambda args: _boundary_filter(
            args["custom_filter"], validate_boundary_type(args["boundary_type"])
        )
    )
    def get_boundaries(
        self,
        boundary_type="administrative",
        name=None,
        custom_filter=None,
        extra_attributes=None,
        timestamp=None,
        tags_to_keep=None,
    ):
        """
        Parses boundaries from OSM.

        Parameters
        ----------

        boundary_type : str
            The type of boundaries to parse. Possible values:
              - `"administrative"` (default)
              - `"national_park"`
              - `"political"`
              - `"postal_code"`
              - `"protected_area"`
              - `"aboriginal_lands"`
              - `"maritime"`
              - `"lot"`
              - `"parcel"`
              - `"tract"`
              - `"marker"`
              - `"all"`

        name : str (optional)
            Name of the administrative area that will be searched for: the boundaries
            whose name contains this text, ignoring case (``"vuori"`` finds
            ``"Punavuori"``), or None with a warning when no name does.

        custom_filter : dict (optional)
            Additional filter for what kind of boundary to parse: it narrows the boundaries
            of ``boundary_type``, e.g. ``{"admin_level": ["10"]}``. A filter on ``boundary``
            itself chooses the boundary values in place of ``boundary_type``.

        extra_attributes : list (optional)
            Additional OSM tag keys that will be converted into columns in the resulting GeoDataFrame.

        tags_to_keep : list (optional)
            When given, only these OSM tag keys are kept as columns, replacing the
            default set of tag columns (reduces memory). Structural columns and
            filtering are unaffected; `extra_attributes` still apply.

        timestamp: str | datetime | int
            If provided, the data from given moment of time will be returned. The time should be provided in UTC.
            Note: This functionality only works with OSH.PBF files that can be downloaded manually e.g. from Geofabrik
            (requires login with OSM account).

            The logic: the closest version of each element up to given timestamp will be selected to the result.
            This means that elements can be older than the given timestamp (the most up-to-date version is selected),
            but not newer (records having exactly the selected timestamp will be kept). In case only a date is given,
            the time will represent midnight of the given day, such as "2021-01-01 00:00:00".

        See Also
        --------

        Take a look at OSM documentation for further details about the data:

        `https://wiki.openstreetmap.org/wiki/Key:boundary <https://wiki.openstreetmap.org/wiki/Key:boundary>`__

        """

        # Check boundary type and name (with either engine)
        boundary_type = validate_boundary_type(boundary_type)
        if name is not None:
            if not isinstance(name, str):
                raise ValueError(
                    f"'name' should be text." f"Got '{name}' of type {type(name)}."
                )

        if self._use_engine():
            gdf = self._read_engine(
                engine_backend.get_boundaries,
                timestamp,
                boundary_type=boundary_type,
                name=name,
                custom_filter=custom_filter,
                extra_attributes=extra_attributes,
                tags_to_keep=tags_to_keep,
            )
            if gdf is None:
                warn_empty_result("boundaries")
            return gdf

        read_filter = _boundary_filter(custom_filter, boundary_type)
        tags_as_columns = read_tag_columns(
            self.conf.tags.boundary,
            extra_attributes,
            tags_to_keep,
            _boundary_keys(read_filter, name),
        )

        with self._read_steps(timestamp, _LAYER_SHARES) as steps:
            self._read_pbf(timestamp, steps)
            gdf = get_boundary_data(
                self._node_coordinates,
                self._way_records,
                self._relations,
                tags_as_columns,
                custom_filter,
                boundary_type,
                name,
                self.bounding_box,
                keep_metadata=self.keep_metadata,
                relation_member_ways=self._relation_member_ways,
                complete_relations=self.complete_relations,
                steps=steps,
            )

        return self._drop_node_lists(gdf)

    @logged()
    @records_read(lambda args: _poi_filter(args["custom_filter"]))
    def get_pois(
        self,
        custom_filter=None,
        extra_attributes=None,
        timestamp=None,
        tags_to_keep=None,
    ):
        """
        Parse Point of Interest (POI) from OSM.

        Parameters
        ----------

        custom_filter : dict
            An optional custom filter to filter only specific POIs from OpenStreetMap,
            see details below.

        extra_attributes : list (optional)
            Additional OSM tag keys that will be converted into columns in the resulting GeoDataFrame.

        tags_to_keep : list (optional)
            When given, only these OSM tag keys are kept as columns, replacing the
            default set of tag columns (reduces memory). Structural columns and
            filtering are unaffected; `extra_attributes` still apply.

        timestamp: str | datetime | int
            If provided, the data from given moment of time will be returned. The time should be provided in UTC.
            Note: This functionality only works with OSH.PBF files that can be downloaded manually e.g. from Geofabrik
            (requires login with OSM account).

            The logic: the closest version of each element up to given timestamp will be selected to the result.
            This means that elements can be older than the given timestamp (the most up-to-date version is selected),
            but not newer (records having exactly the selected timestamp will be kept). In case only a date is given,
            the time will represent midnight of the given day, such as "2021-01-01 00:00:00".

        Notes
        -----

        By default, Pyrosm will parse all OSM elements (points, lines and polygons)
        that are associated with following keys:

        - amenity
        - shop
        - tourism

        You can opt-out / opt-in specific elements by using 'custom_filter'.
        To parse elements associated with only specific tags, such as amenities,
        you can specify::

            custom_filter={"amenity": True}

        You can also combine multiple filters at the same time.
        For instance, you can parse all 'amenity' elements AND specific 'shop' elements,
        such as supermarkets and book stores by specifying::

            custom_filter={"amenity": True, "shop": ["supermarket", "books"]}

        See Also
        --------

        You can check the most typical OSM tags for different map features from OSM Wiki
        `https://wiki.openstreetmap.org/wiki/Map_Features <https://wiki.openstreetmap.org/wiki/Map_Features>`__.
        It is also possible to get a quick look at the most typical OSM tags from Pyrosm configuration:

        >>> from pyrosm.config import Conf
        >>> print("All available OSM keys", Conf.tags.available)
        All available OSM keys ['aerialway', 'aeroway', 'amenity', 'boundary', 'building',
        'craft', 'emergency', 'geological', 'highway', 'historic', 'landuse', 'leisure',
        'natural', 'office', 'power', 'public_transport', 'railway', 'route', 'place',
        'shop', 'tourism', 'waterway']

        >>> print("Typical tags associated with tourism:", Conf.tags.tourism)
        ['alpine_hut', 'apartment', 'aquarium', 'artwork', 'attraction', 'camp_pitch',
        'camp_site', 'caravan_site', 'chalet', 'gallery', 'guest_house', 'hostel',
        'hotel', 'information', 'motel', 'museum', 'picnic_site', 'theme_park',
        'tourism', 'viewpoint', 'wilderness_hut', 'zoo']

        """
        if self._use_engine():
            gdf = self._read_engine(
                engine_backend.get_pois,
                timestamp,
                custom_filter=custom_filter,
                extra_attributes=extra_attributes,
                tags_to_keep=tags_to_keep,
            )
            if gdf is None:
                warn_empty_result("pois")
            return gdf

        custom_filter = _poi_filter(custom_filter)

        tags_as_columns = read_tag_columns(
            feature_columns(custom_filter.keys(), self.conf.tags._basic_tags),
            extra_attributes,
            tags_to_keep,
            custom_filter.keys(),
        )

        with self._read_steps(timestamp, _LAYER_SHARES) as steps:
            self._read_pbf(timestamp, steps)
            gdf = get_poi_data(
                self._nodes,
                self._node_coordinates,
                self._way_records,
                self._relations,
                tags_as_columns,
                custom_filter,
                self.bounding_box,
                keep_metadata=self.keep_metadata,
                relation_member_ways=self._relation_member_ways,
                complete_relations=self.complete_relations,
                steps=steps,
            )

        return self._drop_node_lists(gdf)

    @logged()
    @records_read(_indoor_elements_read_filter)
    def get_indoor_elements(
        self,
        walking_areas=False,
        extra_attributes=None,
        timestamp=None,
        tags_to_keep=None,
    ):
        """
        Parse the indoor elements from OSM: the elements with an `indoor` tag (the rooms,
        corridors, areas, walls and level outlines of Simple Indoor Tagging), the rooms
        tagged as walkways without one (`room` is `corridor`, `entrance`, `lobby`,
        `hall`, `waiting` or `stairs`), the doors and entrances, the lifts
        (`highway=elevator`), the platforms (`railway=platform`,
        `public_transport=platform` or `highway=platform`), the bus and tram stops
        (`highway=bus_stop`, and `railway=tram_stop` unless it is a
        `public_transport=stop_position` on the track), and the shops and amenities
        that have a level.

        The column `levels` has the levels of each element, from its `level` tag, as OSM
        lists them with each range written out: `"0;1;2"` for `level=0-2` and `"-2;0"`
        for `level=-2;0`. It is empty for an element without a level. The OSM tag
        `levels` cannot be a column of this read, and `write_pbf` does not write the
        column of a frame of this read as a tag.

        Parameters
        ----------

        walking_areas : bool (default: False)
            If True, also the walking areas of the walking network: the squares,
            pedestrian streets and halls mapped as areas, which
            `get_network("walking", walking_areas=True)` draws lines across where the
            network reaches them. Where there are walking areas, `area` is a column
            of the result. A walking area that is a member way of a multipolygon
            among the indoor elements, such as the outline of a concourse that is
            also mapped as an indoor area with holes, is not a row of its own, as in
            the other reads.

        extra_attributes : list (optional)
            Additional OSM tag keys that will be converted into columns in the resulting GeoDataFrame.

        tags_to_keep : list (optional)
            When given, only these OSM tag keys are kept as columns, replacing the
            default set of tag columns (reduces memory). Structural columns and
            filtering are unaffected; `extra_attributes` still apply.

        timestamp: str | datetime | int
            If provided, the data from given moment of time will be returned. The time should be provided in UTC.
            Note: This functionality only works with OSH.PBF files that can be downloaded manually e.g. from Geofabrik
            (requires login with OSM account).

            The logic: the closest version of each element up to given timestamp will be selected to the result.
            This means that elements can be older than the given timestamp (the most up-to-date version is selected),
            but not newer (records having exactly the selected timestamp will be kept). In case only a date is given,
            the time will represent midnight of the given day, such as "2021-01-01 00:00:00".

        Returns
        -------
        geopandas.GeoDataFrame
            The indoor elements, or None when the area has none.
        """
        from pyrosm.levels import level_list
        from pyrosm.pbf_writer import _frame_tag_columns, _frame_tags

        validate_bool(walking_areas, "walking_areas")
        columns = read_tag_columns(
            self.conf.tags.indoor, extra_attributes, tags_to_keep
        )
        if "levels" in columns:
            raise ValueError(
                "get_indoor_elements computes the column 'levels', so the OSM tag "
                "'levels' cannot be a column of this read; it stays in the 'tags' "
                "column."
            )
        elements = self._read_custom_criteria(
            INDOOR_ELEMENT_FILTER,
            None,
            "keep",
            None,
            True,
            True,
            True,
            None,
            True,
            timestamp,
            columns,
        )
        if elements is not None:
            tags = _frame_tags(elements, _frame_tag_columns(elements))
            elements = elements[[is_indoor_element(row) for row in tags]]
        if walking_areas:
            elements = self._elements_and_walking_areas(elements, columns, timestamp)
        if elements is None or elements.empty:
            warn_empty_result("indoor_elements")
            return None
        elements = elements.reset_index(drop=True)
        tags = _frame_tags(elements, _frame_tag_columns(elements))
        levels = [level_list(row.get("level")) for row in tags]
        if "level" in elements.columns:
            position = elements.columns.get_loc("level") + 1
        else:
            position = elements.columns.get_loc(elements.geometry.name)
        elements.insert(position, "levels", levels)
        return self._drop_node_lists(elements)

    def _elements_and_walking_areas(self, elements, columns, timestamp):
        """``elements`` (a frame of indoor elements, or None) with the walking areas of
        the walking network (see :meth:`_walking_area_polygons`), read with the tag
        ``columns``, that are not among them and that no area relation among them
        takes in as a member way (see
        :func:`pyrosm.grouping_relations.frame_area_member_way_ids`), each part with
        the tag columns of the other (see
        :func:`pyrosm.indoor.concat_with_tag_columns`); None when there is neither."""
        from pyrosm.grouping_relations import frame_area_member_way_ids

        areas = self._walking_area_polygons(
            pd.DataFrame(columns=columns), "walking", None, None, "local", timestamp
        )
        if areas is None or areas.empty:
            return elements
        if elements is None or elements.empty:
            return areas
        taken = set(zip(elements["osm_type"], elements["id"]))
        taken.update(("way", way) for way in frame_area_member_way_ids(elements))
        new = [key not in taken for key in zip(areas["osm_type"], areas["id"])]
        return concat_with_tag_columns([elements, areas[new]])

    @logged()
    @records_read(_custom_read_filter)
    def get_data_by_custom_criteria(
        self,
        custom_filter=None,
        osm_keys_to_keep=None,
        filter_type="keep",
        tags_as_columns=None,
        keep_nodes=True,
        keep_ways=True,
        keep_relations=True,
        extra_attributes=None,
        keep_other_tags=True,
        timestamp=None,
        tags_to_keep=None,
    ):
        """
        Parse OSM data based on custom criteria.

        Parameters
        ----------

        custom_filter : dict (optional)
            A custom filter to filter only specific elements from OpenStreetMap.
            If ``None`` (the default), every tagged element is returned without
            key/value filtering (tagged nodes, ways, and relations); standalone
            ways with no tags are dropped. Reading everything is memory-heavy on
            large extracts, so prefer a pre-filtered PBF and/or a bounding box.
            ``filter_type`` is ignored in this mode. With ``osm_keys_to_keep``, the
            elements with one of those keys are returned. A tag keyed ``id`` is filtered
            as ``id_tag``, the column it is returned in; ``id`` is the element's OSM id
            and not a filter key.

        osm_keys_to_keep : str | list
            The keys an element must have one of to be returned: the first level of
            filtering, before ``custom_filter``.

        filter_type : str
            "keep" | "exclude"
            Whether the filters should be used to keep or exclude the data from OSM.

        tags_as_columns : list
            Which tags should be kept as columns in the resulting GeoDataFrame. The keys
            of the filter (and of ``osm_keys_to_keep``) are always columns too, so each
            row shows what it was selected by.

        keep_nodes : bool
            Whether or not the nodes should be kept in the resulting GeoDataFrame if they are found.

        keep_ways : bool
            Whether or not the ways should be kept in the resulting GeoDataFrame if they are found.

        keep_relations : bool
            Whether or not the relations should be kept in the resulting GeoDataFrame if they are found.
            A relation tagged ``type=multipolygon`` or ``type=boundary`` is returned
            with the area of its member ways, and those ways are not rows of their
            own, except an inner way of a multipolygon whose own tags match the filter:
            a hole tagged as a feature of its own, such as a lift in a corridor. Any
            other relation, such as a stop area or a route, is returned with a
            GeometryCollection of its member ways (as lines) and member nodes (as
            points), and its member ways that match the filter are also rows of their
            own.

        extra_attributes : list (optional)
            Additional OSM tag keys that will be converted into columns in the resulting GeoDataFrame.

        keep_other_tags : bool
            By default (``True``) every tag is parsed: ``tags_as_columns`` become their own
            columns and the rest are kept in a JSON ``tags`` column. ``False`` resolves only
            the requested tags (``tags_as_columns`` plus the filter keys) and drops the JSON
            ``tags`` column, so the read does minimal tag work. Only supported by the
            out-of-core engine (``OSM(..., engine='out_of_core')``).

        timestamp: str | datetime | int
            If provided, the data from given moment of time will be returned. The time should be provided in UTC.
            Note: This functionality only works with OSH.PBF files that can be downloaded manually e.g. from Geofabrik
            (requires login with OSM account).

            The logic: the closest version of each element up to given timestamp will be selected to the result.
            This means that elements can be older than the given timestamp (the most up-to-date version is selected),
            but not newer (records having exactly the selected timestamp will be kept). In case only a date is given,
            the time will represent midnight of the given day, such as "2021-01-01 00:00:00".

        tags_to_keep : list (optional)
            The name the other readers give ``tags_as_columns``: the tags kept as columns.
            Give one of the two.

        """

        gdf = self._read_custom_criteria(
            custom_filter,
            osm_keys_to_keep,
            filter_type,
            tags_as_columns,
            keep_nodes,
            keep_ways,
            keep_relations,
            extra_attributes,
            keep_other_tags,
            timestamp,
            tags_to_keep,
        )
        if gdf is None:
            warn_empty_result("custom")
        return gdf

    def _read_custom_criteria(
        self,
        custom_filter,
        osm_keys_to_keep,
        filter_type,
        tags_as_columns,
        keep_nodes,
        keep_ways,
        keep_relations,
        extra_attributes,
        keep_other_tags,
        timestamp,
        tags_to_keep,
        member_nodes=False,
        closed_only=False,
    ):
        """The frame of :meth:`get_data_by_custom_criteria`, or None when nothing
        matches, without the warning of an empty result; with ``member_nodes``, the
        relations have the column ``member_nodes``, the nodes of their member ways with
        their coordinates (see :func:`pyrosm.engine.relation_geometry.member_nodes`).
        With ``closed_only``, the out-of-core reader leaves out the ways that do not end
        at the node they start at, which cannot be areas, for a caller that keeps areas
        only; the in-memory reader returns them."""
        # custom_filter=None means "return everything": keep every tagged element
        # with no key/value filtering (issue #113). There is nothing to keep or exclude
        # by value then, so filter_type is ignored; it is pinned to a valid no-op so a
        # caller-supplied value cannot reject the request.
        validate_osm_keys(osm_keys_to_keep)
        custom_filter, filter_type = keys_as_filter(
            custom_filter, osm_keys_to_keep, filter_type
        )
        keep_all = custom_filter is None
        if keep_all:
            filter_type = "keep"
        if not isinstance(filter_type, str) or filter_type.lower() not in (
            "keep",
            "exclude",
        ):
            raise ValueError(
                "'filter_type' -parameter should be either 'keep' or 'exclude'. "
            )
        filter_type = filter_type.lower()
        validate_booleans(keep_nodes, keep_ways, keep_relations)

        if self._use_engine():
            gdf = self._read_engine(
                engine_backend.get_data_by_custom_criteria,
                timestamp,
                custom_filter=custom_filter,
                osm_keys_to_keep=osm_keys_to_keep,
                filter_type=filter_type,
                tags_as_columns=tags_as_columns,
                keep_nodes=keep_nodes,
                keep_ways=keep_ways,
                keep_relations=keep_relations,
                extra_attributes=extra_attributes,
                keep_other_tags=keep_other_tags,
                tags_to_keep=tags_to_keep,
                member_nodes=member_nodes,
                closed_only=closed_only,
            )
            return gdf

        # keep_other_tags=False only skips tag work in the out-of-core decode; the in-memory
        # reader resolves every tag once and caches it for reuse across layers, so it cannot
        # honour the minimal-tags mode.
        if keep_other_tags is False:
            raise ValueError(
                "keep_other_tags=False is only supported by the out-of-core engine; "
                "construct OSM(..., engine='out_of_core')."
            )

        # Check that the custom filter is in correct format
        custom_filter = validate_custom_filter({} if keep_all else custom_filter)

        # Validate osm keys
        validate_osm_keys(osm_keys_to_keep)
        if isinstance(osm_keys_to_keep, str):
            osm_keys_to_keep = [osm_keys_to_keep]

        tags_as_columns = read_tag_columns(
            custom_read_columns(
                None if keep_all else custom_filter,
                osm_keys_to_keep,
                tags_as_columns,
                tags_to_keep,
            ),
            extra_attributes,
        )

        with self._read_steps(timestamp, _LAYER_SHARES) as steps:
            self._read_pbf(timestamp, steps)
            gdf = get_user_defined_data(
                self._nodes,
                self._node_coordinates,
                self._way_records,
                self._relations,
                tags_as_columns,
                custom_filter,
                osm_keys_to_keep,
                filter_type,
                keep_nodes,
                keep_ways,
                keep_relations,
                self.bounding_box,
                keep_metadata=self.keep_metadata,
                relation_member_ways=self._relation_member_ways,
                complete_relations=self.complete_relations,
                keep_all=keep_all,
                steps=steps,
                member_nodes=member_nodes,
            )

        return self._drop_node_lists(gdf)

    def to_pbf(
        self,
        output_path=None,
        keep_relations=True,
        workers=None,
        compact=False,
        repack=False,
    ):
        """
        Crop the source PBF by this object's ``bounding_box`` and write a valid,
        re-readable ``*.osm.pbf`` to disk.

        Cropping is "complete ways": a way is kept when at least one of its nodes
        falls inside the bounding box, and the kept way retains its full node list
        so geometries are not cut at the box edge. The crop streams the source
        file blob-by-blob and never loads it fully into memory.

        A ``Polygon``/``MultiPolygon`` ``bounding_box`` crops to the polygon itself,
        as ``OSM()`` reads by it, so reading the cropped file returns the features
        that reading the source with the same ``bounding_box`` does.

        The crop shows its progress as this object's ``progress`` says: one bar, or
        ``progress(done, 100)`` calls, from 0 to 100 % over the whole crop.

        Parameters
        ----------

        output_path : str, optional
            Where to write the cropped PBF. When ``None`` (default) a temporary
            file is created in the system temp directory and its path returned.

        keep_relations : bool
            When ``True`` (default) relations referencing a kept node or way are
            written; when ``False`` no relations are written. With
            ``complete_relations=True`` (see :class:`OSM`), a relation with a way member
            in the area is written with all its way members and their nodes, so the
            cropped file reads back with its complete geometry.

        workers : int | str
            Number of threads for the CPU-heavy per-block work. By default (``None``)
            the ``workers`` of this ``OSM`` object; when that is not set either, the
            count is chosen as an out-of-core read does for a file of this size (as
            ``"auto"``); ``1`` runs sequentially. Every count produces a byte-identical
            output. With ``PYROSM_DECODE_BACKEND=processes`` they are worker processes,
            one by default; when those cannot run (on macOS and Windows: a script
            without an ``if __name__ == "__main__":`` guard, or one read from stdin), the
            crop runs in one process and warns.

        compact : bool
            When ``False`` (default) each output block keeps its source block's
            full string table, which is the fastest crop but leaves strings used
            only by dropped elements in the file. When ``True`` each output block's
            string table is pruned to only the strings its kept elements reference,
            producing a smaller file at the cost of some extra per-block work. The
            written OSM data is identical either way.

        repack : bool
            When ``True`` the kept elements are re-chunked into canonical, densely
            packed blocks (as ``osmium``/Osmosis produce), giving the smallest output
            at the cost of speed. ``workers`` threads select the elements, read and
            decode the source blocks of the write and encode the re-packed blocks, which
            are written in order (the whole write runs in one process with
            ``PYROSM_DECODE_BACKEND=processes``). Re-packed blocks already have minimal
            string tables, so ``compact`` is ignored when ``repack=True``. The written
            OSM data is identical to ``repack=False``. Default ``False`` keeps the
            current (faster, slightly larger) in-place crop.

        Returns
        -------
        str
            The path of the written PBF file.
        """
        from pyrosm.pbf_export import crop_pbf

        if self.bounding_box is None:
            raise ValueError(
                "Cropping a PBF requires a bounding box. Construct the OSM "
                "object with `OSM(filepath, bounding_box=...)` before calling "
                "`to_pbf()`."
            )
        region = {"bounding_box": self.bounding_box}
        if isinstance(self.bounding_box, (Polygon, MultiPolygon)):
            region = {"polygon": self.bounding_box}
        return crop_pbf(
            self.filepath,
            output_path,
            keep_relations=keep_relations,
            workers=self.workers if workers is None else workers,
            compact=compact,
            repack=repack,
            progress=self.progress,
            complete_relations=self.complete_relations,
            **region,
        )

    def write_pbf(
        self,
        data,
        output_path,
        subset_only=False,
        *,
        apply_geometry=False,
        delete=None,
        on_orphan_node="remove",
        on_deleted_member="drop",
        progress=None,
    ):
        """
        Write the OSM data this object holds back to a valid, re-readable
        ``*.osm.pbf``, applying attribute/tag edits from a (modified)
        GeoDataFrame.

        The whole cached dataset (all nodes/ways/relations read from the source)
        is written; for a read with a ``bounding_box``, its nodes and ways and the
        relations with a member among them, and with ``complete_relations=True`` also the
        member ways outside the box and their nodes. The tag columns of a row (and its JSON ``tags``) are the tags written
        for the matching element (by ``osm_type`` + ``id``), so a tag whose column is
        left out of the frame is not written; rows whose ``id`` is not in the source are
        added as new elements synthesized from their geometry (with negative ids).
        A frame without tag columns (only ``id``, ``osm_type``, the geometry and other
        structural columns) changes no tags: the elements it matches keep their own.
        The columns ``get_network`` computes (``u``, ``v`` and the numeric ``length``)
        and the ``levels`` of ``get_indoor_elements`` are not tags, and ``id_tag``, the
        column of a tag keyed ``id``, is written as
        ``id``. An element in several rows, such as a way split into segments by
        ``get_network(nodes=True)`` or an element in two frames, gets each tag from its
        rows: a value changed or removed in only some of them is written for the whole
        element (with a ``UserWarning`` when other rows of the same frame keep the old
        value), and rows giving a tag different new values raise ``ValueError``.
        When elements lose the tag their read selected them by, e.g. buildings written
        without a ``building`` column, a ``UserWarning`` says how many and which reader
        will no longer find them in the written file.
        Topology and coordinates come from the data pyrosm read, so the output is
        faithful and re-readable (e.g. by pyrosm, osmium, GDAL and r5py/R5). The
        elements are written sorted by type then id, new ones included, with the version,
        timestamp and changeset they were read with (none for nodes read with
        ``keep_metadata=False``); the file is written next to ``output_path`` and
        replaces it only when it is complete.

        Pass ``subset_only=True`` to instead write a PBF containing **only** the
        elements in ``data`` (matched by ``osm_type`` + ``id``) plus the references
        they need to stay valid -- e.g. export just the buildings or just the road
        network to a new file. Multiple layers can be combined by passing a list
        (``[buildings, network]``); the union of their elements is written.

        Typical use is to modify attributes in pandas and save them back (tags are
        text, so a number is read from them first)::

            import pandas as pd

            osm = OSM("data.osm.pbf")
            edges = osm.get_network("driving")
            edges["maxspeed"] = edges["maxspeed"].fillna("50")
            speed = pd.to_numeric(edges["maxspeed"], errors="coerce")  # km/h
            edges["travel_time"] = edges["length"] / (speed / 3.6)
            osm.write_pbf(edges, "modified.osm.pbf")

        Pass ``apply_geometry=True`` and/or ``delete=`` to edit the geometry itself.
        Geometry follows the OSM model: coordinates live on nodes, and a way is an
        ordered list of member node ids. So moving a node moves every way that
        references it, and an existing way is reshaped through its ``nodes`` column
        (construct the ``OSM`` object with ``keep_node_info=True`` to get it) rather
        than through its LineString, which is derived::

            osm = OSM("data.osm.pbf", keep_node_info=True)
            nodes, edges = osm.get_network("driving", nodes=True)
            # Move an existing node; the ways through it follow.
            nodes.loc[nodes["id"] == 12345, "geometry"] = Point(24.94, 60.17)
            # Insert a new vertex into a way, referencing a node added in the same call.
            new_node = gpd.GeoDataFrame(
                {"id": [-1], "osm_type": ["node"]},
                geometry=[Point(24.95, 60.18)], crs="EPSG:4326",
            )
            row = edges["id"] == 4732994
            edges.loc[row, "nodes"] = edges.loc[row, "nodes"].apply(
                lambda ids: ids[:2] + [-1] + ids[2:]
            )
            osm.write_pbf(
                [nodes, edges, new_node], "edited.osm.pbf",
                apply_geometry=True, delete=[("way", 4732995)],
            )

        Parameters
        ----------

        data : GeoDataFrame or list of GeoDataFrame
            The (possibly modified) feature frame(s) whose tag columns are written
            onto the matching elements; a frame with no tag columns leaves their tags
            as they are. New rows (ids not in the source) are added
            from their geometry: ``Point`` -> node, ``LineString`` -> way, hole-less
            ``Polygon`` -> closed way. Polygons with holes, MultiPolygon and
            MultiLineString geometries are not supported and raise ``ValueError``.
            The edges across walking areas of :meth:`get_network` (``walking_area``
            True) are written as new ways with negative ids, each from its node ``u``
            to its node ``v`` through new nodes where its line bends, with the area's
            tags without ``area=yes`` and ``type=multipolygon``. The lifts that an
            indoor network split per level are written so: the copies of lift nodes and
            the nodes of lift areas as new nodes tagged ``highway=elevator`` with their
            level, the lift edges as new ways
            tagged ``highway=elevator``, and the ways at those lifts end at the copy of
            their level. A :class:`~pyrosm.exceptions.Notice` says how many of these
            elements are written. The ``walking_area`` column is not written.

        output_path : str
            Where to write the PBF.

        subset_only : bool (default False)
            If True, write only the elements present in ``data`` (and the nodes and
            relation members they reference) instead of the whole cached dataset.

        apply_geometry : bool (default False)
            If True, also apply the rows' geometry to the elements that already exist
            in the source, and honour caller-chosen ids for new ones:

            - a node row's ``Point`` moves that node to those coordinates;
            - a way row's ``nodes`` column replaces that way's member node ids, which
              covers inserting, removing and reordering vertices (the way's own
              LineString is ignored -- it is derived from the nodes, and under
              ``get_network(nodes=True)`` it is a single segment of the way);
            - a row with a **negative** id that is not in the source is added under
              exactly that id, instead of a generated one, so a way's ``nodes`` list
              can reference a vertex added in the same call.

            Removing a vertex from a way's ``nodes`` does not delete the node itself;
            use ``delete`` for that. When False (default), rows only edit tags and add
            new elements from their geometry; a new row with a negative id and a
            ``nodes`` column, such as a way of :meth:`add_elements`, raises
            ``ValueError``.

        delete : iterable of (osm_type, id), optional
            Elements to omit from the output, e.g.
            ``[("way", 4732994), ("node", 277446336)]``. An id that is not in the
            source raises ``ValueError``; an element that is both deleted and present
            as a row in ``data`` is deleted. Deleting a relation drops only the
            relation -- its members are independent elements and survive.

        on_orphan_node : {'remove', 'keep', 'error'} (default 'remove')
            What to do with a node that was a member of a dropped way and is left
            referenced by no kept way or relation: ``'remove'`` drops it too (tagged
            nodes included), ``'keep'`` writes it as a bare node, ``'error'`` raises.
            Nodes that no dropped way referenced -- standalone POIs, for instance --
            are never touched.

        on_deleted_member : {'drop', 'error'} (default 'drop')
            What to do when a kept way or relation still references a deleted element:
            ``'drop'`` removes it from that member list, ``'error'`` raises. A way left
            with fewer than two members cannot form a geometry, so it is not written
            either (with a ``UserWarning``) and its own members go through
            ``on_orphan_node``; a relation left with no members is still written.

        progress : bool | callable | None (default: None)
            How the write shows its progress, as ``progress`` of :class:`OSM` does
            (``None`` follows the ``progress`` of this object): one bar "Writing
            <file>" from 0 to 100 % over the whole write, its current step in the
            label, including the read of the file when it is not read in memory yet,
            or ``progress(done, 100)`` calls.

        Returns
        -------
        str
            The path of the written PBF file.

        Notes
        -----
        Elements not present in ``data`` keep their ids, tags, coordinates and member
        order, so the output re-reads identically in pyrosm, osmium/pyosmium, GDAL and
        r5py/R5. Edits never introduce a reference to a node that is not in the output;
        a source way whose members already point outside a clipped extract is re-emitted
        as it was read.
        """
        from pyrosm.pbf_writer import WRITE_SHARES, write_geodataframe_to_pbf

        validate_progress(progress)
        parse = self._way_records is None or self._node_coordinates is None
        shares = {}
        if parse:
            self._set_current_time(None)
            shares = self._parse_shares()
        shares.update(WRITE_SHARES)
        with timed(
            logger,
            "write_pbf",
            logging.INFO,
            output=Path(output_path).name,
            subset_only=subset_only,
        ), stepping(
            self.progress if progress is None else progress,
            "Writing %s" % Path(output_path).name,
            shares,
            delay=2.0,
            leave=False,
            timed=True,
        ) as steps:
            if parse:
                self._read_pbf(steps=steps)
            return write_geodataframe_to_pbf(
                data,
                output_path,
                node_coordinates=self._node_coordinates,
                way_records=self._way_records,
                relations=self._relations,
                nodes=self._nodes,
                subset_only=subset_only,
                apply_geometry=apply_geometry,
                delete=delete,
                on_orphan_node=on_orphan_node,
                on_deleted_member=on_deleted_member,
                steps=steps,
                relation_member_ways=self._relation_member_ways,
                bounded=self.bounding_box is not None,
                way_changesets=self._way_changesets,
            )

    @logged("snap_distance")
    def add_elements(self, data, snap_to=None, snap_distance=None):
        """
        New OSM elements from the features of ``data``, for :meth:`write_pbf` to write
        with ``apply_geometry=True``; with ``snap_to``, the ends of new lines join the
        existing nodes or ways near them.

        Each feature becomes a new element: a ``Point`` a node, a ``LineString`` a way and
        a ``Polygon`` without holes a closed way. Its columns are its tags, which
        :meth:`write_pbf` writes as text (leaving out numeric ``u``, ``v`` and
        ``length`` columns, which it takes for the columns :meth:`get_network`
        computes); the columns that hold element fields (``id``, ``osm_type``,
        ``nodes``, ``version`` and the like) are replaced. The new elements get negative
        ids below every id of the file and every id that earlier calls on this object
        gave out, so the results of several calls can be written together. The points
        of lines and polygons become new nodes, shared with the new Points and the
        points of other new lines and polygons at the same coordinates.

        With ``snap_to`` and ``snap_distance``, the first and last point of each new line
        moves to the closest node of ``snap_to`` within ``snap_distance`` metres, and the
        new way uses that node, so a network read from the written file routes over the
        line. When no node is that close but a way of ``snap_to`` is, the end moves to the
        closest point of that way and a new node there joins the line to the way: it is
        inserted into the way's nodes, and into those of every other way of ``snap_to``
        along the same segment. A node within the distance is chosen over a closer point
        between nodes. An end with neither stays where it is, and so does an end on a new
        Point, an inner point of another new line or a corner of a new polygon, joined to
        that feature. Only the ends snap, so a line that crosses a street is not joined
        to it there, and Points and Polygons never snap: new buildings, for example, are
        added as elements of their own.

        Typical use is to add cycle lanes drawn in a GIS to the network::

            import geopandas as gpd

            osm = OSM("data.osm.pbf")
            edges = osm.get_network("cycling")
            lanes = gpd.read_file("new_lanes.gpkg")  # columns such as highway, name
            added = osm.add_elements(lanes, snap_to=edges, snap_distance=10)
            osm.write_pbf(added, "with_lanes.osm.pbf", apply_geometry=True)

        Parameters
        ----------

        data : GeoDataFrame or list of GeoDataFrame
            The new features. A frame with a CRS is reprojected to EPSG:4326; one
            without a CRS must be in longitude and latitude.

        snap_to : GeoDataFrame, optional
            A frame read from this object, such as the edges of :meth:`get_network`: the
            nodes of its ways, and its nodes, are the nodes the ends of new lines snap
            to. Its edges across walking areas (``walking_area`` True) are left out.
            Given together with ``snap_distance``.

        snap_distance : float, optional
            The largest distance, in metres, that an end of a new line moves to snap to
            a node or a way.

        Returns
        -------
        GeoDataFrame
            A row per feature of ``data``, in order, with its ``id``, ``osm_type``,
            ``nodes`` (the node ids of a way) and the feature's columns; a row per
            existing way that got a new node, with its new ``nodes`` and all its tags
            (those without a column in the JSON ``tags`` column); then a ``Point`` row
            per new node of the lines and polygons, in EPSG:4326. A snapped end is at
            the coordinates of its node. Write it with ``write_pbf(...,
            apply_geometry=True)``, alone or with frames that have no ``nodes`` column
            for those ways (whose old node lists would conflict with the new ones).
        """
        from pyrosm.new_elements import new_elements, validate_inputs

        validate_inputs(data, snap_to, snap_distance)
        if self._way_records is None or self._node_coordinates is None:
            self._read_pbf()
        way_records = list(self._way_records) + list(self._relation_member_ways or [])
        frame, self._new_element_ids = new_elements(
            data,
            self._node_coordinates,
            way_records,
            snap_to,
            snap_distance,
            self._new_element_ids,
        )
        return frame

    @logged("network_type", "graph_type", "simplify", count=False)
    def get_graph(
        self,
        network_type=None,
        graph_type="igraph",
        direction="oneway",
        force_bidirectional=False,
        retain_all=False,
        osmnx_compatible=True,
        pandana_weights=["length"],
        simplify=True,
        simplify_kwargs=None,
        extra_attributes=None,
        custom_filter=None,
        filter_type=None,
        tags_to_keep=None,
        timestamp=None,
        shared_paths="local",
        force_oneway=False,
        walking_areas=False,
        indoor_elements=False,
        escalator_slope=30,
    ):
        """
        Read the street network of ``network_type``, or the network of a
        ``custom_filter``, as a routable graph: the graph of
        ``OSM.to_graph(*osm.get_network(network_type, nodes=True), graph_type)``.

        With the out-of-core engine the simplified graph is built straight from the
        ways and nodes read from the file: the tables of every street segment and of
        every node that ``get_network(nodes=True)`` returns are not built, so the read
        takes less memory. With ``simplify=False``, ``walking_areas=True`` or the
        in-memory engine, the tables are read with ``get_network`` and exported with
        ``to_graph``.

        The read and the export show one progress as the ``progress`` of this object
        says: a bar "Building the graph of <file>" from 0 to 100 % with the current step
        in its label, or ``progress(done, 100)`` calls.

        Parameters
        ----------

        network_type, extra_attributes, custom_filter, filter_type, tags_to_keep, timestamp, shared_paths, walking_areas, indoor_elements, escalator_slope
            As in :meth:`get_network`. With ``walking_areas=True``, the edges across
            walking areas have ``True`` in the edge attribute ``walking_area`` and are
            never merged with other edges when the graph is simplified. With
            ``indoor_elements=True``, the edges carry ``u_level``, ``v_level`` and
            ``vertical`` as attributes, the lifts are split per level, and
            simplification never merges stairs, escalators, moving walkways or lifts
            with other edges, nor edges across a change of level. An escalator or moving walkway tagged
            ``conveying=forward`` or ``conveying=backward`` runs only in the direction
            it moves (see :meth:`to_graph`). With ``tags_to_keep``, the tags the graph
            is built from are read too: those of its edges' directions (``oneway`` and
            ``junction``, and ``oneway:bicycle`` for cycling; none with
            ``force_oneway``) and, with ``simplify``, the ``edge_attrs_differ`` tags (by
            default ``maxspeed`` and ``highway``), so the graph is the same and only
            carries fewer attributes.

        graph_type, direction, force_bidirectional, force_oneway, retain_all, osmnx_compatible, pandana_weights, simplify, simplify_kwargs
            As in :meth:`to_graph`.

        Returns
        -------

        igraph.Graph, networkx.MultiDiGraph, pandarm.Network or pandana.Network, or
        None when the network is empty.
        """
        validate_graph_type(graph_type)
        validate_bool(walking_areas, "walking_areas")
        validate_bool(indoor_elements, "indoor_elements")
        check_escalator_slope(escalator_slope)
        follows_drawn_direction(force_bidirectional, force_oneway)
        network_type = network_type_of_read(network_type, custom_filter)
        if indoor_elements:
            check_indoor_read(network_type, custom_filter, True)
        if tags_to_keep is not None:
            validate_tags_as_columns(tags_to_keep, "tags_to_keep")
            tags_to_keep = list(tags_to_keep) + [
                tag
                for tag in graph_tags(
                    direction,
                    network_type,
                    force_bidirectional,
                    simplify,
                    simplify_kwargs,
                    force_oneway,
                )
                if tag not in tags_to_keep
            ]
        read_columns = _network_spec(
            network_type,
            extra_attributes,
            custom_filter,
            filter_type,
            tags_to_keep,
            shared_paths,
        )[0]
        from_tables = not simplify or walking_areas or indoor_elements
        shares = self._network_read_shares(not from_tables, timestamp, walking_areas)
        shares.update(
            step_shares(simplify, retain_all, validate_graph_type(graph_type))
        )
        with stepping(
            self.progress,
            "Building the graph of %s" % Path(self.filepath).name,
            shares,
            delay=2.0,
            leave=False,
            timed=True,
        ) as steps, self._progress_as(steps):
            if not from_tables and self._use_engine():
                nodes, edges = self._read_engine(
                    graph_network,
                    timestamp,
                    with_relations=False,
                    network_type=network_type,
                    extra_attributes=extra_attributes,
                    custom_filter=custom_filter,
                    filter_type=filter_type,
                    tags_to_keep=tags_to_keep,
                    shared_paths=shared_paths,
                )
                if edges is None:
                    _warn_no_edges(custom_filter)
            else:
                nodes, edges = self.get_network(
                    network_type,
                    extra_attributes,
                    nodes=True,
                    timestamp=timestamp,
                    custom_filter=custom_filter,
                    filter_type=filter_type,
                    tags_to_keep=tags_to_keep,
                    shared_paths=shared_paths,
                    walking_areas=walking_areas,
                    indoor_elements=indoor_elements,
                    escalator_slope=escalator_slope,
                )
            if edges is None:
                return None
            add_empty_direction_column(edges, direction, read_columns)
            return self.to_graph(
                nodes,
                edges,
                graph_type,
                direction,
                force_bidirectional=force_bidirectional,
                network_type=network_type,
                retain_all=retain_all,
                osmnx_compatible=osmnx_compatible,
                pandana_weights=pandana_weights,
                simplify=simplify,
                simplify_kwargs=simplify_kwargs,
                progress=steps,
                force_oneway=force_oneway,
            )

    def _network_read_shares(self, from_reader, timestamp, walking_areas=False):
        """The shares of the steps of a network read for :meth:`get_graph` or
        :meth:`get_network`, in seconds of reads of Paris, as the shares of the graph steps
        are (see :func:`pyrosm.graphs.step_shares`): of a graph built straight from the
        reader of the out-of-core engine when ``from_reader``, else of the tables of
        :meth:`get_network`. With ``walking_areas``, the read of the walking areas, a
        second read of the file, takes as long as the network read."""
        if self._use_engine():
            if from_reader:
                shares, seconds = GRAPH_SHARES, _GRAPH_READ_SECONDS
            else:
                shares, seconds = NETWORK_NODES_SHARES, _NETWORK_NODES_READ_SECONDS
        else:
            self._set_current_time(timestamp)
            shares = self._parse_shares() if self._parse_needed() else {}
            shares.update(_NETWORK_NODES_SHARES)
            seconds = _DECODING_SECONDS
        shares = {name: share * seconds for name, share in shares.items()}
        if walking_areas:
            shares[WALKING_AREAS] = sum(shares.values())
        return shares

    def _progress_as(self, progress):
        """Use ``progress`` as the ``progress`` of this object inside the block."""
        return self._with_attribute("progress", progress)

    @contextlib.contextmanager
    def _with_attribute(self, name, value):
        """Set the attribute ``name`` of this object to ``value`` inside the block."""
        kept = getattr(self, name)
        setattr(self, name, value)
        try:
            yield
        finally:
            setattr(self, name, kept)

    @staticmethod
    @logged("graph_type", "network_type", "simplify", count=False)
    def to_graph(
        nodes,
        edges,
        graph_type="igraph",
        direction="oneway",
        from_id_col="u",
        to_id_col="v",
        edge_id_col="id",
        node_id_col="id",
        force_bidirectional=False,
        network_type=None,
        retain_all=False,
        osmnx_compatible=True,
        pandana_weights=["length"],
        simplify=True,
        simplify_kwargs=None,
        progress=None,
        force_oneway=False,
    ):
        """
        Export OSM network to routable graph. Supported output graph types are:

          - "igraph" (default),
          - "networkx",
          - "pandarm",
          - "pandana" (deprecated, removed in pyrosm 1.0; use "pandarm")

        For walking, the output graph will be bidirectional by default
        (i.e. travel along the street is allowed to both directions). For driving
        and cycling, one-way streets are taken into account by default and the
        travel is restricted based on the rules in OSM data (the "oneway"
        attribute; cycling additionally honours "oneway:bicycle" so that
        contraflow cycling on one-way streets is modelled correctly). A network read
        with a ``custom_filter`` (network type ``"custom"``) follows the ``direction``
        column, as driving does: a way tagged ``oneway=yes`` (or ``-1``, or a roundabout)
        is one-way and every other way two-way; ``force_bidirectional=True`` makes every
        edge two-way, and ``force_oneway=True`` keeps every edge in the direction its
        way is drawn in, e.g. downstream for rivers. In the edges of
        ``get_network(..., indoor_elements=True)``, an escalator or moving walkway
        (``vertical`` "escalator" or "moving_walkway") tagged ``conveying=forward`` runs
        only in the direction its way is drawn in, and one tagged ``conveying=backward``
        only against it, whatever the network type; an edge across an area runs both
        ways, whatever its ``conveying`` tag; ``force_bidirectional`` and ``force_oneway`` override this.

        The graph is topologically simplified before export: interstitial degree-2
        nodes are removed and each intersection-to-intersection chain is collapsed into
        a single edge that keeps the full geometry, except where ``maxspeed`` or
        ``highway`` changes along it. This reduces the graph size while preserving
        routing distances and is equivalent to ``osmnx.simplification.simplify_graph``
        with ``edge_attrs_differ=["maxspeed", "highway"]``. Pass ``simplify=False`` to
        keep every segment of every way as its own edge.

        The export shows its progress as ``progress`` says: by default a bar on stderr
        once it has run 2 seconds, from 0 to 100 % with the step it is in (directing the
        edges, keeping the largest connected part, simplifying, building the graph) in
        its label, cleared at the end, or without a terminal one line with the time it
        took.

        Parameters
        ----------

        nodes : GeoDataFrame
            GeoDataFrame containing nodes of the road network.
            Note: Use `osm.get_network(nodes=True)` to retrieve both the nodes and edges.

        edges : GeoDataFrame
            GeoDataFrame containing the edges of the road network.

        graph_type : str
            Type of the output graph. Available graphs are:
              - "igraph" --> returns an igraph.Graph -object.
              - "networkx" --> returns a networkx.MultiDiGraph -object.
              - "pandarm" --> returns a pandarm.Network -object.
              - "pandana" --> returns a pandana.Network -object.
                (deprecated: pandana is unmaintained and incompatible with
                NumPy 2 on Windows; use "pandarm" instead. Removed in pyrosm
                1.0.)

        direction : str
            Name for the column containing information about the allowed driving directions

        from_id_col : str
            Name for the column having the from-node-ids of edges.

        to_id_col : str
            Name for the column having the to-node-ids of edges.

        edge_id_col : str
            Name for the column having the unique id for edges.

        node_id_col : str
            Name for the column having the unique id for nodes.

        force_bidirectional : bool
            If True, all edges will be created as bidirectional (allow travel to both directions).

        force_oneway : bool (default False)
            If True, every edge runs only from ``u`` to ``v``, in the direction its way
            is drawn in (the order of the way's nodes). The ``direction`` column is not
            read, so a way tagged ``oneway=-1`` runs in its drawn direction too, and the
            frames need no network type. Use it for networks drawn in the direction of
            flow, such as rivers, which OSM draws downstream::

                nodes, rivers = osm.get_network(
                    custom_filter='["waterway"="river"]', nodes=True
                )
                G = osm.to_graph(nodes, rivers, "networkx", force_oneway=True)
                upstream = networkx.ancestors(G, node_id)

            Cannot be combined with ``force_bidirectional``.

        network_type : str (optional)
            Network type for the given data. Determines how the graph will be constructed.
            If not given, the type that ``get_network`` recorded on the frames
            (``edges.attrs["network_type"]``) is used; pass it for frames that do not
            carry one, such as frames read from a file. By default, a bidirectional graph
            is created for walking, all and all_public, and a directed graph for driving,
            cycling and custom networks (oneway streets are taken into account; cycling
            additionally honours oneway:bicycle for contraflow). A ``'custom'`` network
            follows only the ``direction`` column and ``force_bidirectional``.
            Possible values are: 'walking', 'cycling', 'driving', 'driving+service', 'all',
            'all_public' and 'custom', plus the OSMnx names 'walk', 'bike', 'drive' and
            'drive_service'.

        retain_all : bool
            If True, return the entire graph even if it is not connected. Otherwise only
            its largest connected part is kept: the largest strongly connected part, in
            which every node can be reached from every other node, or with
            ``force_oneway`` the largest weakly connected part, whose nodes are joined
            by edges in either direction (for rivers, the largest river system).

        osmnx_compatible : bool (default True)
            if True, modifies the edge and node-attribute naming to be compatible with OSMnx
            (allows utilizing all OSMnx functionalities): the node/edge id is renamed to
            ``osmid``, the nodes get ``x``/``y`` from their geometry, in the CRS of the
            frames, in place of ``lon``/``lat``, and node ``tags`` are stored as a JSON
            string. The node ``osmid`` is the key of the node in the graph and is not
            repeated as a node attribute. The edges get OSMnx's ``oneway`` and
            ``reversed`` booleans, and the OSM text of the ``oneway`` tag is
            ``oneway_tag`` (see :func:`pyrosm.graphs.to_networkx`).
            NOTE: Only applicable with "networkx" graph type.

        pandana_weights : list
            Columns that are used as weights when exporting to Pandana graph. By default uses "length" column.

        simplify : bool (default True)
            If True, topologically simplify the graph before export: interstitial
            nodes that only carry geometry (degree-2 pass-throughs) are removed and
            each chain between intersections/endpoints is collapsed into a single edge
            that keeps the full geometry. A chain is not merged across a change of
            ``maxspeed`` or ``highway``, so each edge keeps one speed limit and one road
            class. Edge ``length`` (and, for pandana and pandarm graphs, the
            ``pandana_weights``) is summed along the chain, and so is a ``travel_time``
            column, as in OSMnx; the merged geometry runs from ``u`` to ``v``. Any other
            column that differs along the chain becomes a list, unless
            ``simplify_kwargs["edge_attr_aggs"]`` aggregates it (e.g.
            ``{"travel_time_s": sum}``, as OSMnx's ``edge_attr_aggs``) or
            ``simplify_kwargs["length_cols"]`` lists it to be summed. See
            ``pyrosm.graph_simplify.simplify_graph`` for details. If False, every segment
            of every way is its own edge.

        simplify_kwargs : dict (optional)
            Keyword arguments forwarded to ``pyrosm.graph_simplify.simplify_graph``
            when ``simplify=True``, e.g. ``edge_attrs_differ`` (the columns whose change
            stops a merge; ``None`` merges across every change, as OSMnx does by
            default), ``node_attrs_include`` (keep the nodes with a value for one of the listed node
            columns or tags as endpoints),
            ``remove_rings``, ``track_merged``, ``length_cols`` or ``edge_attr_aggs``.

        progress : bool | callable | None (default: None)
            `None` follows `pyrosm.enable_logging(progress=...)`, which is `True`
            unless set. `True` shows the bar, `False` nothing, and a callable is called
            as `progress(done, 100)` with the percentage of the export done, from 0 to
            100 and never back.
        """
        graph_type = validate_graph_type(graph_type)
        validate_progress(progress)

        if graph_type == "igraph":
            return to_igraph(
                nodes,
                edges,
                direction,
                from_id_col,
                to_id_col,
                node_id_col,
                force_bidirectional,
                network_type,
                retain_all,
                simplify=simplify,
                simplify_kwargs=simplify_kwargs,
                progress=progress,
                force_oneway=force_oneway,
            )
        elif graph_type == "networkx":
            return to_networkx(
                nodes,
                edges,
                direction,
                from_id_col,
                to_id_col,
                edge_id_col,
                node_id_col,
                force_bidirectional,
                network_type,
                retain_all,
                osmnx_compatible,
                simplify=simplify,
                simplify_kwargs=simplify_kwargs,
                progress=progress,
                force_oneway=force_oneway,
            )
        elif graph_type == "pandarm":
            return to_pandarm(
                nodes,
                edges,
                direction,
                from_id_col,
                to_id_col,
                node_id_col,
                force_bidirectional,
                network_type,
                retain_all,
                pandana_weights,
                simplify=simplify,
                simplify_kwargs=simplify_kwargs,
                progress=progress,
                force_oneway=force_oneway,
            )
        elif graph_type == "pandana":
            return to_pandana(
                nodes,
                edges,
                direction,
                from_id_col,
                to_id_col,
                node_id_col,
                force_bidirectional,
                network_type,
                retain_all,
                pandana_weights,
                simplify=simplify,
                simplify_kwargs=simplify_kwargs,
                progress=progress,
                force_oneway=force_oneway,
            )

    @property
    def in3d(self):
        """
        3D views of the data of this object, drawn by the
        `pyrosm3d <https://github.com/pyrosm/pyrosm3D>`__ package, which the ``3d``
        extra installs (``pip install "pyrosm[3d]"``)::

            osm = OSM("station.osm.pbf")
            osm.in3d.plot_indoor().show()     # floors, walls and the walking network
            osm.in3d.plot_network().show()    # the network with its indoor elements
            osm.in3d.to_html("station.html")  # a web page with a button for each level

        Each view reads what it draws with the reads of this object, such as
        :meth:`get_indoor_elements`, within its ``bounding_box``.

        Returns
        -------
        pyrosm3d.In3D
            The views of pyrosm3d for this object.

        Raises
        ------
        ImportError
            When pyrosm3d is not installed; the message has the command that installs
            it.
        """
        if importlib.util.find_spec("pyrosm3d") is None:
            raise ImportError(
                "OSM.in3d needs the pyrosm3d package, which draws the 3D views: "
                'install it with pip install "pyrosm[3d]".'
            )
        from pyrosm3d import In3D

        return In3D(self)

    @staticmethod
    def list_cache(filepath=None):
        """List the out-of-core engine's cached layer files -- the GeoParquet files that
        ``engine="out_of_core"`` reads write under ``<tempdir>/pyrosm/cache``.

        Parameters
        ----------

        filepath : str | os.PathLike (optional)
            A source PBF's path. A bare file name names both the file of that name in the
            working directory and the one ``get_data`` downloaded.
            When given, only the cached layers for that source PBF are listed; when ``None``
            (default) every cached file is listed.

        Returns
        -------
        list of str
            The cached files' paths.
        """
        from pyrosm.engine import cache

        return cache.list_files(filepath)

    @staticmethod
    def list_downloads():
        """List the PBF files downloaded by ``get_data`` in the default download directory
        (``<tempdir>/pyrosm``).

        Returns
        -------
        list of str
            The downloaded files' paths.
        """
        from pyrosm.utils.download import list_downloads

        return list_downloads()

    @staticmethod
    def clear_cache(filepath=None):
        """Remove the out-of-core engine's result cache -- the GeoParquet files that
        ``engine="out_of_core"`` reads write under ``<tempdir>/pyrosm/cache``.

        Parameters
        ----------

        filepath : str | os.PathLike (optional)
            A source PBF's path. A bare file name names both the file of that name in the
            working directory and the one ``get_data`` downloaded.
            When given, only the cached layers for that source PBF are removed; when ``None``
            (default) the whole cache is cleared.

        Returns
        -------
        int
            The number of cache files removed.
        """
        from pyrosm.engine import cache

        return cache.clear(filepath)

    @staticmethod
    def clear_downloads(filepath=None):
        """Remove PBF files downloaded or cropped into the default download directory
        (``<tempdir>/pyrosm``), with the partial files that interrupted downloads leave and
        the records kept beside crops. The result cache, the provider indexes and the
        bundled package datasets are left untouched.

        Parameters
        ----------

        filepath : str | os.PathLike (optional)
            A ``.osm.pbf`` or ``.osh.pbf`` file to remove, with its partial files: a path
            removes exactly that file, a bare file name the file of that name in the download
            directory. When ``None`` (default) every ``*.pbf`` file in the download directory
            is removed.

        Returns
        -------
        int
            The number of PBF and partial files removed.

        Raises
        ------
        ValueError
            If ``filepath`` does not name a ``.osm.pbf`` or ``.osh.pbf`` file.
        """
        from pyrosm.utils.download import clear_downloads

        return clear_downloads(filepath)

    def __getattribute__(self, name):
        # If node-gdf is requested convert to gdf before returning
        if name == "_nodes_gdf":
            return create_nodes_gdf(super(OSM, self).__getattribute__("_nodes"))
        return super(OSM, self).__getattribute__(name)
