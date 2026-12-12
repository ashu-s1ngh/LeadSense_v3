import unicodedata
from itertools import pairwise

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, HttpUrl, StringConstraints, field_validator
from pydantic_core import PydanticCustomError
from datetime import datetime
from typing import Annotated, Literal, Optional

from app.core.url_security import is_public_https_url

# Sizes of the `leads.url` column and of the `title`, `source` and `author` columns.
URL_MAX_LENGTH = 255
TEXT_MAX_LENGTH = 255
TAG_MAX_LENGTH = 50
TAGS_MAX_COUNT = 20

# Unicode categories no lead text may hold: control (a NUL, a terminal escape, a tab or line break inside the text),
# format (direction overrides, zero-width characters, the byte order mark, the soft hyphen) and the two separators
# that many programs take for a line break (U+2028, U+2029).
REFUSED_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})

# The two format characters that real text is spelled with: the joiner makes one emoji of several (a family, a flag),
# the non-joiner is part of Persian and Indic words. Neither reorders text, breaks a line or tells a terminal anything.
# Each only between two other characters, where it does that work: so no text is made of them alone and looks empty,
# and none is padded with a run of them. Every other format character stays refused.
JOINERS = ("\N{ZERO WIDTH JOINER}", "\N{ZERO WIDTH NON-JOINER}")

def refuse_control_characters(text: str) -> str:
    # Stored text is shown in the dashboard and may be printed to a log or a terminal: a direction override shows it
    # reversed, a zero-width character makes it look empty, a line break forges a log line. Refused, not removed:
    # taking a character out can change what the text says.
    misplaced = text.startswith(JOINERS) or text.endswith(JOINERS) or any(one in JOINERS and other in JOINERS for one, other in pairwise(text))
    if misplaced or any(character not in JOINERS and unicodedata.category(character) in REFUSED_CATEGORIES for character in text):
        # No values in the message or its context: they would be repeated in the answer.
        raise PydanticCustomError("text_has_control_characters", "Text should not contain control or invisible formatting characters")
    return text

# Runs after the string's own checks, so it sees the text without its outer spaces and line ends (the first and the
# last character it judges are the ones that get stored), and never a text above the size limit.
PLAIN = AfterValidator(refuse_control_characters)

Text = Annotated[str, StringConstraints(min_length=1, max_length=TEXT_MAX_LENGTH), PLAIN]
Author = Annotated[str, StringConstraints(max_length=TEXT_MAX_LENGTH), PLAIN]
Tag = Annotated[str, StringConstraints(min_length=1, max_length=TAG_MAX_LENGTH), PLAIN]

class LeadCreate(BaseModel):
    # Lengths are checked after the outer spaces are removed.
    # Unknown fields are refused: a dropped field would look accepted to the caller.
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    title: Text
    url: HttpUrl
    source: Text
    author: Optional[Author] = None
    tech_stack: list[Tag] = Field(default=[], max_length=TAGS_MAX_COUNT)

    @field_validator("author")
    @classmethod
    def empty_author_is_none(cls, author: str | None) -> str | None:
        return author or None

    @field_validator("url")
    @classmethod
    def url_uses_https(cls, url: HttpUrl) -> HttpUrl:
        # A stored URL is shown as a link: over plain `http` the page behind it can be read or swapped on the way.
        if url.scheme != "https":
            raise PydanticCustomError("url_not_https", "URL should use the https scheme")
        return url

    @field_validator("url")
    @classmethod
    def url_has_no_credentials(cls, url: HttpUrl) -> HttpUrl:
        # A stored URL is shown as a link: a password would be published, and a user name
        # such as `github.com@` makes another host look like GitHub.
        if url.username is not None or url.password is not None:
            # No values in the message or its context: they would be repeated in the answer.
            raise PydanticCustomError("url_has_credentials", "URL should not contain a user name or password")
        return url

    @field_validator("url")
    @classmethod
    def url_is_public(cls, url: HttpUrl) -> HttpUrl:
        if not is_public_https_url(str(url)):
            raise PydanticCustomError("url_not_public", "URL should point to a public HTTPS host")
        return url

    @field_validator("url")
    @classmethod
    def url_fits_the_column(cls, url: HttpUrl) -> HttpUrl:
        # Measured after percent-encoding, because that is the text that gets stored.
        if len(str(url)) > URL_MAX_LENGTH:
            raise PydanticCustomError(
                "url_too_long",
                "URL should have at most {max_length} characters once encoded",
                {"max_length": URL_MAX_LENGTH},
            )
        return url


class ManualLeadCreate(LeadCreate):
    source: Text

    @field_validator("source")
    @classmethod
    def source_is_manual(cls, source: str) -> str:
        if source != "manual":
            raise PydanticCustomError("source_not_manual", "Source should be manual")
        return source


LEAD_STATUSES = Literal[
    "new", "qualified", "contacted", "replied", "booked", "proposal", "won", "lost", "archived"
]
OUTREACH_STATUSES = Literal["draft", "sent", "replied", "positive_reply", "bounced"]
OUTREACH_CHANNELS = Literal["email", "linkedin", "x_dm"]
NOTES_MAX_LENGTH = 2000


class LeadResponse(BaseModel):
    """A stored lead. Not derived from `LeadCreate`: reading a row must never fail on an input rule."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    url: str
    source: str
    author: Optional[str] = None
    tech_stack: list[str] = []
    comfort_score: int
    category: str = "ai_dev"
    confidence_tier: str = "medium_fit"
    score_rationale: list[str] = []
    status: str = "new"
    assigned_to_id: Optional[int] = None
    estimated_value: Optional[int] = None
    notes: Optional[str] = None
    contact_email: Optional[str] = None
    email_source: Optional[str] = None
    mx_verified: bool = False
    mx_checked_at: Optional[datetime] = None
    created_at: datetime
    updated_at: Optional[datetime] = None


class LeadUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    status: Optional[LEAD_STATUSES] = None
    assigned_to_id: Optional[int] = Field(default=None, ge=1)
    estimated_value: Optional[int] = Field(default=None, ge=0, le=10_000_000)
    notes: Optional[Annotated[str, StringConstraints(max_length=NOTES_MAX_LENGTH), PLAIN]] = None

class TeamMemberCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name: Annotated[str, StringConstraints(min_length=1, max_length=80), PLAIN]
    role: Annotated[str, StringConstraints(min_length=1, max_length=80), PLAIN] = "Account Lead"
    specialty: Annotated[str, StringConstraints(min_length=1, max_length=32), PLAIN] = "fullstack"
    initials: Annotated[str, StringConstraints(min_length=1, max_length=4), PLAIN]
    avatar_color: Annotated[str, StringConstraints(min_length=4, max_length=24), PLAIN] = "#17191c"


class TeamMemberResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    role: str
    specialty: str
    initials: str
    avatar_color: str
    is_active: bool = True
    assigned_count: int = 0
    contacted_count: int = 0
    proposal_count: int = 0
    won_count: int = 0
    pipeline_value: int = 0


class OutreachCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    member_id: Optional[int] = Field(default=None, ge=1)
    step_number: int = Field(default=1, ge=1, le=4)
    channel: OUTREACH_CHANNELS = "email"
    subject: Optional[Text] = None
    body: Optional[Annotated[str, StringConstraints(min_length=1, max_length=NOTES_MAX_LENGTH), PLAIN]] = None


class OutreachUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    status: Optional[OUTREACH_STATUSES] = None
    subject: Optional[Text] = None
    body: Optional[Annotated[str, StringConstraints(min_length=1, max_length=NOTES_MAX_LENGTH), PLAIN]] = None


class OutreachResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    lead_id: int
    member_id: Optional[int] = None
    step_number: int
    channel: str
    subject: str
    body: str
    status: str
    sent_at: Optional[datetime] = None
    replied_at: Optional[datetime] = None
    created_at: datetime


class ScanRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    source: str
    keyword: str
    status: str
    fetched_count: int
    saved_count: int
    skipped_count: int
    error_type: Optional[str] = None
    started_at: datetime
    finished_at: Optional[datetime] = None

ShortIcpText = Annotated[str, StringConstraints(min_length=1, max_length=200), PLAIN]
ALLOWED_RADAR_SOURCES = Literal[
    "product_hunt", "vc_funding", "show_hn", "reddit", "github", "youtube", "rss", "greenhouse"
]


class RadarConfigUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    industry: ShortIcpText = "B2B SaaS, AI tools"
    company_size: Annotated[str, StringConstraints(min_length=1, max_length=100), PLAIN] = "2-50 employees"
    offer: ShortIcpText = "Product videos & creative strategy"
    target_location: ShortIcpText = "India"
    enabled_sources: list[ALLOWED_RADAR_SOURCES] = Field(
        default_factory=lambda: ["product_hunt", "vc_funding", "show_hn", "reddit", "github"],
        max_length=10,
    )
    weight_gap: int = Field(default=40, ge=0, le=100)
    weight_recency: int = Field(default=30, ge=0, le=100)
    weight_fit: int = Field(default=20, ge=0, le=100)
    weight_contact: int = Field(default=10, ge=0, le=100)
    auto_tune: bool = True


class RadarConfigResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    industry: str
    company_size: str
    offer: str
    target_location: str
    enabled_sources: list[str]
    weight_gap: int
    weight_recency: int
    weight_fit: int
    weight_contact: int
    auto_tune: bool
    updated_at: datetime