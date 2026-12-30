"""Pydantic v2 schemas mirroring Go's gmaps.Entry and scrape job specs."""

from typing import Any

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator


class Address(BaseModel):
    model_config = ConfigDict(extra="ignore")

    borough: str = ""
    street: str = ""
    city: str = ""
    postal_code: str = ""
    state: str = ""
    country: str = ""


class LinkSource(BaseModel):
    model_config = ConfigDict(extra="ignore")

    link: str = ""
    source: str = ""


class Owner(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = ""
    name: str = ""
    link: str = ""


class Review(BaseModel):
    """One user review.

    ``gmaps.Review`` leaves its first six fields untagged, so ``encoding/json`` marshals them
    with their Go field names (``Name``, ``ProfilePicture``, ``Rating``, ``Description``,
    ``Images``, ``When``) while every later field uses a snake_case tag. The Python port builds
    these objects directly and never saw the PascalCase spelling, so validating Go-produced
    JSON here silently produced empty reviews. The aliases accept both spellings.
    """

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    name: str = Field(default="", validation_alias=AliasChoices("name", "Name"))
    profile_picture: str = Field(
        default="", validation_alias=AliasChoices("profile_picture", "ProfilePicture")
    )
    rating: int = Field(default=0, validation_alias=AliasChoices("rating", "Rating"))
    description: str = Field(
        default="", validation_alias=AliasChoices("description", "Description")
    )
    images: list[str] = Field(
        default_factory=list, validation_alias=AliasChoices("images", "Images")
    )
    when: str = Field(default="", validation_alias=AliasChoices("when", "When"))
    published_at: str | None = None


class Image(BaseModel):
    """``gmaps.Image``: a photo listed on the place page."""

    model_config = ConfigDict(extra="ignore")

    title: str = ""
    image: str = ""


class Option(BaseModel):
    """One ``About`` option as reported by Google's attribute panel."""

    model_config = ConfigDict(extra="ignore")

    name: str = ""
    enabled: bool = False
    values: list[str] = Field(default_factory=list)


class About(BaseModel):
    """An attribute group (accessibility, offerings, …) from the About tab."""

    model_config = ConfigDict(extra="ignore")

    id: str = ""
    name: str = ""
    options: list[Option] = Field(default_factory=list)


class PlaceEntry(BaseModel):
    """Canonical Pydantic representation of a scraped Google Maps place."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    search_query: str = ""
    input_id: str = ""
    link: str = ""
    cid: str = ""
    title: str = ""
    categories: list[str] = Field(default_factory=list)
    category: str = ""
    address: str = ""
    open_hours: dict[str, list[str]] = Field(default_factory=dict)
    popular_times: dict[str, dict[int, int]] = Field(default_factory=dict)
    web_site: str = ""
    phone: str = ""
    plus_code: str = ""
    review_count: int = 0
    review_rating: float = 0.0
    reviews_per_rating: dict[int, int] = Field(default_factory=dict)
    latitude: float = 0.0
    longitude: float = 0.0
    status: str = ""
    description: str = ""
    reviews_link: str = ""
    thumbnail: str = ""
    timezone: str = ""
    price_range: str = ""
    data_id: str = ""
    street_view_url: str = ""
    place_id: str = ""
    reservations: list[LinkSource] = Field(default_factory=list)
    order_online: list[LinkSource] = Field(default_factory=list)
    menu: LinkSource | None = None
    owner: Owner | None = None
    complete_address: Address = Field(default_factory=Address)
    images: list[Image] = Field(default_factory=list)
    about: list[About] = Field(default_factory=list)
    credit_cards_accepted: list[str] = Field(default_factory=list)
    user_reviews: list[Review] = Field(default_factory=list)
    user_reviews_extended: list[Review] = Field(default_factory=list)
    emails: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_longtitude(cls, data: Any) -> Any:
        if isinstance(data, dict) and "longitude" not in data and "longtitude" in data:
            copied = dict(data)
            copied["longitude"] = copied["longtitude"]
            return copied
        return data

    def to_raw_payload(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict for P2 raw_observations storage."""
        return self.model_dump(mode="json")


class ScrapeJobSpec(BaseModel):
    """Parameters describing a single Google Maps scrape job."""

    model_config = ConfigDict(extra="ignore")

    workspace_id: str
    keyword: str
    lang: str = "en"
    max_depth: int = Field(default=1, ge=1, le=100)
    fast_mode: bool = False
    extract_email: bool = False
    extract_extra_reviews: bool = False
    lat: float | None = None
    lon: float | None = None
    zoom: int = Field(default=15, ge=1, le=21)
    radius_meters: float | None = Field(default=None, gt=0)
    grid_bbox: str | None = None
    grid_cell_km: float = Field(default=1.0, gt=0)
    proxies: list[str] = Field(default_factory=list)
    timeout_seconds: int = Field(default=120, ge=10, le=3600)
