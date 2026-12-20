"""The agent's input and output contract: what the UI sends to query() and what it gets back.

Coordinates are [longitude, latitude] (GeoJSON order) everywhere, and geometries are standard
GeoJSON ("Point", "Polygon", ...). The README for the UI explains every field.
"""
from typing import Annotated, Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from graph_tools import RegionNode

Longitude = Annotated[float, Field(ge=-180, le=180)]
Latitude = Annotated[float, Field(ge=-90, le=90)]
Position = tuple[Longitude, Latitude]


# --- Input -----------------------------------------------------------------------------------

class GeoLocationIn(BaseModel):
    """The user's map selection: a point (with an optional radius) or a polygon."""
    model_config = ConfigDict(extra="forbid")

    type: Literal["Point", "Polygon"]
    coordinates: Any
    radius_m: Optional[float] = Field(default=None, gt=0)

    @field_validator("type", mode="before")
    @classmethod
    def _standard_case(cls, v):
        return {"point": "Point", "polygon": "Polygon"}.get(str(v).lower(), v)   # accept "point" too

    @field_validator("coordinates")
    @classmethod
    def _shape(cls, v, info):
        kind = info.data.get("type")
        if kind == "Point":
            if not (isinstance(v, (list, tuple)) and len(v) == 2):
                raise ValueError("a Point needs [longitude, latitude]")
            _check(v)
        elif kind == "Polygon":
            if not (isinstance(v, list) and v and all(isinstance(r, list) for r in v)):
                raise ValueError("a Polygon needs a list of rings: [[[lon, lat], ...]]")
            for ring in v:
                if len(ring) < 4 or list(ring[0]) != list(ring[-1]):
                    raise ValueError("each ring needs at least 4 positions, the first and last equal")
                for p in ring:
                    _check(p)
        return v


def _check(p) -> None:
    lon, lat = float(p[0]), float(p[1])
    if not (-180 <= lon <= 180 and -90 <= lat <= 90):
        raise ValueError(f"[{lon}, {lat}] is not a [longitude, latitude] position")


class ChatTurn(BaseModel):
    query: str
    response: dict = Field(default_factory=dict)   # a previous result, as query() returned it


class QueryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text_prompt: str = Field(min_length=1)
    geo_location: Optional[GeoLocationIn] = None
    chat_history: list[ChatTurn] = Field(default_factory=list)


# --- Output ----------------------------------------------------------------------------------

class Geometry(BaseModel):
    type: Literal["Point", "Polygon", "MultiPolygon", "LineString", "MultiLineString"]
    coordinates: list


class PlaceOut(BaseModel):
    number: int                         # the [n] the answer cites; also what "tell me about number n" uses
    id: str                             # the graph id; stable for follow-ups
    label: str
    kind: str                           # place type: town, city, state (oblast), country, road, ...
    role: Literal["primary", "context"] # primary = discussed in the answer; context = found, on the map only
    geometry: Geometry                  # a Point, [lon, lat]
    shape: Optional[Geometry] = None    # the outline (simplified), for the places the question is about
    why: str = ""                       # one line of data: why it's in the result
    uncertain: Optional[str] = None     # the graph's point may be wrong, and why
    sources: list[str] = Field(default_factory=list)   # paragraph pointers, best first


class EntityOut(BaseModel):
    id: str
    type: str                           # PER / ORG
    role: Optional[str] = None          # acts / acted_on / mutual, relative to what was asked
    records: int = 0


class CitationOut(BaseModel):
    id: str                             # "S2", "L1" as written in the answer
    pointer: str                        # "TEXT_<id>": get_source_text(pointer) gives the paragraph
    article: str
    section: Optional[str] = None
    spans: list[list[int]] = Field(default_factory=list)   # the entities' positions in the paragraph
    date: Optional[str] = None          # the graph with dates: the passage's date in words, e.g. "24 February 2022"


class MapHint(BaseModel):
    bbox: Optional[list[float]] = None  # [west, south, east, north] to zoom to: the asked places, else the discussed
    highlight: list[int] = Field(default_factory=list)   # place numbers the answer discusses
    showing: Literal["all", "discussed"] = "all"         # which places geo_locations holds (P2-65)
    not_shown: int = 0                  # places found but left off the map (e.g. a drill-down's context)


class Alternative(BaseModel):
    id: str
    type: str


class Meta(BaseModel):
    question_type: str
    understood_as: Optional[str] = None # a follow-up written out as the complete question that was answered
    area: Optional[dict] = None         # the marked area the question was about, for the next follow-up
    model: Optional[str] = None         # the model that answered (the last LLM call)
    llm_calls: int = 0
    cost_usd: float = 0.0
    seconds: float = 0.0
    search: Literal["normal", "deeper"] = "normal"   # "deeper": this answer came from "dig deeper" (P2-82)


class DigDeeper(BaseModel):
    """The agent offers a deeper search: the answer was incomplete and the corpus has more text to read (P2-82)."""
    prompt: str = "Dig deeper"          # send this as the next question (with the chat history) to run it
    question: str                       # the question it will dig into
    about: list[str] = Field(default_factory=list)   # the subjects whose articles it will read
    note: str = ""                      # one line for the user: what it does


class Result(BaseModel):
    answer: str                         # with citation marks: [3] = place 3, [S2] / [L1] = a passage in citations
    answer_plain: str = ""              # the same text without the marks, for showing it plain
    status: Literal["answered", "no_data", "out_of_scope", "llm_failed"]
    grounded: bool                      # False: no graph data; the answer is the LLM's own (with a disclaimer)
    shape: str                          # list / fact / drilldown / explain
    geo_locations: list[PlaceOut] = Field(default_factory=list)
    regions: list[RegionNode] = Field(default_factory=list)
    entities: list[EntityOut] = Field(default_factory=list)
    citations: list[CitationOut] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)   # pointers of everything the answer cites
    map: MapHint = Field(default_factory=MapHint)
    follow_ups: list[str] = Field(default_factory=list)
    dig_deeper: Optional[DigDeeper] = None   # never set by query(): pipeline deep_dive="later" only (P2-82)
    did_you_mean: list[Alternative] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    meta: Meta
