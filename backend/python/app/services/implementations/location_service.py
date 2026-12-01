import asyncio
import logging
import os
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from io import BytesIO
from typing import TYPE_CHECKING, Any, Literal, TypeGuard, TypeVar
from uuid import UUID

import pandas as pd
from fastapi import UploadFile
from sqlalchemy import and_, case, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlmodel import col, select

from app.models.driver import Driver
from app.models.enum import (
    LocationStatusEnum,
    NotePermission,
)
from app.models.location import (
    AlertCode,
    ChangedEntry,
    ChangedFieldBool,
    ChangedFieldOptInt,
    ChangedFieldOptStr,
    ChangedFieldStr,
    DuplicateGroup,
    Location,
    LocationCreate,
    LocationDetailRead,
    LocationImportEntry,
    LocationImportPreview,
    LocationImportResult,
    LocationImportRow,
    LocationRead,
    NetNewEntry,
    StaleEntry,
    ValidatedLocationImportEntry,
)
from app.models.location_group import LocationGroup
from app.models.note import Note
from app.models.note_chain import NoteChain
from app.models.route import Route
from app.models.route_group import RouteGroup
from app.models.route_snapshot import RouteSnapshot
from app.models.route_stop import RouteStop
from app.models.route_stop_snapshot import RouteStopSnapshot
from app.models.system_settings import ImportField
from app.models.user import User
from app.schemas.pagination import PaginatedResponse, PaginationParams
from app.services.implementations.location_import_validation import (
    collect_field_alerts,
    entry_match_key,
    find_duplicate_index_groups,
    is_blank,
    is_same_location,
    location_match_key,
    matching_fields,
    present_str,
    try_normalize_phone,
)
from app.utilities.boxes import compute_boxes, resolve_children_per_box
from app.utilities.datetime_utils import today_local
from app.utilities.google_maps_client import GeocodeResult, GoogleMapsClient
from app.utilities.pagination import paginate_query
from app.utilities.route_ordering import route_name_order_by
from app.utilities.search import phone_match, text_match

if TYPE_CHECKING:
    from app.services.implementations.system_settings_service import (
        SystemSettingsService,
    )

# Allowed file extensions for location import files
ALLOWED_EXTENSIONS = {".csv", ".xlsx"}

MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB


class InvalidDeliveryTypeError(ValueError):
    """Raised when a delivery type is not configured in system settings."""


class GeocodingError(ValueError):
    """Raised when an address can't be resolved to a house we can deliver to.

    Its own type so the router can answer 400 with the reason — an address we
    can't route to is the caller's input, not a server fault, and as a bare
    ValueError it surfaced as a 500."""


@dataclass
class ImportPlan:
    """What a given import file would do to the roster.

    Deliberately holds domain objects rather than the wire models: the matched
    rows come with the Location they matched, so applying a plan is a straight
    field copy with nothing to unwrap. The old/new pairs the Review screen
    shows are rendered from this, not the other way round.

    `geocode_by_address` is keyed on the entry's (already formatted) address so
    the apply path can reuse what planning geocoded rather than paying for the
    same lookups twice.
    """

    success: bool
    rows: list[LocationImportRow]
    duplicate_groups: list[DuplicateGroup]
    net_new: list[tuple[int, ValidatedLocationImportEntry]]
    stale: list[Location]
    changed: list[tuple[int, ValidatedLocationImportEntry, Location]]
    geocode_by_address: dict[str, GeocodeResult]


# How many referencing routes to name in a LocationInUseError message.
IN_USE_SAMPLE_SIZE = 5

T = TypeVar("T")


def resolve_optional(new: T | None, current: T) -> T:
    """The value an import row would leave on a field it may not speak to.

    A blank cell parses to None, and so does a column the admin never mapped:
    the two are indistinguishable, so neither can mean "clear this". None
    therefore carries no information and the stored value stands. Change
    detection and the applier both go through here so they cannot disagree
    about what a blank cell means.
    """
    return current if new is None else new


class LocationInUseError(Exception):
    """Raised when deleting a location that route stops still reference.

    Deliberately not a ValueError: the router maps ValueError to 404 and
    this to 409. Deleting would otherwise fail at the FK
    (route_stops.location_id has no ON DELETE action) with a raw 500."""


class LocationService:
    """Service for managing delivery locations with geocoding support"""

    def __init__(
        self,
        logger: logging.Logger,
        google_maps_client: GoogleMapsClient,
        system_settings_service: "SystemSettingsService",
    ):
        self.logger = logger
        self.google_maps_service = google_maps_client
        self.system_settings_service = system_settings_service

    async def get_location_by_id(
        self, session: AsyncSession, location_id: UUID
    ) -> Location:
        """Get location by ID - returns SQLModel instance.

        Eager-loads location_group so LocationRead.location_group_name can be
        accessed without an (illegal) async lazy load.
        """
        try:
            statement = (
                select(Location)
                .where(Location.location_id == location_id)
                .options(selectinload(Location.location_group))  # type: ignore[arg-type]
            )
            result = await session.execute(statement)
            location = result.scalars().first()

            if not location:
                raise ValueError(f"Location with id {location_id} not found")

            return location
        except Exception as e:
            self.logger.error(f"Failed to get location by id: {e!s}")
            raise e

    async def get_location_read_by_id(
        self, session: AsyncSession, location_id: UUID
    ) -> LocationRead:
        """Get a LocationRead with derived status populated.

        Wraps get_location_by_id with single-row batched lookups so the
        response includes status, assigned route, and delivery aggregates.
        Use this from routers that respond with LocationRead.
        """
        location = await self.get_location_by_id(session, location_id)
        ids = [location_id]
        future_set = await self.load_has_future_route_set(session, ids)
        assigned = await self.load_assigned_routes(session, ids)
        aggregates = await self.load_delivery_aggregates(session, ids)
        latest_notes = await self.load_latest_notes(session, [location.note_chain_id])
        total, last_date = aggregates.get(location_id, (0, None))
        return self._to_read(
            location,
            has_future_route=location_id in future_set,
            assigned_route=assigned.get(location_id),
            last_delivery_date=last_date,
            total_deliveries=total,
            latest_note=(
                latest_notes.get(location.note_chain_id)
                if location.note_chain_id
                else None
            ),
        )

    async def get_location_detail_by_id(
        self, session: AsyncSession, location_id: UUID
    ) -> LocationDetailRead:
        """LocationRead plus the address side panel's extras."""
        read = await self.get_location_read_by_id(session, location_id)
        location = await self.get_location_by_id(session, location_id)

        # Same "delivered" rule as load_delivery_aggregates, so this year's
        # count can never exceed the lifetime total.
        year_start = date(today_local().year, 1, 1)
        deliveries_this_year = (
            await session.execute(
                select(func.count())
                .select_from(RouteStop)
                .join(
                    RouteStopSnapshot,
                    RouteStopSnapshot.route_stop_id == RouteStop.route_stop_id,  # type: ignore[arg-type]
                )
                .join(Route, Route.route_id == RouteStop.route_id)  # type: ignore[arg-type]
                .join(
                    RouteGroup,
                    RouteGroup.route_group_id == Route.route_group_id,  # type: ignore[arg-type]
                )
                .where(RouteStop.location_id == location_id)
                .where(RouteGroup.drive_date >= year_start)
            )
        ).scalar_one()

        # Completed = frozen route, as in RouteService.get_suggested_driver.
        driver_row = (
            await session.execute(
                select(User.first_name, User.last_name)
                .select_from(RouteStop)
                .join(Route, Route.route_id == RouteStop.route_id)  # type: ignore[arg-type]
                .join(RouteSnapshot, RouteSnapshot.route_id == Route.route_id)  # type: ignore[arg-type]
                .join(
                    RouteGroup,
                    RouteGroup.route_group_id == Route.route_group_id,  # type: ignore[arg-type]
                )
                .join(Driver, Driver.driver_id == Route.driver_id)  # type: ignore[arg-type]
                .join(User, User.user_id == Driver.user_id)  # type: ignore[arg-type]
                .where(RouteStop.location_id == location_id)
                .group_by(col(Route.driver_id), User.first_name, User.last_name)
                .order_by(
                    func.count().desc(),
                    func.max(RouteGroup.drive_date).desc(),
                )
                .limit(1)
            )
        ).first()

        children_per_box = await resolve_children_per_box(session)
        return LocationDetailRead(
            **read.model_dump(exclude={"status"}),
            updated_at=location.updated_at,
            num_boxes=compute_boxes(location.num_children, children_per_box),
            deliveries_this_year=deliveries_this_year,
            most_assigned_driver=(
                f"{driver_row.first_name} {driver_row.last_name}"
                if driver_row
                else None
            ),
        )

    async def get_locations(
        self,
        session: AsyncSession,
        pagination: PaginationParams,
        delivery_type: list[str] | None = None,
        status_filter: list[LocationStatusEnum] | None = None,
        location_group_id: list[UUID] | None = None,
        search: str | None = None,
        sort_by: Literal["last_delivery", "status"] | None = None,
        order: Literal["asc", "desc"] = "asc",
    ) -> PaginatedResponse[LocationRead]:
        """Get paginated locations.

        Returns LocationRead objects with the derived ``status`` populated.
        Surfaces every location (no implicit ACTIVE-only filter); the
        three-state status (Active / Unscheduled / Inactive) is computed
        from in_roster + whether the location appears in a present/future
        route. Callers can narrow via the optional ``status_filter`` and
        ``delivery_type`` and ``location_group_id`` query params.

        ``search`` filters (case-insensitive substring) on every text column
        the Addresses table shows — address/postal code, location and contact
        and guardian names, food restrictions, and delivery group — plus the
        phone numbers by digits. Applied before pagination.

        ``sort_by``/``order`` sort before pagination, so a sort spans every
        page. Without ``sort_by``, newest locations come first.
        """
        try:
            statement = select(Location).options(
                selectinload(Location.location_group)  # type: ignore[arg-type]
            )
            today = today_local()
            # This location has a stop in a route whose group's drive_date is
            # today/future AND the route isn't yet frozen — the same rule as
            # load_has_future_route_set, which drives LocationRead.status.
            is_scheduled = (
                select(1)
                .select_from(RouteStop)
                .join(Route, Route.route_id == RouteStop.route_id)  # type: ignore[arg-type]
                .join(
                    RouteGroup,
                    RouteGroup.route_group_id == Route.route_group_id,  # type: ignore[arg-type]
                )
                .outerjoin(
                    RouteSnapshot,
                    RouteSnapshot.route_id == Route.route_id,  # type: ignore[arg-type]
                )
                .where(RouteStop.location_id == Location.location_id)
                .where(RouteGroup.drive_date >= today)
                .where(col(RouteSnapshot.route_id).is_(None))
                .exists()
            )

            if delivery_type:
                statement = statement.where(
                    Location.delivery_type.in_(delivery_type)  # type: ignore[attr-defined]
                )

            if location_group_id:
                statement = statement.where(
                    col(Location.location_group_id).in_(location_group_id)
                )

            if search and search.strip():
                term = search.strip()
                # Every text column the Addresses table shows, so what a reader
                # sees in a cell is something they can type into the box. The
                # delivery group is matched via a correlated subquery rather
                # than a join, so the outer query stays one row per location.
                group_name = (
                    select(LocationGroup.name)
                    .where(
                        LocationGroup.location_group_id == Location.location_group_id
                    )
                    .scalar_subquery()
                )
                predicates = [
                    text_match(
                        term,
                        col(Location.address),
                        col(Location.name),
                        col(Location.contact_name),
                        col(Location.guardian_name),
                        col(Location.dietary_restrictions),
                        group_name,
                    )
                ]
                phones = phone_match(
                    term, col(Location.phone_primary), col(Location.phone_secondary)
                )
                if phones is not None:
                    predicates.append(phones)
                statement = statement.where(or_(*predicates))

            if status_filter:
                status_conditions: list[Any] = []
                if LocationStatusEnum.ACTIVE in status_filter:
                    status_conditions.append(is_scheduled)
                if LocationStatusEnum.UNSCHEDULED in status_filter:
                    status_conditions.append(
                        and_(col(Location.in_roster).is_(True), ~is_scheduled)
                    )
                if LocationStatusEnum.INACTIVE in status_filter:
                    status_conditions.append(
                        and_(col(Location.in_roster).is_(False), ~is_scheduled)
                    )
                if status_conditions:
                    statement = statement.where(or_(*status_conditions))

            if sort_by is None:
                statement = statement.order_by(
                    col(Location.created_at).desc(), col(Location.location_id)
                )
            else:
                sort_expr: Any
                if sort_by == "status":
                    # Mirrors LocationRead.status.
                    sort_expr = case(
                        (is_scheduled, LocationStatusEnum.ACTIVE.value),
                        (
                            col(Location.in_roster).is_(True),
                            LocationStatusEnum.UNSCHEDULED.value,
                        ),
                        else_=LocationStatusEnum.INACTIVE.value,
                    )
                else:
                    # Same definition as load_delivery_aggregates: the latest
                    # drive date among this location's completed stops.
                    sort_expr = (
                        select(func.max(RouteGroup.drive_date))
                        .select_from(RouteStop)
                        .join(
                            RouteStopSnapshot,
                            RouteStopSnapshot.route_stop_id == RouteStop.route_stop_id,  # type: ignore[arg-type]
                        )
                        .join(Route, Route.route_id == RouteStop.route_id)  # type: ignore[arg-type]
                        .join(
                            RouteGroup,
                            RouteGroup.route_group_id == Route.route_group_id,  # type: ignore[arg-type]
                        )
                        .where(RouteStop.location_id == Location.location_id)
                        .scalar_subquery()
                    )
                # Never-delivered locations go last either way; created_at and
                # id make the order total so rows can't shuffle between pages.
                statement = statement.order_by(
                    (
                        sort_expr.desc() if order == "desc" else sort_expr.asc()
                    ).nulls_last(),
                    col(Location.created_at).desc(),
                    col(Location.location_id),
                )

            result, total = await paginate_query(session, statement, pagination)
            items = list(result.scalars().all())
            loc_ids = [loc.location_id for loc in items]
            future_set = await self.load_has_future_route_set(session, loc_ids)
            assigned = await self.load_assigned_routes(session, loc_ids)
            aggregates = await self.load_delivery_aggregates(session, loc_ids)
            latest_notes = await self.load_latest_notes(
                session, (loc.note_chain_id for loc in items)
            )
            reads = [
                self._to_read(
                    loc,
                    has_future_route=loc.location_id in future_set,
                    assigned_route=assigned.get(loc.location_id),
                    last_delivery_date=aggregates.get(loc.location_id, (0, None))[1],
                    total_deliveries=aggregates.get(loc.location_id, (0, None))[0],
                    latest_note=(
                        latest_notes.get(loc.note_chain_id)
                        if loc.note_chain_id
                        else None
                    ),
                )
                for loc in items
            ]
            return PaginatedResponse.create(
                items=reads,
                total=total,
                page=pagination.page,
                page_size=pagination.page_size,
            )
        except Exception as e:
            self.logger.error(f"Failed to get locations: {e!s}")
            raise e

    async def get_delivery_types(self, session: AsyncSession) -> list[str]:
        """Return configured delivery types off the (always-present) settings row."""
        settings = await self.system_settings_service.require_settings(session)
        return settings.delivery_types

    async def validate_delivery_type(
        self, session: AsyncSession, delivery_type: str
    ) -> None:
        delivery_types = await self.get_delivery_types(session)
        if delivery_type not in delivery_types:
            allowed = ", ".join(delivery_types)
            raise InvalidDeliveryTypeError(
                f"Unknown delivery_type '{delivery_type}'. Allowed values: {allowed}"
            )

    async def validate_delivery_types(
        self, session: AsyncSession, delivery_types: Iterable[str]
    ) -> None:
        configured_delivery_types = await self.get_delivery_types(session)
        invalid_delivery_types = [
            delivery_type
            for delivery_type in delivery_types
            if delivery_type not in configured_delivery_types
        ]
        if invalid_delivery_types:
            allowed = ", ".join(configured_delivery_types)
            invalid = ", ".join(invalid_delivery_types)
            raise InvalidDeliveryTypeError(
                f"Unknown delivery_type '{invalid}'. Allowed values: {allowed}"
            )

    async def load_has_future_route_set(
        self, session: AsyncSession, location_ids: Iterable[UUID]
    ) -> set[UUID]:
        """Return the subset of ``location_ids`` that appear in any present/
        future route — i.e. a RouteStop whose Route is in a RouteGroup with
        drive_date >= today AND that Route is not yet frozen (no RouteSnapshot).

        One indexed query rather than per-location N+1.
        """
        ids = list(location_ids)
        if not ids:
            return set()
        today = today_local()
        statement = (
            select(RouteStop.location_id)
            .join(Route, Route.route_id == RouteStop.route_id)  # type: ignore[arg-type]
            .join(RouteGroup, RouteGroup.route_group_id == Route.route_group_id)  # type: ignore[arg-type]
            .outerjoin(
                RouteSnapshot,
                RouteSnapshot.route_id == Route.route_id,  # type: ignore[arg-type]
            )
            .where(col(RouteStop.location_id).in_(ids))
            .where(RouteGroup.drive_date >= today)
            .where(col(RouteSnapshot.route_id).is_(None))
            .distinct()
        )
        result = await session.execute(statement)
        return {row[0] for row in result.all()}

    async def load_assigned_routes(
        self, session: AsyncSession, location_ids: Iterable[UUID]
    ) -> dict[UUID, str]:
        """Return a mapping of location_id → route name for the soonest
        upcoming unfrozen route group each location appears in.

        A location on two routes the same day reports the lower-numbered one,
        so the column doesn't flip between loads. One query rather than
        per-location N+1.
        """
        ids = list(location_ids)
        if not ids:
            return {}
        today = today_local()
        statement = (
            select(RouteStop.location_id, Route.name, col(RouteGroup.drive_date))
            .join(Route, Route.route_id == RouteStop.route_id)  # type: ignore[arg-type]
            .join(RouteGroup, RouteGroup.route_group_id == Route.route_group_id)  # type: ignore[arg-type]
            .outerjoin(
                RouteSnapshot,
                RouteSnapshot.route_id == Route.route_id,  # type: ignore[arg-type]
            )
            .where(col(RouteStop.location_id).in_(ids))
            .where(RouteGroup.drive_date >= today)
            .where(col(RouteSnapshot.route_id).is_(None))
            .order_by(
                col(RouteGroup.drive_date).asc(),
                *route_name_order_by(col(Route.name)),
            )
        )
        result = await session.execute(statement)
        assigned: dict[UUID, str] = {}
        for loc_id, route_name, _ in result.all():
            if loc_id not in assigned:
                assigned[loc_id] = route_name
        return assigned

    async def load_delivery_aggregates(
        self, session: AsyncSession, location_ids: Iterable[UUID]
    ) -> dict[UUID, tuple[int, datetime | None]]:
        """Return a mapping of location_id → (total_deliveries, last_delivery_date)
        for completed deliveries (RouteStopSnapshot exists).

        One query rather than per-location N+1.
        """
        ids = list(location_ids)
        if not ids:
            return {}
        statement = (
            select(
                RouteStop.location_id,
                func.count().label("total"),
                func.max(RouteGroup.drive_date).label("last_date"),
            )
            .join(
                RouteStopSnapshot,
                RouteStopSnapshot.route_stop_id == RouteStop.route_stop_id,  # type: ignore[arg-type]
            )
            .join(Route, Route.route_id == RouteStop.route_id)  # type: ignore[arg-type]
            .join(RouteGroup, RouteGroup.route_group_id == Route.route_group_id)  # type: ignore[arg-type]
            .where(col(RouteStop.location_id).in_(ids))
            .group_by(col(RouteStop.location_id))
        )
        result = await session.execute(statement)
        return {row[0]: (row[1], row[2]) for row in result.all()}

    async def load_latest_notes(
        self, session: AsyncSession, note_chain_ids: Iterable[UUID | None]
    ) -> dict[UUID, str]:
        """Return a mapping of note_chain_id → most recent non-system note
        message, for the notes preview column.

        One query rather than per-location N+1. System notes (auto-generated
        events) are excluded so the preview shows human-authored notes only.
        """
        ids = [cid for cid in note_chain_ids if cid is not None]
        if not ids:
            return {}
        statement = (
            select(Note.note_chain_id, Note.message)
            .where(col(Note.note_chain_id).in_(ids))
            .where(col(Note.is_system).is_(False))
            .order_by(col(Note.created_at).desc())
        )
        result = await session.execute(statement)
        latest: dict[UUID, str] = {}
        for chain_id, message in result.all():
            if chain_id not in latest:
                latest[chain_id] = message
        return latest

    def _to_read(
        self,
        loc: Location,
        has_future_route: bool,
        assigned_route: str | None = None,
        last_delivery_date: datetime | None = None,
        total_deliveries: int = 0,
        latest_note: str | None = None,
    ) -> LocationRead:
        """Build a LocationRead with the derived has_future_route populated.

        Status is then a @computed_field on LocationRead; no separate work
        needed at the service layer.
        """
        read = LocationRead.model_validate(loc, from_attributes=True)
        read.has_future_route = has_future_route
        read.assigned_route = assigned_route
        read.last_delivery_date = last_delivery_date
        read.total_deliveries = total_deliveries
        read.latest_note = latest_note
        return read

    async def create_location(
        self, session: AsyncSession, location_data: LocationCreate
    ) -> Location:
        """Create a new location using a LocationCreate object - returns SQLModel instance"""
        try:
            await self.validate_delivery_type(session, location_data.delivery_type)
            # Auto-create a note chain for the location
            note_chain = NoteChain(
                read_permission=NotePermission.ALL,
                write_permission=NotePermission.ALL,
            )
            session.add(note_chain)
            await session.flush()
            location = await self._build_location(location_data)
            location.note_chain_id = note_chain.note_chain_id
            session.add(location)
            await session.commit()
            # Reload with location_group eager-loaded so serializing to
            # LocationRead (location_group_name) doesn't lazy-load post-commit.
            return await self.get_location_by_id(session, location.location_id)
        except Exception as e:
            self.logger.error(f"Failed to create location: {e!s}")
            await session.rollback()
            raise e

    async def delete_all_locations(self, session: AsyncSession) -> None:
        """Delete all locations"""
        try:
            statement = select(Location)
            result = await session.execute(statement)
            locations = result.scalars().all()

            # Delete all locations
            for location in locations:
                await session.delete(location)

            await session.commit()
        except Exception as e:
            self.logger.error(f"Failed to delete all locations: {e!s}")
            await session.rollback()
            raise e

    async def delete_location_by_id(
        self, session: AsyncSession, location_id: UUID
    ) -> None:
        """Delete location by ID.

        A location referenced by any route stop (past or future) cannot be
        hard-deleted — the FK would reject it anyway; this surfaces a clean
        LocationInUseError (409) with the referencing routes instead of a
        raw IntegrityError 500. Use in_roster=False to retire a location
        that has delivery history.
        """
        try:
            statement = select(Location).where(Location.location_id == location_id)
            result = await session.execute(statement)
            location = result.scalars().first()

            if not location:
                raise ValueError(f"Location with id {location_id} not found")

            total = (
                await session.execute(
                    select(func.count())
                    .select_from(RouteStop)
                    .where(RouteStop.location_id == location_id)
                )
            ).scalar_one()

            if total:
                sample = (
                    await session.execute(
                        select(Route.name, col(RouteGroup.drive_date))
                        .select_from(RouteStop)
                        .join(Route, Route.route_id == RouteStop.route_id)  # type: ignore[arg-type]
                        .join(
                            RouteGroup,
                            RouteGroup.route_group_id == Route.route_group_id,  # type: ignore[arg-type]
                        )
                        .where(RouteStop.location_id == location_id)
                        .order_by(col(RouteGroup.drive_date))
                        .limit(IN_USE_SAMPLE_SIZE)
                    )
                ).all()
                routes_desc = ", ".join(
                    f"'{name}' ({drive_date})" for name, drive_date in sample
                )
                more = f" and {total - len(sample)} more" if total > len(sample) else ""
                raise LocationInUseError(
                    f"Location is used by {total} route(s): {routes_desc}{more}. "
                    f"Set in_roster to false to retire it instead of deleting."
                )

            await session.delete(location)
            await session.commit()
        except LocationInUseError:
            # Expected outcome, not a failure — don't log it as one.
            raise
        except Exception as e:
            self.logger.error(f"Failed to delete location by id: {e!s}")
            await session.rollback()
            raise e

    async def preview_import(
        self,
        session: AsyncSession,
        file: UploadFile,
        column_map: dict[str, str],
        delivery_type: str,
    ) -> LocationImportPreview:
        """Describe what importing this file would do, without writing anything.

        A preview and an apply run the same planner, so what the admin sees on
        the Validate and Review screens is what applying the same file does.
        The old/new pairs below exist only to render that diff — the applier
        works from the plan's Location objects directly.
        """
        plan = await self._plan_import(session, file, column_map, delivery_type)
        return LocationImportPreview(
            success=plan.success,
            total_rows=len(plan.rows),
            rows=plan.rows,
            duplicate_groups=plan.duplicate_groups,
            net_new=[
                self._to_net_new_entry(row_num, entry)
                for row_num, entry in plan.net_new
            ],
            stale=[self._to_stale_entry(location) for location in plan.stale],
            changed=[
                self._to_changed_entry(row_num, entry, location)
                for row_num, entry, location in plan.changed
            ],
        )

    async def _plan_import(
        self,
        session: AsyncSession,
        file: UploadFile,
        column_map: dict[str, str],
        delivery_type: str,
    ) -> ImportPlan:
        """Validate rows, classify them against the roster, and geocode once.

        Side effect: persists `column_map` to system_settings so it becomes the
        default mapping on the next import.
        """
        try:
            await self.validate_delivery_type(session, delivery_type)
            await self.system_settings_service.set_import_column_map(
                session, column_map
            )
            await session.commit()

            # Admin-defined columns configured for this delivery type. An empty
            # delivery_types list means the column applies to every type.
            settings = await self.system_settings_service.require_settings(session)
            applicable_fields = [
                field
                for field in settings.import_fields
                if not field.delivery_types or delivery_type in field.delivery_types
            ]
            custom_import_fields = [f for f in applicable_fields if not f.builtin]
            required_keys = [f.key for f in applicable_fields if f.required]

            df = await self._read_upload_file(file)
            parsed_rows: list[tuple[int, LocationImportEntry]] = []

            for index, row in df.iterrows():
                row_num = int(index) + 1  # type: ignore[call-overload]
                parsed_rows.append(
                    (row_num, self._parse_row(row, column_map, custom_import_fields))
                )

            unique_addresses = {
                entry.address.strip()
                for _, entry in parsed_rows
                if present_str(entry.address)
            }
            known_valid_addresses = await self._existing_geocoded_addresses(
                session, unique_addresses
            )
            seen_addresses: set[str] = set()
            addresses_to_geocode: list[str] = []
            for _, entry in parsed_rows:
                if not present_str(entry.address):
                    continue
                address = entry.address.strip()
                if address in known_valid_addresses or address in seen_addresses:
                    continue
                seen_addresses.add(address)
                addresses_to_geocode.append(address)
            geocode_ok_by_address: dict[str, bool] = dict.fromkeys(
                known_valid_addresses, True
            )
            # Seeded with what the roster already knows, so every address in
            # the file ends up with coordinates attached.
            geocode_result_by_address: dict[str, GeocodeResult] = dict(
                known_valid_addresses
            )
            if addresses_to_geocode:
                geocoded = await asyncio.gather(
                    *(
                        self._geocode_import_address(address)
                        for address in addresses_to_geocode
                    )
                )
                geocode_ok_by_address.update(
                    {
                        address: result is not None
                        for address, result in zip(
                            addresses_to_geocode, geocoded, strict=True
                        )
                    }
                )
                geocode_result_by_address.update(
                    {
                        address: result
                        for address, result in zip(
                            addresses_to_geocode, geocoded, strict=True
                        )
                        if result is not None
                    }
                )

            phone_invalid_flags: list[bool] = []
            phone_secondary_invalid_flags: list[bool] = []
            for _, entry in parsed_rows:
                normalized_phone, phone_invalid = try_normalize_phone(
                    entry.phone_primary
                )
                if normalized_phone:
                    entry.phone_primary = normalized_phone
                normalized_secondary, secondary_invalid = try_normalize_phone(
                    entry.phone_secondary
                )
                if normalized_secondary:
                    entry.phone_secondary = normalized_secondary
                phone_invalid_flags.append(phone_invalid)
                phone_secondary_invalid_flags.append(secondary_invalid)

            entry_keys = [entry_match_key(entry) for _, entry in parsed_rows]
            duplicate_index_groups = find_duplicate_index_groups(entry_keys)
            duplicate_indices = {
                index for group in duplicate_index_groups for index in group
            }

            rows: list[LocationImportRow] = []
            for index, (row_num, entry) in enumerate(parsed_rows):
                geocode_ok: bool | None
                if is_blank(entry.address):
                    geocode_ok = None
                elif entry.address is not None:
                    address_key = entry.address.strip()
                    geocode_result = geocode_result_by_address.get(address_key)
                    if geocode_result is not None:
                        entry.address = geocode_result.formatted_address
                    geocode_ok = geocode_ok_by_address.get(address_key)
                else:
                    geocode_ok = None

                alerts = collect_field_alerts(
                    entry,
                    geocode_ok=geocode_ok,
                    phone_invalid=phone_invalid_flags[index],
                    phone_secondary_invalid=phone_secondary_invalid_flags[index],
                )
                if index in duplicate_indices:
                    alerts.append(AlertCode.LOCAL_DUPLICATE)

                rows.append(
                    LocationImportRow(row=row_num, location=entry, alerts=alerts)
                )

            duplicate_groups = []
            for group in duplicate_index_groups:
                group_fields = {
                    field
                    for left_position, left_index in enumerate(group)
                    for right_index in group[left_position + 1 :]
                    for field in matching_fields(
                        entry_keys[left_index], entry_keys[right_index]
                    )
                }
                duplicate_groups.append(
                    DuplicateGroup(
                        rows=[parsed_rows[i][0] for i in group],
                        matching_fields=sorted(
                            group_fields, key=lambda field: field.value
                        ),
                    )
                )
            valid_rows = [
                (row.row, ValidatedLocationImportEntry.model_validate(row.location))
                for row in rows
                if not row.alerts
                and self._has_required_fields(row.location, required_keys)
            ]
            net_new: list[tuple[int, ValidatedLocationImportEntry]] = []
            stale: list[Location] = []
            changed: list[tuple[int, ValidatedLocationImportEntry, Location]] = []
            success = not any(r.alerts for r in rows)
            if success:
                net_new, stale, changed = await self._classify_import_rows(
                    session, valid_rows, delivery_type
                )

            return ImportPlan(
                success=success,
                rows=rows,
                duplicate_groups=duplicate_groups,
                net_new=net_new,
                stale=stale,
                changed=changed,
                # Keyed by formatted address: planning rewrites each entry to
                # the formatted form, so that is what the applier looks up.
                geocode_by_address={
                    result.formatted_address: result
                    for result in geocode_result_by_address.values()
                },
            )
        except Exception as e:
            self.logger.error(f"Failed to plan location import: {e!s}")
            raise e

    async def _existing_geocoded_addresses(
        self, session: AsyncSession, addresses: set[str]
    ) -> dict[str, GeocodeResult]:
        """Coordinates already on file for any of these addresses.

        Exact match on Location.address (import side is already stripped). Only
        rows with latitude/longitude count as known-valid so we still geocode
        addresses that were stored without coordinates.

        Returns the coordinates rather than just the names so that planning ends
        up holding a result for every address in the file, whether it came from
        the database or from Google. Applying can then place any row without
        going back out to the API — including a net-new row that happens to
        reuse an address already on the roster.
        """
        if not addresses:
            return {}

        result = await session.execute(
            select(
                Location.address,
                Location.latitude,
                Location.longitude,
                Location.place_id,
            ).where(
                col(Location.address).in_(addresses),
                col(Location.latitude).is_not(None),
                col(Location.longitude).is_not(None),
            )
        )
        return {
            # Already on the roster, so grandfathered as precise: these rows were
            # accepted under whatever rules applied when they were created, and
            # re-judging them here would block every future import on an address
            # nobody is changing.
            address: GeocodeResult(
                formatted_address=address,
                place_id=place_id or "",
                latitude=latitude,
                longitude=longitude,
                is_precise=True,
            )
            for address, latitude, longitude, place_id in result.all()
            if address in addresses
        }

    async def _geocode_import_address(
        self, address: str | None
    ) -> GeocodeResult | None:
        """Geocode a non-blank import address; skip geocoding when address is missing.

        An imprecise match is reported as a geocoding failure so the row raises
        INVALID_ADDRESS. Google answers almost anything with a successful result
        — a town centroid for a nonexistent street, the city for a typo — and
        those are no more deliverable than an address it could not find at all.
        """
        if not present_str(address):
            return None
        result = await self.google_maps_service.geocode_address(address)
        if result is not None and not result.is_precise:
            self.logger.info(
                f"Rejecting imprecise geocode for import address {address!r}: "
                f"resolved to {result.formatted_address!r}"
            )
            return None
        return result

    async def _classify_import_rows(
        self,
        session: AsyncSession,
        valid_rows: list[tuple[int, ValidatedLocationImportEntry]],
        delivery_type: str,
    ) -> tuple[
        list[tuple[int, ValidatedLocationImportEntry]],
        list[Location],
        list[tuple[int, ValidatedLocationImportEntry, Location]],
    ]:
        result = await session.execute(
            select(Location)
            .where(Location.delivery_type == delivery_type)
            .options(selectinload(Location.location_group))  # type: ignore[arg-type]
        )
        existing_locations = list(result.scalars().all())
        matched_existing_ids: set[UUID] = set()
        net_new: list[tuple[int, ValidatedLocationImportEntry]] = []
        changed: list[tuple[int, ValidatedLocationImportEntry, Location]] = []

        for row_num, entry in valid_rows:
            match = self._find_existing_import_match(
                entry,
                [
                    location
                    for location in existing_locations
                    if location.location_id not in matched_existing_ids
                ],
            )
            if match is None:
                net_new.append((row_num, entry))
                continue

            matched_existing_ids.add(match.location_id)
            if self._import_row_differs(entry, match):
                changed.append((row_num, entry, match))

        stale = [
            location
            for location in existing_locations
            if location.in_roster and location.location_id not in matched_existing_ids
        ]
        return net_new, stale, changed

    def _find_existing_import_match(
        self,
        entry: ValidatedLocationImportEntry,
        existing_locations: list[Location],
    ) -> Location | None:
        """Best existing match by the 2-of-3 rule; ties keep table order."""
        entry_key = entry_match_key(entry)
        best_score = 0
        best_match: Location | None = None
        for location in existing_locations:
            location_key = location_match_key(location)
            if not is_same_location(entry_key, location_key):
                continue
            score = len(matching_fields(entry_key, location_key))
            if score > best_score:
                best_score = score
                best_match = location
        return best_match

    @staticmethod
    def _to_net_new_entry(
        row_num: int, entry: ValidatedLocationImportEntry
    ) -> NetNewEntry:
        return NetNewEntry(
            row=row_num,
            contact_name=entry.contact_name,
            guardian_name=entry.guardian_name,
            address=entry.address,
            delivery_group=entry.delivery_group,
            phone_primary=entry.phone_primary,
            phone_secondary=entry.phone_secondary,
            num_children=entry.num_children,
            halal=entry.halal,
            dietary_restrictions=entry.dietary_restrictions,
        )

    @staticmethod
    def _to_stale_entry(location: Location) -> StaleEntry:
        return StaleEntry(
            location_id=location.location_id,
            contact_name=location.contact_name,
            address=location.address,
            delivery_group=location.location_group.name,
            phone_primary=location.phone_primary,
            phone_secondary=location.phone_secondary,
            num_children=location.num_children,
        )

    @staticmethod
    def _import_field_changes(
        entry: ValidatedLocationImportEntry, location: Location
    ) -> dict[str, bool]:
        """Which fields this import row would alter on the location it matched.

        A row coming back onto the roster counts as a change even when every
        field matches, so it is offered for review rather than silently
        reactivated.
        """
        entry_key = entry_match_key(entry)
        location_key = location_match_key(location)
        return {
            "contact_name": entry_key.name != location_key.name,
            "guardian_name": (entry.guardian_name or None)
            != (location.guardian_name or None),
            "address": entry_key.address != location_key.address,
            "delivery_group": entry.delivery_group != location.location_group.name,
            "phone_primary": entry_key.phone != location_key.phone,
            "phone_secondary": (entry.phone_secondary or None)
            != (location.phone_secondary or None),
            "num_children": resolve_optional(entry.num_children, location.num_children)
            != location.num_children,
            "halal": resolve_optional(entry.halal, location.halal) != location.halal,
            "dietary_restrictions": resolve_optional(
                entry.dietary_restrictions, location.dietary_restrictions
            )
            != location.dietary_restrictions,
            "in_roster": not location.in_roster,
        }

    def _import_row_differs(
        self, entry: ValidatedLocationImportEntry, location: Location
    ) -> bool:
        return any(self._import_field_changes(entry, location).values())

    def _to_changed_entry(
        self, row_num: int, entry: ValidatedLocationImportEntry, location: Location
    ) -> ChangedEntry:
        """Render a planned change as old/new pairs, for the Review screen.

        Display only — nothing reads these back. The applier takes the entry
        and the Location straight off the plan.
        """
        old_delivery_group = location.location_group.name
        changes = self._import_field_changes(entry, location)
        guardian_name_changed = changes["guardian_name"]
        address_changed = changes["address"]
        delivery_group_changed = changes["delivery_group"]
        phone_primary_changed = changes["phone_primary"]
        phone_secondary_changed = changes["phone_secondary"]
        num_children_changed = changes["num_children"]

        return ChangedEntry(
            row=row_num,
            location_id=location.location_id,
            contact_name=entry.contact_name,
            guardian_name=ChangedFieldOptStr(
                new_value=entry.guardian_name, old_value=location.guardian_name
            )
            if guardian_name_changed
            else entry.guardian_name,
            address=ChangedFieldStr(new_value=entry.address, old_value=location.address)
            if address_changed
            else entry.address,
            delivery_group=ChangedFieldOptStr(
                new_value=entry.delivery_group, old_value=old_delivery_group
            )
            if delivery_group_changed
            else entry.delivery_group,
            phone_primary=ChangedFieldStr(
                new_value=entry.phone_primary, old_value=location.phone_primary
            )
            if phone_primary_changed
            else entry.phone_primary,
            phone_secondary=ChangedFieldOptStr(
                new_value=entry.phone_secondary, old_value=location.phone_secondary
            )
            if phone_secondary_changed
            else entry.phone_secondary,
            num_children=ChangedFieldOptInt(
                new_value=entry.num_children, old_value=location.num_children
            )
            if num_children_changed
            else location.num_children,
            halal=ChangedFieldBool(
                new_value=resolve_optional(entry.halal, location.halal),
                old_value=location.halal,
            )
            if changes["halal"]
            else location.halal,
            dietary_restrictions=ChangedFieldStr(
                new_value=resolve_optional(
                    entry.dietary_restrictions, location.dietary_restrictions
                ),
                old_value=location.dietary_restrictions,
            )
            if changes["dietary_restrictions"]
            else location.dietary_restrictions,
        )

    async def _read_upload_file(self, file: UploadFile) -> pd.DataFrame:
        """Validate file type and read into a DataFrame."""

        filename = file.filename or ""
        ext = os.path.splitext(filename)[1].lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise ValueError(
                f"Unsupported file type '{ext}'. Must be one of: {', '.join(sorted(ALLOWED_EXTENSIONS))}"
            )

        # check file size
        if file.size and file.size > MAX_FILE_SIZE:
            raise ValueError(f"File size exceeds {MAX_FILE_SIZE} bytes")

        # read file into bytes io
        bytes_io = BytesIO(await file.read())
        if ext == ".xlsx":
            return pd.read_excel(
                bytes_io,
                engine="openpyxl",
                dtype=str,
            )
        return pd.read_csv(
            bytes_io,
            dtype=str,
        )

    def _parse_row(
        self,
        row: pd.Series,
        column_map: dict[str, str],
        custom_import_fields: Sequence[ImportField] = (),
    ) -> LocationImportEntry:
        """Parse a CSV row into a LocationImportEntry using the column mapping.

        Built-in columns land on their own fields; admin-defined ones are
        collected into ``custom_fields`` under their configured key.
        """

        def get_value(field: str) -> str | None:
            csv_col = column_map.get(field, "")
            if not csv_col:
                return None

            val = row.get(csv_col)
            if pd.isna(val):
                return None
            return str(val).strip()

        def parse_bool(field: str) -> bool | None:
            val = get_value(field)
            if not val:
                return None
            return val.lower() in ("yes", "y")

        def parse_int(field: str) -> int | None:
            val = get_value(field)
            if not val:
                return None
            try:
                return int(float(val))
            except (ValueError, TypeError):
                return None

        custom_fields = {
            field.key: value
            for field in custom_import_fields
            if (value := get_value(field.key)) is not None
        }

        return LocationImportEntry(
            contact_name=get_value("contact_name"),
            guardian_name=get_value("guardian_name"),
            address=get_value("address"),
            delivery_group=get_value("delivery_group"),
            phone_primary=get_value("phone_primary"),
            phone_secondary=get_value("phone_secondary"),
            num_children=parse_int("num_children"),
            halal=parse_bool("halal"),
            dietary_restrictions=get_value("dietary_restrictions"),
            custom_fields=custom_fields,
        )

    @staticmethod
    def _entry_value(entry: LocationImportEntry, key: str) -> object | None:
        """A row's value for an import column, built-in or admin-defined."""
        if key in entry.custom_fields:
            return entry.custom_fields[key]
        return getattr(entry, key, None)

    @staticmethod
    def _is_present(value: object | None) -> bool:
        """Blank text is absent; ``False`` and ``0`` are values."""
        if value is None:
            return False
        if isinstance(value, str):
            return bool(value.strip())
        return True

    @classmethod
    def _has_required_fields(
        cls,
        entry: LocationImportEntry,
        required_keys: Sequence[str] = (),
    ) -> TypeGuard[ValidatedLocationImportEntry]:
        """Whether a row carries everything the importer needs.

        The four checked outright are structural: ``Location.contact_name`` and
        ``phone_primary`` are non-nullable, ``address`` is what gets geocoded,
        and ``delivery_group`` groups the roster. Everything else comes from
        the configured import columns -- built-in or admin-defined -- already
        filtered to the delivery type being imported.
        """
        return (
            entry.contact_name is not None
            and entry.address is not None
            and entry.phone_primary is not None
            and entry.delivery_group is not None
            and all(
                cls._is_present(cls._entry_value(entry, key)) for key in required_keys
            )
        )

    async def _build_location(self, location_data: LocationCreate) -> Location:
        """Geocode and build a Location object (does not add to session or commit)."""
        if not location_data.longitude or not location_data.latitude:
            address = location_data.address

            # geocode address to get location metadata
            geocode_result = await self.google_maps_service.geocode_address(address)

            if not geocode_result:
                raise GeocodingError(f"Geocoding failed for address: {address}")

            if not geocode_result.is_precise:
                raise GeocodingError(
                    f"Address is not specific enough to deliver to: {address} "
                    f"(resolved to {geocode_result.formatted_address}). "
                    "Include a street number."
                )

            location_data.address = geocode_result.formatted_address
            location_data.longitude = geocode_result.longitude
            location_data.latitude = geocode_result.latitude
            location_data.place_id = geocode_result.place_id

        return Location(
            location_group_id=location_data.location_group_id,
            name=location_data.name,
            contact_name=location_data.contact_name,
            guardian_name=location_data.guardian_name,
            address=location_data.address,
            phone_primary=location_data.phone_primary,
            phone_secondary=location_data.phone_secondary,
            longitude=location_data.longitude,
            latitude=location_data.latitude,
            place_id=location_data.place_id,
            halal=location_data.halal,
            dietary_restrictions=location_data.dietary_restrictions,
            num_children=location_data.num_children,
            custom_fields=location_data.custom_fields,
            delivery_type=location_data.delivery_type,
            in_roster=location_data.in_roster,
        )

    async def apply_import(
        self,
        session: AsyncSession,
        file: UploadFile,
        column_map: dict[str, str],
        delivery_type: str,
    ) -> LocationImportResult:
        """Plan this import and write it.

        Takes the file rather than a diff posted back from the client: the plan
        is recomputed here from the same planner the preview used, so the
        caller can neither name which rows get rewritten nor hand us a diff
        that no longer matches the roster.

        Stale rows are not deleted. Address changes create a replacement
        location carrying over notes/history and mark the old row inactive.
        """
        try:
            plan = await self._plan_import(session, file, column_map, delivery_type)
            if not plan.success:
                raise ValueError(
                    "Import has unresolved validation errors and cannot be applied"
                )

            group_by_name = await self._ensure_location_groups(session, plan)

            stale_db_rows: list[Location] = []
            for location in plan.stale:
                location.in_roster = False
                stale_db_rows.append(location)

            new_note_chains: list[NoteChain] = []
            new_locations: list[Location] = []
            for _, entry in plan.net_new:
                geocode_result = plan.geocode_by_address.get(entry.address)
                if not geocode_result:
                    raise ValueError(f"Geocoding failed for address: {entry.address}")

                note_chain = NoteChain(
                    read_permission=NotePermission.ALL,
                    write_permission=NotePermission.ALL,
                )
                new_note_chains.append(note_chain)

                new_locations.append(
                    Location(
                        name=entry.contact_name,
                        contact_name=entry.contact_name,
                        guardian_name=entry.guardian_name,
                        address=geocode_result.formatted_address,
                        phone_primary=entry.phone_primary,
                        phone_secondary=entry.phone_secondary,
                        longitude=geocode_result.longitude,
                        latitude=geocode_result.latitude,
                        place_id=geocode_result.place_id,
                        halal=entry.halal or False,
                        dietary_restrictions=entry.dietary_restrictions or "",
                        num_children=entry.num_children or 0,
                        custom_fields=entry.custom_fields,
                        delivery_type=delivery_type,
                        in_roster=True,
                        note_chain_id=note_chain.note_chain_id,
                        location_group_id=group_by_name[
                            entry.delivery_group
                        ].location_group_id,
                    )
                )

            for _, entry, location in plan.changed:
                if not entry.delivery_group:
                    raise ValueError("Changed location is missing delivery_group")
                group_id = group_by_name[entry.delivery_group].location_group_id

                if not self._import_field_changes(entry, location)["address"]:
                    location.in_roster = True
                    location.name = entry.contact_name
                    location.contact_name = entry.contact_name
                    location.guardian_name = entry.guardian_name
                    location.phone_primary = entry.phone_primary
                    location.phone_secondary = entry.phone_secondary
                    location.num_children = resolve_optional(
                        entry.num_children, location.num_children
                    )
                    location.halal = resolve_optional(entry.halal, location.halal)
                    location.dietary_restrictions = resolve_optional(
                        entry.dietary_restrictions, location.dietary_restrictions
                    )
                    location.location_group_id = group_id
                    continue

                # Moved house: the old row keeps the past routes that reference
                # it, so it is retired and a fresh one takes over the notes.
                geocode_result = plan.geocode_by_address.get(entry.address)
                if not geocode_result:
                    raise ValueError(f"Geocoding failed for address: {entry.address}")
                note_chain_id = location.note_chain_id
                location.in_roster = False
                location.note_chain_id = None
                stale_db_rows.append(location)
                new_locations.append(
                    Location(
                        name=entry.contact_name,
                        contact_name=entry.contact_name,
                        guardian_name=entry.guardian_name,
                        address=geocode_result.formatted_address,
                        phone_primary=entry.phone_primary,
                        phone_secondary=entry.phone_secondary,
                        longitude=geocode_result.longitude,
                        latitude=geocode_result.latitude,
                        place_id=geocode_result.place_id,
                        halal=resolve_optional(entry.halal, location.halal),
                        dietary_restrictions=resolve_optional(
                            entry.dietary_restrictions, location.dietary_restrictions
                        ),
                        num_children=resolve_optional(
                            entry.num_children, location.num_children
                        ),
                        custom_fields={
                            **location.custom_fields,
                            **entry.custom_fields,
                        },
                        delivery_type=delivery_type,
                        in_roster=True,
                        note_chain_id=note_chain_id,
                        location_group_id=group_id,
                    )
                )

            session.add_all(new_note_chains)
            session.add_all(new_locations)
            await session.commit()

            for loc in new_locations:
                await session.refresh(loc)

            # Newly-created locations have no route stops yet, so
            # has_future_route is False by definition; same logic as before
            # for the (newly-marked) stale set.
            stale_future_set = await self.load_has_future_route_set(
                session, [loc.location_id for loc in stale_db_rows]
            )
            return LocationImportResult(
                created=[
                    self._to_read(loc, has_future_route=False) for loc in new_locations
                ],
                archived=[
                    self._to_read(
                        loc, has_future_route=loc.location_id in stale_future_set
                    )
                    for loc in stale_db_rows
                ],
            )
        except Exception as e:
            self.logger.error(f"Failed to ingest locations: {e!s}")
            await session.rollback()
            raise e

    async def _ensure_location_groups(
        self, session: AsyncSession, plan: ImportPlan
    ) -> dict[str, LocationGroup]:
        groups_result = await session.execute(select(LocationGroup))
        group_by_name: dict[str, LocationGroup] = {
            group.name: group for group in groups_result.scalars().all()
        }
        needed_names = {
            entry.delivery_group
            for _, entry in plan.net_new
            if entry.delivery_group not in group_by_name
        }
        needed_names.update(
            entry.delivery_group
            for _, entry, _location in plan.changed
            if entry.delivery_group and entry.delivery_group not in group_by_name
        )
        for name in sorted(needed_names):
            group = LocationGroup(name=name)  # type: ignore[call-arg]
            session.add(group)
            group_by_name[name] = group
        if needed_names:
            await session.flush()
        return group_by_name
