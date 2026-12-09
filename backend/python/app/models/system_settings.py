import datetime
from collections import Counter
from enum import Enum
from typing import Any
from uuid import UUID, uuid4

from pydantic import EmailStr, field_validator
from sqlalchemy import JSON, DateTime
from sqlalchemy.types import TypeDecorator
from sqlmodel import Column, Field, SQLModel

from app.utilities.utils import validate_phone

from .base import BaseModel

# Default settings constants (should only be defined here)
DEFAULT_BOXES_PER_CAR = 10
DEFAULT_DROPOFF_MINUTES = 3
DEFAULT_CHILDREN_PER_BOX = 2


def _validate_delivery_types(v: list[str]) -> list[str]:
    """Delivery types must be non-empty, unique, and not blank."""
    normalized = [item.strip() for item in v]
    if not normalized or any(not item for item in normalized):
        raise ValueError("delivery_types must include at least one non-empty value")
    if len(set(normalized)) != len(normalized):
        raise ValueError("delivery_types cannot contain duplicates")
    return normalized


class ImportFieldDataType(str, Enum):
    """How an import column is validated. Values are what the admin sees."""

    TEXT = "Text"
    ADDRESS = "Address"
    NUMBER = "Number"
    PHONE = "Phone Number"
    EMAIL = "Email"
    YES_NO = "Yes/No"


# Fields the importer cannot work without, and the exact set it has always
# rejected rows for: ``contact_name`` and ``phone_primary`` are non-nullable on
# Location and carry the duplicate rule, ``address`` is what gets geocoded, and
# ``delivery_group`` groups the roster. These stay required no matter what the
# stored config says.
#
# ``num_children`` is deliberately absent. The box count derives from it, but
# Location defaults it to 0 and a roster with a blank children cell imports
# today -- making it required here would reject files that currently work.
LOCKED_IMPORT_FIELD_KEYS = frozenset(
    {
        "contact_name",
        "address",
        "phone_primary",
        "delivery_group",
    }
)


class ImportField(SQLModel):
    """One column an admin expects to find in an imported spreadsheet.

    Built-in fields map onto real ``Location`` columns; custom ones are keyed
    into ``Location.custom_fields`` and carried through to the Validate step.
    """

    key: str = Field(min_length=1, max_length=100)
    label: str = Field(min_length=1, max_length=100)
    data_type: ImportFieldDataType = ImportFieldDataType.TEXT
    required: bool = False
    # Which delivery types this column applies to. Empty means all of them,
    # so a config written before a new type existed keeps working.
    delivery_types: list[str] = Field(default_factory=list)
    # Built-ins back a Location column and cannot be deleted or un-required.
    builtin: bool = False

    @field_validator("required")
    @classmethod
    def lock_required(cls, v: bool, info: Any) -> bool:
        return True if info.data.get("key") in LOCKED_IMPORT_FIELD_KEYS else v


def default_import_fields() -> list[ImportField]:
    """The columns the importer has always expected, as editable config."""
    return [
        ImportField(
            key="contact_name",
            label="School Name / Last Name",
            data_type=ImportFieldDataType.TEXT,
            required=True,
            builtin=True,
        ),
        ImportField(
            key="guardian_name",
            label="Guardian Name",
            data_type=ImportFieldDataType.TEXT,
            required=False,
            builtin=True,
        ),
        ImportField(
            key="address",
            label="Address",
            data_type=ImportFieldDataType.ADDRESS,
            required=True,
            builtin=True,
        ),
        ImportField(
            key="delivery_group",
            label="Delivery Group",
            data_type=ImportFieldDataType.TEXT,
            required=True,
            builtin=True,
        ),
        ImportField(
            key="phone_primary",
            label="Phone Number",
            data_type=ImportFieldDataType.PHONE,
            required=True,
            builtin=True,
        ),
        ImportField(
            key="phone_secondary",
            label="Secondary Phone Number",
            data_type=ImportFieldDataType.PHONE,
            required=False,
            builtin=True,
        ),
        ImportField(
            key="num_children",
            label="Number of Children",
            data_type=ImportFieldDataType.NUMBER,
            required=False,
            builtin=True,
        ),
        ImportField(
            key="dietary_restrictions",
            label="Food Restrictions",
            data_type=ImportFieldDataType.TEXT,
            required=False,
            builtin=True,
        ),
        ImportField(
            key="halal",
            label="Halal?",
            data_type=ImportFieldDataType.YES_NO,
            required=False,
            builtin=True,
        ),
    ]


def _validate_import_fields(v: list[ImportField]) -> list[ImportField]:
    """Keys must be unique, and every built-in must still be present."""
    keys = [f.key for f in v]
    duplicates = {key for key, count in Counter(keys).items() if count > 1}
    if duplicates:
        raise ValueError(
            f"import_fields cannot contain duplicate keys: {sorted(duplicates)}"
        )
    missing = {f.key for f in default_import_fields()} - set(keys)
    if missing:
        raise ValueError(
            f"import_fields cannot drop built-in columns: {sorted(missing)}"
        )
    return v


class ImportFieldListType(TypeDecorator[list[ImportField]]):
    """Persist ``list[ImportField]`` in a JSON column."""

    impl = JSON
    cache_ok = True

    def process_bind_param(
        self, value: list[ImportField] | None, _dialect: Any
    ) -> list[dict[str, Any]] | None:
        if value is None:
            return None
        return [ImportField.model_validate(f).model_dump(mode="json") for f in value]

    def process_result_value(
        self, value: Any, _dialect: Any
    ) -> list[ImportField] | None:
        if value is None:
            return None
        return [ImportField.model_validate(f) for f in value]


class EmailReminder(SQLModel):
    """A single reminder email configuration.

    Each reminder fires ``days_before`` days ahead of a route's drive date, at its
    own ``time`` — so admins can set, e.g., a day-before reminder at 9 AM and a
    same-day reminder at 11 AM.
    """

    days_before: int = Field(ge=0)
    time: datetime.time


class EmailReminderListType(TypeDecorator[list[EmailReminder]]):
    """Persist ``list[EmailReminder]`` in a JSON column.

    The stdlib JSON serializer can't encode ``datetime.time``, so each reminder is
    round-tripped through pydantic's JSON-mode dump (``time`` -> ``"HH:MM:SS"``)
    when binding and re-validated when loading.
    """

    impl = JSON
    cache_ok = True

    def process_bind_param(
        self, value: list[EmailReminder] | None, _dialect: Any
    ) -> list[dict[str, Any]] | None:
        if value is None:
            return None
        return [EmailReminder.model_validate(r).model_dump(mode="json") for r in value]

    def process_result_value(
        self, value: Any, _dialect: Any
    ) -> list[EmailReminder] | None:
        if value is None:
            return None
        return [EmailReminder.model_validate(r) for r in value]


class SystemSettingsBase(SQLModel):
    """Shared fields between table and API models"""

    route_start_time: datetime.time | None = Field(default=None)
    warehouse_location: str | None = Field(default=None, min_length=1)
    warehouse_longitude: float | None = None
    warehouse_latitude: float | None = None
    import_column_map: dict[str, str] | None = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )
    # Must be >= 1: a car that holds no boxes can't hold a route, so zero is
    # rejected here rather than surfacing as an unusable capacity at generation.
    boxes_per_car: int = Field(default=DEFAULT_BOXES_PER_CAR, ge=1)
    dropoff_minutes: int = Field(default=DEFAULT_DROPOFF_MINUTES, ge=0)
    # Must be >= 1: box counts are derived as ceil(num_children / children_per_box),
    # so a zero divisor is invalid (see app.utilities.boxes.compute_boxes).
    children_per_box: int = Field(default=DEFAULT_CHILDREN_PER_BOX, ge=1)
    contact_name: str | None = Field(default=None, min_length=1, max_length=255)
    contact_phone: str | None = Field(default=None, min_length=1, max_length=100)
    # The number drivers call for help mid-delivery. Distinct from
    # contact_phone, which is the org's public number in the email footer.
    support_phone: str | None = Field(default=None, min_length=1, max_length=100)
    f4k_wr_instagram: str | None = Field(default=None, min_length=1, max_length=255)
    f4k_wr_facebook: str | None = Field(default=None, min_length=1, max_length=255)
    f4k_wr_twitter: str | None = Field(default=None, min_length=1, max_length=255)
    f4k_wr_email: EmailStr | None = Field(default=None)
    f4k_wr_website: str | None = Field(default=None, min_length=1, max_length=255)
    f4k_wr_address: str | None = Field(default=None, min_length=1, max_length=255)
    email_reminders: list[EmailReminder] = Field(
        default_factory=lambda: [
            EmailReminder(days_before=1, time=datetime.time(9, 0, 0))
        ],
        sa_column=Column(EmailReminderListType, nullable=False),
    )
    # The default lives here and nowhere else: it applies only when a settings
    # row is created. Every other code path must read the configured list off
    # the (always-present) row rather than reaching for a fallback constant.
    # Family first, per the import frames. This is display order everywhere the
    # list is rendered, and it only applies to a settings row being created —
    # an existing row keeps whatever order it was configured with.
    delivery_types: list[str] = Field(
        default_factory=lambda: ["Family", "School"],
        sa_column=Column(JSON, nullable=False),
    )
    import_fields: list[ImportField] = Field(
        default_factory=default_import_fields,
        sa_column=Column(ImportFieldListType, nullable=False),
    )

    @field_validator("contact_phone", "support_phone")
    @classmethod
    def validate_contact_phone(cls, v: str | None) -> str | None:
        """Validate a configured phone number."""
        if v is None:
            return None
        return validate_phone(v)

    @field_validator("delivery_types")
    @classmethod
    def validate_delivery_types(cls, v: list[str]) -> list[str]:
        """Delivery types must be non-empty, unique, and not blank."""
        return _validate_delivery_types(v)

    @field_validator("import_fields")
    @classmethod
    def validate_import_fields(cls, v: list[ImportField]) -> list[ImportField]:
        return _validate_import_fields(v)


class SystemSettings(SystemSettingsBase, BaseModel, table=True):
    """Database table model"""

    __tablename__ = "system_settings"

    system_settings_id: UUID = Field(default_factory=uuid4, primary_key=True)

    # How far the route-reminder job has sent: each run covers reminder times
    # from here up to now and then moves this forward, so a retried or repeated
    # call never emails the same reminder twice. Internal, so not on Read.
    reminders_sent_through: datetime.datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class SystemSettingsCreate(SystemSettingsBase):
    """Create request model"""

    pass


class SystemSettingsRead(SystemSettingsBase):
    """Read response model"""

    system_settings_id: UUID


class OrgContactRead(SQLModel):
    """Smaller response object for callers that shouldn't see all settings
    (driver screens, error pages)."""

    contact_name: str | None
    contact_phone: str | None


class DeliveryTypeRename(SQLModel):
    """Request body for renaming a configured delivery type.

    Rename is a distinct operation from the list-replacing PATCH: it preserves
    the type's identity, cascading the new name onto every location (active or
    not) that references the old one. A plain PATCH that swaps a name looks like
    a remove + add and is blocked by the in-use guard, so renames must come
    through here.
    """

    old_name: str = Field(min_length=1, max_length=100)
    new_name: str = Field(min_length=1, max_length=100)


class SystemSettingsUpdate(SQLModel):
    """Update request model - all optional"""

    route_start_time: datetime.time | None = Field(default=None)
    warehouse_location: str | None = Field(default=None, min_length=1)
    warehouse_longitude: float | None = None
    warehouse_latitude: float | None = None
    import_column_map: dict[str, str] | None = Field(default=None)
    boxes_per_car: int | None = Field(default=None, ge=1)
    dropoff_minutes: int | None = Field(default=None, ge=0)
    children_per_box: int | None = Field(default=None, ge=1)
    contact_name: str | None = Field(default=None, min_length=1, max_length=255)
    contact_phone: str | None = Field(default=None, min_length=1, max_length=100)
    support_phone: str | None = Field(default=None, min_length=1, max_length=100)
    f4k_wr_instagram: str | None = Field(default=None, min_length=1, max_length=255)
    f4k_wr_facebook: str | None = Field(default=None, min_length=1, max_length=255)
    f4k_wr_twitter: str | None = Field(default=None, min_length=1, max_length=255)
    f4k_wr_email: EmailStr | None = Field(default=None)
    f4k_wr_website: str | None = Field(default=None, min_length=1, max_length=255)
    f4k_wr_address: str | None = Field(default=None, min_length=1, max_length=255)
    email_reminders: list[EmailReminder] | None = Field(default=None)
    delivery_types: list[str] | None = Field(default=None)
    import_fields: list[ImportField] | None = Field(default=None)

    @field_validator(
        "boxes_per_car", "dropoff_minutes", "children_per_box", mode="before"
    )
    @classmethod
    def reject_null(cls, v: Any) -> Any:
        """Omit to leave unchanged; null would violate the NOT NULL column."""
        if v is None:
            raise ValueError("This field is required")
        return v

    @field_validator("contact_phone", "support_phone")
    @classmethod
    def validate_contact_phone(cls, v: str | None) -> str | None:
        """Validate a configured phone number."""
        if v is None:
            return None
        return validate_phone(v)

    @field_validator("delivery_types")
    @classmethod
    def validate_delivery_types(cls, v: list[str] | None) -> list[str] | None:
        """Delivery types must be non-empty, unique, and not blank when updated."""
        if v is None:
            return None
        return _validate_delivery_types(v)

    @field_validator("import_fields")
    @classmethod
    def validate_import_fields(
        cls, v: list[ImportField] | None
    ) -> list[ImportField] | None:
        if v is None:
            return None
        return _validate_import_fields(v)
